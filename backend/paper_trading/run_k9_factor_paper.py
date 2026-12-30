"""Manage the standalone K9 QMT-data paper experiment; never sends broker orders."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import multiprocessing
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from paper_trading import k9_factor_paper as strategy
from paper_trading.k9_factor_paper import per_name_budget
from paper_trading.internal_feed import MarketNotReady
from paper_trading.local_paper import (
    CHINA,
    LOT,
    Ledger,
    Model,
    ceil_div,
    date_at,
    notional,
    trading_time,
    writer_lock,
    encode,
)
from paper_trading.run_local_paper import quote_from_tick


LOG = logging.getLogger('k9_factor_paper')
PAPER_DIR = Path(__file__).with_name('local_paper_data')
DEFAULT_DB = PAPER_DIR / 'k9_factor_diagnostic.sqlite3'
DEFAULT_LOG = PAPER_DIR / 'k9_factor_diagnostic.log'
SECTOR = '沪深A股'
FIELDS = ('open', 'high', 'low', 'close', 'preClose', 'amount')
HISTORY_BATCH_SIZE = 250
SIGNAL_TIMEOUT_SECONDS = 300
PRICE_BUFFER_BPS = 30
POLL_SECONDS = 2.0


def normalize_date(value) -> str:
    return strategy.normalize_bar_date(value)


def create_model(capital_cny: int, child_order_notional_cny: int = 50_000) -> Model:
    if type(capital_cny) is not int or capital_cny <= 0:
        raise ValueError('Virtual capital must be a positive whole CNY amount')
    if type(child_order_notional_cny) is not int or child_order_notional_cny < 1:
        raise ValueError('Child order notional must be a positive CNY amount')
    return Model(
        initial_cash_cents=capital_cny * 100,
        depth_unit=100,
        volume_unit=100,
        commission_bps=1.5,
        minimum_fee_cents=500,
        sell_tax_bps=5,
        slippage_bps=10,
        participation_bps=100,
        depth_bps=1000,
        latency_ms=1000,
        max_quote_age_ms=10_000,
        max_gap_ms=10_000,
        order_timeout_ms=300_000,
        child_order_notional_cents=child_order_notional_cny * 100,
        max_spread_bps=80,
        max_tick_jump_bps=1000,
        max_depth_drop_bps=9000,
    )


def load_model(path: Path) -> Model:
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT body FROM state WHERE id=1').fetchone()
    if not row:
        raise FileNotFoundError('K9 ledger is not initialized: ' + str(path))
    state = json.loads(row[0])
    settings = state.get('settings')
    if not isinstance(settings, dict) or not isinstance(settings.get('model'), dict):
        raise RuntimeError('K9 ledger has invalid settings')
    model_data = dict(settings['model'])
    if 't0_symbols' in model_data:
        model_data['t0_symbols'] = tuple(model_data['t0_symbols'])
    return Model(**model_data)


def migrate_commission(path: Path, expected_strategy=None) -> None:
    """Upgrade K9 fees atomically while the caller holds the ledger writer lock."""
    if not path.is_file():
        raise FileNotFoundError('K9 ledger is not initialized: ' + str(path))
    with closing(sqlite3.connect(path)) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT body FROM state WHERE id=1').fetchone()
        if not row:
            raise FileNotFoundError('K9 ledger is not initialized')
        state = json.loads(row[0])
        settings = state['settings']
        if expected_strategy is not None and settings['strategy'] != expected_strategy:
            raise ValueError('Unexpected strategy; fees were not changed')
        model = settings['model']
        old_commission = model['commission_bps']
        old_tax = model.get('sell_tax_bps', 0)
        if old_commission not in (1.5, 2) or old_tax not in (0, 5, 10):
            raise RuntimeError('Unexpected K9 fee settings; reconcile before migration')
        if model['minimum_fee_cents'] != 500:
            raise RuntimeError('Unexpected K9 minimum fee; reconcile before migration')
        if state['fingerprint'] != hashlib.sha256(encode(settings).encode()).hexdigest():
            raise RuntimeError('K9 ledger settings fingerprint mismatch')
        if old_commission == 1.5 and old_tax == 5:
            db.commit()
            return
        if any(o['status'] in ('OPEN', 'PARTIAL') for o in state['orders']):
            raise RuntimeError('Cannot change fees while orders are open')
        model['commission_bps'] = 1.5
        model['sell_tax_bps'] = 5
        state['fingerprint'] = hashlib.sha256(encode(settings).encode()).hexdigest()
        db.execute('UPDATE state SET body=? WHERE id=1', (encode(state),))
        now = int(time.time() * 1000)
        if old_commission != 1.5:
            db.execute('INSERT INTO events(timestamp, kind, body) VALUES (?, ?, ?)',
                       (now, 'COMMISSION_CHANGE',
                        encode({'old_bps': old_commission, 'new_bps': 1.5})))
        if old_tax != 5:
            db.execute('INSERT INTO events(timestamp, kind, body) VALUES (?, ?, ?)',
                       (now, 'SELL_TAX_CHANGE',
                        encode({'old_bps': old_tax, 'new_bps': 5})))
        db.commit()


class XtDataMarket:
    """Read QMT local history and subscribed ticks without account/order APIs."""

    def __init__(self, xtdata=None, batch_size: int = HISTORY_BATCH_SIZE, *, partial_quotes=False):
        if xtdata is None:
            from xtquant import xtdata as qmt_xtdata
            xtdata = qmt_xtdata
        self.xtdata = xtdata
        self.batch_size = batch_size
        self.partial_quotes = partial_quotes
        self.subscriptions = {}
        self.details = {}
        self.details_day = None
        self.names = {}
        self.symbols = ()

    def refresh_universe(self):
        raw = self.xtdata.get_stock_list_in_sector(SECTOR)
        if not isinstance(raw, (list, tuple)) or not raw:
            raise MarketNotReady('QMT returned an empty沪深A股 sector')
        details, names, symbols = {}, {}, []
        for symbol in sorted(set(str(item) for item in raw)):
            if not strategy.is_candidate_symbol(symbol):
                continue
            detail = self.xtdata.get_instrument_detail(symbol)
            if not isinstance(detail, dict):
                continue
            name = str(detail.get('InstrumentName') or '')
            if not strategy.is_candidate_symbol(symbol, name):
                continue
            symbols.append(symbol)
            details[symbol] = detail
            names[symbol] = name
        if len(symbols) < strategy.TOP_N:
            raise MarketNotReady('Too few named, eligible A-share instruments from QMT')
        self.symbols = tuple(symbols)
        self.details.update(details)
        self.names.update(names)
        return self.symbols, dict(self.names)

    def calendar(self, today: str) -> list[str]:
        dates = self.xtdata.get_trading_dates('SH', '20200101', today, -1)
        result = [normalize_date(value) for value in dates or []]
        if not result or result != sorted(set(result)) or result[-1] > today:
            raise MarketNotReady('QMT returned an invalid exchange calendar')
        return result

    def history(self, previous_day: str):
        if not self.symbols:
            self.refresh_universe()
        start_day = (datetime.strptime(previous_day, '%Y%m%d') - timedelta(days=420)).strftime('%Y%m%d')
        bars = {}
        for offset in range(0, len(self.symbols), self.batch_size):
            batch = self.symbols[offset:offset + self.batch_size]
            self.xtdata.download_history_data2(
                list(batch), '1d', start_day, previous_day + '235959',
                incrementally=True)
            result = self.xtdata.get_market_data_ex(
                list(FIELDS), list(batch), '1d', start_day, previous_day + '235959',
                strategy.HISTORY_COUNT, 'front_ratio', False)
            if not isinstance(result, dict):
                raise MarketNotReady('QMT returned invalid K9 daily history')
            bars.update({symbol: frame for symbol, frame in result.items()
                         if symbol in batch and frame is not None and not frame.empty})
            LOG.info('K9_HISTORY_BATCH %d/%d symbols=%d loaded=%d',
                     min(offset + self.batch_size, len(self.symbols)), len(self.symbols),
                     len(batch), len(bars))
        return bars, dict(self.names)

    def check_actions(self, symbols, start: str, end: str):
        start_day, end_day = normalize_date(start), normalize_date(end)
        if start_day > end_day:
            raise RuntimeError('Invalid corporate-action date range')
        for symbol in sorted(set(symbols)):
            try:
                factors = self.xtdata.get_divid_factors(
                    symbol, start_time=start_day, end_time=end_day)
            except Exception as exc:
                raise RuntimeError(
                    'corporate-action query failed for {}: {}'.format(symbol, exc)) from exc
            if factors is None or not hasattr(factors, 'empty') \
                    or not hasattr(factors, 'index'):
                raise RuntimeError('corporate-action query failed or returned unsupported data: '
                                   + symbol)
            if factors.empty:
                continue
            try:
                dates = sorted({normalize_date(value) for value in factors.index})
            except (TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError(
                    'corporate-action query returned invalid dates: ' + symbol) from exc
            matched = [day for day in dates if start_day <= day <= end_day]
            if matched:
                raise RuntimeError(
                    'CORPORATE_ACTION_RECONCILIATION_REQUIRED: {} {}-{} dates={}'.format(
                        symbol, start_day, end_day, ','.join(matched)))

    def subscribe(self, symbols):
        for symbol in sorted(set(symbols) - set(self.subscriptions)):
            try:
                seq = self.xtdata.subscribe_quote(symbol, period='tick')
                if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
                    raise MarketNotReady('QMT tick subscription failed: ' + symbol)
            except (MarketNotReady, RuntimeError, OSError, ValueError) as exc:
                if not self.partial_quotes:
                    raise
                LOG.warning('K9_SUBSCRIBE_DEFERRED %s %s', symbol, exc)
                continue
            self.subscriptions[symbol] = seq

    def quotes(self, symbols, model):
        symbols = sorted(set(symbols))
        if not symbols:
            return {}
        self.subscribe(symbols)
        if self.partial_quotes:
            symbols = [s for s in symbols if s in self.subscriptions]
            if not symbols:
                return {}
        raw = self.xtdata.get_full_tick(symbols)
        if not isinstance(raw, dict):
            raise MarketNotReady('QMT returned an invalid full-tick response')
        today = date_at(int(time.time() * 1000))
        if self.details_day != today:
            self.details.clear()
            self.details_day = today
        quotes = {}
        for symbol in symbols:
            detail = self.details.get(symbol)
            if detail is None:
                try:
                    detail = self.xtdata.get_instrument_detail(symbol)
                except (RuntimeError, OSError, ValueError) as exc:
                    if not self.partial_quotes:
                        raise
                    LOG.warning('K9_DETAIL_DEFERRED %s %s', symbol, exc)
                    continue
                if isinstance(detail, dict):
                    self.details[symbol] = detail
                    self.names[symbol] = str(detail.get('InstrumentName') or '')
            tick = raw.get(symbol)
            if not isinstance(detail, dict) or not isinstance(tick, dict):
                continue
            try:
                quotes[symbol] = quote_from_tick(symbol, tick, detail, model)
            except (MarketNotReady, TypeError, ValueError, KeyError) as exc:
                LOG.warning('K9_QUOTE_REJECTED %s %s', symbol, exc)
        return quotes

    def close(self):
        failures = []
        for symbol, seq in list(self.subscriptions.items()):
            try:
                self.xtdata.unsubscribe_quote(seq)
            except Exception as exc:
                failures.append(symbol + ':' + str(exc))
        self.subscriptions.clear()
        if failures:
            LOG.warning('QMT unsubscribe errors: %s', '; '.join(failures))


def quote_is_current(quote, now: int, model: Model) -> bool:
    return (
        not quote.halted
        and 0 <= now - quote.timestamp <= model.max_quote_age_ms
        and date_at(quote.timestamp) == date_at(now)
    )


def quote_is_actionable(quote, now: int, model: Model) -> bool:
    return quote_is_current(quote, now, model) and bool(quote.bids) and bool(quote.asks)


def read_report(path: Path) -> dict:
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute('SELECT body FROM state WHERE id=1').fetchone()
        if not row:
            raise FileNotFoundError('K9 ledger is not initialized: ' + str(path))
        state = json.loads(row[0])
        counts = dict(db.execute('SELECT kind, COUNT(*) FROM events GROUP BY kind'))
        fill_rows = [json.loads(row[0]) for row in db.execute(
            "SELECT body FROM events WHERE kind='FILL' ORDER BY id")]
        signals = [json.loads(row[0]) for row in db.execute(
            "SELECT body FROM events WHERE kind='SIGNAL' ORDER BY id DESC LIMIT 1")]
    return {
        'mode': 'LOCAL_SIMULATION_ONLY',
        'strategy': strategy.STRATEGY_LABEL,
        'db': str(path),
        'cash_cents': state['cash'],
        'positions': state['positions'],
        'open_orders': [order for order in state['orders'] if order['status'] in ('OPEN', 'PARTIAL')],
        'event_counts': counts,
        'fill_count': len(fill_rows),
        'buy_fills': sum(item['side'] == 'BUY' for item in fill_rows),
        'sell_fills': sum(item['side'] == 'SELL' for item in fill_rows),
        'fees_cents': sum(item['fee_cents'] for item in fill_rows),
        'sell_tax_cents': sum(item.get('sell_tax_cents', 0) for item in fill_rows),
        'last_signal': signals[0] if signals else None,
    }


def build_signal(market, previous_day: str, old: set[str]) -> dict:
    refresh_universe = getattr(market, 'refresh_universe', None)
    if refresh_universe:
        refresh_universe()
    bars, names = market.history(previous_day)
    try:
        data, last_history_day = strategy.assemble_factor_data(bars, names)
    except ValueError as exc:
        raise MarketNotReady(str(exc)) from exc
    if last_history_day != previous_day:
        raise MarketNotReady('K9 history is not complete through ' + previous_day)
    scores, raw_factors = strategy.score_latest(data, names)
    if len(scores) < strategy.TOP_N:
        raise MarketNotReady(
            'Only {} K9 candidates passed history/liquidity filters; need {}'.format(
                len(scores), strategy.TOP_N))
    selected = strategy.choose_targets(scores, old, strategy.TOP_N)
    if not selected:
        raise MarketNotReady('K9 produced no target holdings')
    ranked = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))
    inspect_symbols = ranked[:max(strategy.TOP_N * 2, 200)]
    diagnostics = {
        symbol: {
            'score': scores[symbol],
            'factors': {factor: raw_factors[factor].get(symbol)
                        for factor in strategy.FACTORS},
        }
        for symbol in inspect_symbols
    }
    return {
        'selected': sorted(selected, key=lambda symbol: (-scores.get(symbol, -math.inf), symbol)),
        'scores': diagnostics,
        'candidate_count': len(scores),
    }


def _prepare_signal_in_child(previous_day, old, output, log_path):
    configure_logging(log_path)
    try:
        result = build_signal(XtDataMarket(), previous_day, old)
    except MarketNotReady as exc:
        payload = {'error': str(exc)}
    else:
        payload = {'signal': result}
    output.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


class SignalWorker:
    """Keep blocking QMT history calls outside the Tick loop and ledger writer."""

    def __init__(self, log_path: Path, *, target=None):
        self.target = target
        self.log_path = log_path
        self.process = None
        self.directory = None
        self.previous_day = None
        self.deadline = 0.0

    def poll(self, previous_day: str, old: set[str]) -> dict | None:
        if self.process is not None and self.previous_day != previous_day:
            self.close()
        if self.process is None:
            self.directory = tempfile.TemporaryDirectory(prefix='k9-signal-')
            output = Path(self.directory.name) / 'result.json'
            self.process = multiprocessing.get_context('spawn').Process(
                target=self.target or _prepare_signal_in_child,
                args=(previous_day, old, output, self.log_path), daemon=True)
            try:
                self.process.start()
            except (OSError, RuntimeError) as exc:
                self.close()
                raise MarketNotReady('Could not start K9 signal worker: ' + str(exc)) from exc
            self.previous_day = previous_day
            self.deadline = time.monotonic() + SIGNAL_TIMEOUT_SECONDS
            LOG.info('K9_HISTORY_WORKER pid=%s previous_day=%s', self.process.pid, previous_day)
            return None
        if self.process.exitcode is None:
            if time.monotonic() < self.deadline:
                return None
            self.close()
            raise MarketNotReady(f'K9 daily signal timed out after {SIGNAL_TIMEOUT_SECONDS}s')
        try:
            if self.process.exitcode != 0:
                raise MarketNotReady(f'K9 signal worker exited with code {self.process.exitcode}')
            output = Path(self.directory.name) / 'result.json'
            try:
                payload = json.loads(output.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise MarketNotReady('Could not read K9 signal worker result: ' + str(exc)) from exc
            if 'error' in payload:
                raise MarketNotReady(payload['error'])
            return payload['signal']
        finally:
            self.close()

    def close(self):
        if self.process is not None:
            if self.process.pid is not None:
                if self.process.is_alive():
                    self.process.kill()
                self.process.join()
            self.process.close()
            self.process = None
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None


class K9Rotation:
    def __init__(self, ledger: Ledger, market: XtDataMarket, clock=None, signal_worker=None):
        self.ledger = ledger
        self.market = market
        self.signal_worker = signal_worker
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.day = None
        self.signal = None
        self.last_nav = 0
        self.last_wait = None
        self.next_signal_retry = 0
        self.checked_saved_signal = False

    def _restore_selection(self, now, today, previous_day):
        # A restart can fall between publishing SIGNAL and the first usable tick.
        # Stop at TRADING_DAY so a new session never scans earlier sessions.
        row = self.ledger.db.execute(
            "SELECT timestamp, kind, body FROM events WHERE kind IN ('SIGNAL', 'TRADING_DAY') "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if not row or row[1] != 'SIGNAL' or row[0] > now or date_at(row[0]) != today:
            return False
        saved = json.loads(row[2])
        selected = saved.get('selected')
        if (saved.get('strategy_version') != strategy.STRATEGY_VERSION
                or saved.get('strategy') != strategy.STRATEGY_LABEL
                or saved.get('previous_day') != previous_day
                or not isinstance(selected, list) or not selected
                or not all(isinstance(s, str) and s for s in selected)
                or len(set(selected)) != len(selected)):
            return False
        self.signal = dict(day=today, previous_day=previous_day, selected=selected)
        self.day = today
        LOG.info('K9_SIGNAL_RESTORED day=%s previous_day=%s selected=%d',
                 today, previous_day, len(selected))
        return True

    def _signal_for_day(self, now: int, today: str, previous_day: str):
        if self.signal_worker is not None and not self.checked_saved_signal:
            self.checked_saved_signal = True
            if self._restore_selection(now, today, previous_day):
                return
        old = set(self.ledger.state['positions'])
        if self.signal_worker is None:
            result = build_signal(self.market, previous_day, old)
        else:
            result = self.signal_worker.poll(previous_day, old)
        if result is None:
            self._wait(now, 'preparing K9 daily signal through ' + previous_day)
            return
        self.signal = dict(result, day=today, previous_day=previous_day)
        self.day = today
        with self.ledger.transaction():
            self.ledger.event(now, 'SIGNAL', {
                'strategy': strategy.STRATEGY_LABEL,
                'strategy_version': strategy.STRATEGY_VERSION,
                'previous_day': previous_day,
                'candidate_count': self.signal['candidate_count'],
                'selected': self.signal['selected'],
                'diagnostics_top200': self.signal['scores'],
                'pool_assumptions': {
                    'sector': SECTOR,
                    'minimum_20d_average_turnover_cny': strategy.MIN_AVERAGE_TURNOVER_CNY,
                    'excluded': ['ST/delist names', 'STAR Market', 'Beijing Stock Exchange'],
                    'industry_neutralization': False,
                    'model': strategy.STRATEGY_LABEL,
                },
            })

    def _record_limit_up_exclusions(self, now: int, quotes, candidates):
        ledger = self.ledger
        state = ledger.state
        today = date_at(now)
        saved = state.get('k9_limit_up') or {}
        excluded = set(saved['symbols']) if saved.get('day') == today else set()
        new = set()
        for symbol in set(candidates) - excluded:
            quote = quotes.get(symbol)
            if quote is not None and quote_is_current(quote, now, ledger.model):
                if quote.last == quote.upper or (quote.bids and quote.bids[0][0] == quote.upper):
                    new.add(symbol)
        if not new:
            return excluded

        excluded.update(new)
        plan = state['plan']
        with ledger.transaction():
            state['k9_limit_up'] = {'day': today, 'symbols': sorted(excluded)}
            if plan and plan['day'] == today:
                allocation = plan.get('allocation')
                if allocation:
                    allocation['pending'] = [s for s in allocation['pending'] if s not in new]
                for symbol in new:
                    plan['targets'][symbol] = state['positions'].get(symbol, {}).get('quantity', 0)
                    plan['weights'][symbol] = 0.0
                for order in ledger.open_orders():
                    if order['side'] == 'BUY' and order['symbol'] in new:
                        ledger._cancel(order, now, 'K9 upper price limit reached')
            ledger.event(now, 'K9_LIMIT_UP_EXCLUDED', {
                'day': today, 'symbols': sorted(new),
                'upper_prices_milli': {symbol: quotes[symbol].upper for symbol in sorted(new)},
            })
        return excluded

    def _ready(self, now, quotes, symbol):
        quote = quotes.get(symbol)
        if quote is None or not quote_is_actionable(quote, now, self.ledger.model):
            return False
        mark = self.ledger.state['marks'].get(symbol)
        return (not mark or quote.timestamp > mark['timestamp']
                or (quote.timestamp == mark['timestamp'] and not mark.get('blocked')))

    def _allocate(self, allocation, symbols, quotes):
        count = allocation['target_count']
        shares = strategy.allocate_shares(
            symbols, {s: quotes[s].last for s in symbols}, allocation['equity_cents'],
            budget_bps=strategy.EXPOSURE_BPS, target_count=count,
            minimum_fee_cents=self.ledger.model.minimum_fee_cents)
        weight = min(strategy.EXPOSURE_BPS / 10_000 / count,
                     strategy.MAX_POSITION_BPS / 10_000)
        return shares, {s: weight if qty else 0.0 for s, qty in shares.items()}

    def _prepare_plan(self, now: int, quotes):
        signal = self.signal
        selected = set(signal['selected'])
        excluded = self._record_limit_up_exclusions(now, quotes, selected) & selected
        eligible = [symbol for symbol in signal['selected'] if symbol not in excluded]
        ready = [s for s in eligible if self._ready(now, quotes, s)]
        if not ready:
            self._wait(now, 'waiting for fresh quotes for 0/{} K9 candidates: {}'.format(
                len(eligible), ','.join(eligible[:5])))
            return
        # Preserve the original denominator and valuation even across a restart.
        missing = sorted(set(eligible) - set(ready))
        target_count = len(signal['selected'])
        allocation = {
            'equity_cents': self.ledger.snapshot(now)['equity_cents'],
            'target_count': target_count, 'pending': missing,
        }
        positions = self.ledger.state['positions']
        targets = {s: p['quantity'] if s in selected else 0 for s, p in positions.items()}
        # Zero placeholders keep unheld candidates in the subscription after restart.
        for symbol in eligible:
            targets.setdefault(symbol, 0)
        weights = dict.fromkeys(targets, 0.0)
        shares, ready_weights = self._allocate(allocation, ready, quotes)
        targets.update(shares)
        weights.update(ready_weights)
        with self.ledger.transaction():
            self.ledger.set_plan(now, targets, weights)
            self.ledger.state['plan'].update(allocation=allocation, require_two_sided=True)
            self.ledger.event(now, 'K9_TARGETS', {
                'signal_day': signal['day'], 'previous_day': signal['previous_day'],
                'selected_count': target_count, 'quote_ready_count': len(ready),
                'budget_bps': strategy.EXPOSURE_BPS,
                'equity_cents': allocation['equity_cents'], 'target_shares': targets,
                'unpriced_candidates': missing,
                'deferred_exits': sorted(s for s in positions.keys() - selected
                                         if not self._ready(now, quotes, s)),
                'limit_up_excluded': sorted(excluded),
            })
        LOG.info('K9_PLAN day=%s selected=%d ready=%d exposure_bps=%d',
                 signal['day'], target_count, len(ready), strategy.EXPOSURE_BPS)
        self.signal = None
        self.last_wait = None

    def _price_pending(self, now, quotes, plan):
        allocation = plan['allocation']
        ready = [s for s in allocation['pending'] if self._ready(now, quotes, s)]
        if not ready:
            return
        shares, weights = self._allocate(allocation, ready, quotes)
        with self.ledger.transaction():
            plan['targets'].update(shares)
            plan['weights'].update(weights)
            allocation['pending'] = [s for s in allocation['pending'] if s not in shares]
            self.ledger.event(now, 'K9_TARGETS_UPDATED', {
                'signal_day': plan['day'], 'target_shares': shares,
                'unpriced_candidates': allocation['pending'],
            })

    def _wait(self, now: int, reason: str):
        if reason == self.last_wait:
            return
        LOG.warning('K9_WAIT %s', reason)
        with self.ledger.transaction():
            self.ledger.event(now, 'WAIT_FOR_QUOTES', {'reason': reason})
        self.last_wait = reason

    def _position_open_dates(self):
        quantities = {}
        opened = {}
        rows = self.ledger.db.execute(
            "SELECT timestamp, body FROM events WHERE kind='FILL' ORDER BY id").fetchall()
        for timestamp, body in rows:
            fill = json.loads(body)
            symbol = fill.get('symbol')
            side = fill.get('side')
            quantity = fill.get('quantity')
            if not symbol or side not in ('BUY', 'SELL') \
                    or type(quantity) is not int or quantity <= 0:
                raise RuntimeError('Cannot reconstruct held shares from K9 fill history')
            held = quantities.get(symbol, 0)
            if side == 'BUY':
                if not held:
                    opened[symbol] = date_at(timestamp)
                quantities[symbol] = held + quantity
            else:
                if quantity > held:
                    raise RuntimeError('K9 fill history contains an unmatched sale: ' + symbol)
                quantities[symbol] = held - quantity
                if not quantities[symbol]:
                    opened.pop(symbol, None)
        positions = self.ledger.state['positions']
        for symbol, position in positions.items():
            if quantities.get(symbol, 0) != position['quantity'] or symbol not in opened:
                raise RuntimeError('Cannot reconcile K9 held quantity from fills: ' + symbol)
        return {symbol: opened[symbol] for symbol in positions}

    def _check_actions(self, today: str):
        state = self.ledger.state
        checked = state.get('actions_checked')
        if checked == today:
            return
        checker = getattr(self.market, 'check_actions', None)
        if not callable(checker):
            raise RuntimeError('Corporate-action check is unavailable; stop K9 paper run')
        if checked and checked > today:
            raise RuntimeError('Corporate-action check date moved backwards')
        if state['positions']:
            opened = self._position_open_dates()
            for symbol, opened_on in opened.items():
                start = max(
                    checked or opened_on,
                    (datetime.strptime(opened_on, '%Y%m%d') + timedelta(days=1))
                    .strftime('%Y%m%d'))
                if start <= today:
                    checker([symbol], start, today)
        else:
            checker([], checked or state.get('anchor') or today, today)
        with self.ledger.transaction():
            self.ledger.state['actions_checked'] = today

    def _orders(self, now: int, quotes):
        ledger = self.ledger
        state = ledger.state
        plan = state['plan']
        if not plan:
            return
        targets = plan['targets']
        allocation = plan.get('allocation')
        if allocation:
            quotes = {s: q for s, q in quotes.items() if self._ready(now, quotes, s)}

        def attempted(symbol, side):
            # A cancelled order is not a working exit. Timeouts and session
            # restarts cancel the whole order, so treating CANCELLED as final
            # would leave the remaining position excess permanently blocking
            # every buy. Retry it while the same plan is still active; a
            # limit-up exclusion has already lowered that target to holdings,
            # and the Transformer cap keeps filtering its out-of-range quotes.
            return any(
                order['plan_day'] == plan['day'] and order['symbol'] == symbol
                and order['side'] == side
                and order['status'] in ('OPEN', 'PARTIAL', 'FILLED')
                for order in state['orders'])

        for symbol, position in list(state['positions'].items()):
            difference = position['quantity'] - targets.get(symbol, 0)
            if difference < LOT or attempted(symbol, 'SELL') or symbol not in quotes:
                continue
            quote = quotes[symbol]
            if not quote_is_actionable(quote, now, ledger.model):
                continue
            quantity = min(difference, ledger.available_shares(symbol)) // LOT * LOT
            limit = max(quote.lower, quote.last * (10_000 - PRICE_BUFFER_BPS)
                        // (10_000 * quote.tick_size) * quote.tick_size)
            quantity = min(quantity, ledger.model.child_order_notional_cents * 10
                           // limit // LOT * LOT)
            if quantity:
                ledger.submit(now, symbol, 'SELL', quantity, limit, quote.last, quote.tick_size,
                              retry_cancelled=True)
        # Unavailable exits stay on the watch list and in market value. Only
        # tradable exits hold up buys for plans that support partial quotes.
        if any(order['side'] == 'SELL' and (not allocation or order['symbol'] in quotes)
               for order in ledger.open_orders()) or any(
                position['quantity'] > targets.get(symbol, 0) and (not allocation or symbol in quotes)
                for symbol, position in state['positions'].items()):
            return

        snapshot = ledger.snapshot(now)
        pending_cash = 0
        if allocation and allocation['pending']:
            budget = per_name_budget(allocation['equity_cents'], strategy.EXPOSURE_BPS,
                                     allocation['target_count'])
            for symbol in allocation['pending']:
                held = state['positions'].get(symbol)
                value = notional(state['marks'][symbol]['price'], held['quantity']) if held else 0
                pending_cash += max(0, budget - value)
        exposure_limit = snapshot['equity_cents'] * strategy.EXPOSURE_BPS // 10_000
        reserved_buys = sum(
            notional(order['limit'], order['remaining'])
            for order in ledger.open_orders() if order['side'] == 'BUY')
        exposure_left = max(
            0, exposure_limit - snapshot['market_value_cents'] - reserved_buys - pending_cash)
        for symbol, target in targets.items():
            held = state['positions'].get(symbol, {}).get('quantity', 0)
            difference = target - held
            if difference < LOT or attempted(symbol, 'BUY') or symbol not in quotes:
                continue
            quote = quotes[symbol]
            if not quote_is_actionable(quote, now, ledger.model):
                continue
            limit = min(quote.upper, ceil_div(
                quote.last * (10_000 + PRICE_BUFFER_BPS),
                10_000 * quote.tick_size) * quote.tick_size)
            spendable = max(0, ledger.available_cash() - pending_cash)
            quantity = min(
                difference,
                ledger.model.child_order_notional_cents * 10 // limit // LOT * LOT,
                spendable * 10 // limit // LOT * LOT,
                exposure_left * 10 // limit // LOT * LOT,
            )
            quantity = quantity // LOT * LOT
            while quantity and notional(limit, quantity) + ledger.model.fee(
                    notional(limit, quantity)) > spendable:
                quantity -= LOT
            if quantity:
                ledger.submit(now, symbol, 'BUY', quantity, limit, quote.last, quote.tick_size,
                              retry_cancelled=True)
                exposure_left -= notional(limit, quantity)

    def step(self, now: int):
        today = date_at(now)
        if self.signal and self.signal['day'] != today:
            self.signal = None
        ledger = self.ledger
        ledger.heartbeat(now, today)
        in_session = trading_time(now)
        local_time = datetime.fromtimestamp(now / 1000, CHINA)
        can_prepare = (self.signal_worker is not None and self.day != today
                       and local_time.weekday() < 5 and 9 <= local_time.hour < 15)
        if not in_session and not can_prepare:
            return
        try:
            dates = self.market.calendar(today)
        except MarketNotReady as exc:
            self._wait(now, str(exc))
            return
        if today not in dates or len(dates) < 2:
            return
        if in_session:
            self._check_actions(today)
        previous_day = dates[-2] if dates[-1] == today else dates[-1]
        if self.day != today:
            if ledger.state['last_signal_day'] == today:
                self.day = today
            elif now >= self.next_signal_retry:
                try:
                    self._signal_for_day(now, today, previous_day)
                except MarketNotReady as exc:
                    self.next_signal_retry = now + 60_000
                    self._wait(now, str(exc))
        if not in_session:
            return
        plan = ledger.state['plan']
        wanted = set(ledger.state['positions'])
        if self.signal:
            wanted.update(self.signal['selected'])
        elif plan and plan['day'] == today:
            wanted.update(plan['targets'])
        try:
            quotes = self.market.quotes(wanted, ledger.model)
        except MarketNotReady as exc:
            self._wait(now, str(exc))
            return
        now = self.clock()
        if date_at(now) != today or not trading_time(now):
            return
        if plan and plan['day'] == today:
            positions = ledger.state['positions']
            buy_targets = {
                symbol for symbol, target in plan['targets'].items()
                if target > positions.get(symbol, {}).get('quantity', 0)
            }
            buy_targets.update(plan.get('allocation', {}).get('pending', ()))
            self._record_limit_up_exclusions(now, quotes, buy_targets)
        for quote in quotes.values():
            ledger.observe(quote, now)
        if self.signal:
            self._prepare_plan(now, quotes)
        elif plan and plan['day'] == today and plan.get('allocation'):
            self._price_pending(now, quotes, plan)
        if ledger.state['plan'] and ledger.state['plan']['day'] == today:
            self._orders(now, quotes)
        if now - self.last_nav >= 60_000:
            snapshot = ledger.record_nav(now)
            LOG.info('K9_NAV %s', json.dumps(snapshot, sort_keys=True))
            self.last_nav = now


def check_data(market: XtDataMarket):
    symbols, names = market.refresh_universe()
    sample = ['000001.SZ', '600000.SH']
    today = datetime.now(CHINA).strftime('%Y%m%d')
    calendar = market.calendar(today)
    previous = calendar[-2] if calendar[-1] == today and len(calendar) > 1 else calendar[-1]
    hist = market.xtdata.get_market_data_ex(
        list(FIELDS), sample, '1d', '', previous + '235959', 3, 'front_ratio', False)
    market.subscribe(['000001.SZ'])
    time.sleep(1)
    tick = market.xtdata.get_full_tick(['000001.SZ']).get('000001.SZ', {})
    detail = market.xtdata.get_instrument_detail('000001.SZ') or {}
    timestamp = int(tick.get('time') or 0)
    now = int(time.time() * 1000)
    report = {
        'mode': 'READ_ONLY_QMT_DATA_CHECK',
        'python': sys.version.split()[0],
        'universe_count': len(symbols),
        'candidate_sample_names': {key: names.get(key) for key in sample},
        'history_rows': {key: len(hist[key]) for key in sample if key in hist},
        'history_fields': sorted(hist[sample[0]].columns) if sample[0] in hist else [],
        'tick_timestamp': timestamp,
        'tick_age_ms': now - timestamp if timestamp else None,
        'tick_fresh_10s': bool(timestamp and 0 <= now - timestamp <= 10_000),
        'volume': tick.get('volume'),
        'pvolume': tick.get('pvolume'),
        'volume_to_pvolume_ratio': (
            round(float(tick['pvolume']) / float(tick['volume']), 4)
            if tick.get('volume') and tick.get('pvolume') else None),
        'bid_depth_first_level': (tick.get('bidVol') or [None])[0],
        'instrument_name': detail.get('InstrumentName'),
        'price_tick': detail.get('PriceTick'),
        'not_a_broker_or_order_test': True,
    }
    return report


def configure_logging(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    for handler in root.handlers:
        handler.close()
    root.handlers.clear()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    file_handler = logging.FileHandler(path, encoding='utf-8')
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--check-data', action='store_true')
    modes.add_argument('--init', action='store_true')
    modes.add_argument('--run', action='store_true')
    modes.add_argument('--report', action='store_true')
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--log', type=Path, default=DEFAULT_LOG)
    parser.add_argument('--capital', type=int, help='Virtual CNY; required with --init')
    parser.add_argument('--child-order-notional-cny', type=int, default=50_000)
    parser.add_argument('--poll-seconds', type=float, default=POLL_SECONDS)
    args = parser.parse_args(argv)
    configure_logging(args.log)
    if sys.version_info < (3, 12):
        parser.error('Use the QMT Python 3.12 environment for this manager')
    if args.report:
        print(json.dumps(read_report(args.db), ensure_ascii=False, indent=2))
        return 0
    if args.check_data:
        market = XtDataMarket()
        try:
            print(json.dumps(check_data(market), ensure_ascii=False, indent=2))
            return 0
        finally:
            market.close()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    if args.init:
        if args.capital is None:
            parser.error('--capital is required with --init')
        model = create_model(args.capital, args.child_order_notional_cny)
    with writer_lock(args.db):
        if not args.init:
            migrate_commission(args.db, strategy.strategy_fingerprint())
            model = load_model(args.db)
        ledger = Ledger(args.db, model, strategy.strategy_fingerprint())
        market = None
        signal_worker = None
        try:
            if args.init:
                print('Initialized K9 LOCAL SIMULATION ledger:', args.db)
                print('No broker account or order API is read or called.')
                return 0
            if not math.isfinite(args.poll_seconds) or not 0.5 <= args.poll_seconds <= 5:
                parser.error('--poll-seconds must be between 0.5 and 5')
            market = XtDataMarket(partial_quotes=True)
            now = int(time.time() * 1000)
            ledger.recover(now)
            LOG.warning('K9 LOCAL SIMULATION ONLY; xtdata market data; no broker orders')
            signal_worker = SignalWorker(args.log)
            rotation = K9Rotation(ledger, market, signal_worker=signal_worker)
            while True:
                rotation.step(int(time.time() * 1000))
                time.sleep(args.poll_seconds)
        except KeyboardInterrupt:
            ledger.stop(int(time.time() * 1000), 'operator stopped')
            return 0
        except Exception as exc:
            ledger.stop(int(time.time() * 1000), str(exc))
            raise
        finally:
            if signal_worker is not None:
                signal_worker.close()
            ledger.close()
            if market is not None:
                market.close()


if __name__ == '__main__':
    raise SystemExit(main())
