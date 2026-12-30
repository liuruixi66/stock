"""Experimental Transformer paper trading using QMT data and a separate ledger.

QMT PB and static industries are approximations; no broker order API is used.
"""
from __future__ import annotations

import argparse
import faulthandler
import json
import logging
import math
import multiprocessing
import tempfile
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
import pandas as pd

from paper_trading import k9_factor_paper as strategy
from paper_trading.internal_feed import MarketNotReady
from paper_trading.local_paper import CHINA, Ledger, ceil_div, date_at, trading_time, writer_lock
from paper_trading.run_k9_factor_paper import (
    K9Rotation, XtDataMarket, PRICE_BUFFER_BPS, configure_logging, create_model, load_model, normalize_date,
)
from paper_trading.transformer_factors import select_windows, training_scores
from paper_trading.transformer_inference import predict_adaptive
from paper_trading.transformer_qmt_panel import assemble_qmt_panel

LOG = logging.getLogger('transformer_paper')
FINGERPRINT = 'transformer_step2000_qmt_approx_v1|cuda:1|horizon20|k9-pool|top100|50pct'
DATA = Path(__file__).with_name('local_paper_data')
DEFAULT_DB = DATA / 'transformer_paper.sqlite3'
DEFAULT_LOG = DATA / 'transformer_paper.log'
DEFAULT_CACHE = DATA / 'transformer_signal_cache.json'
INDUSTRY = Path(__file__).parents[1] / 'K9_RealData_Package_20261204' / 'K9_RealData_Package_20261204' / 'panel' / 'industry_static.csv'
HISTORY_SESSIONS = 440
MAX_BUY_PREMIUM_BPS = 300  # User-selected experimental limit; not historically calibrated.


def buy_within_limit(quote, reference_close):
    try:
        reference = Decimal(str(reference_close)) * 1000
        if not reference.is_finite() or reference <= 0 or not quote.asks:
            return False
        limit = min(quote.upper, ceil_div(quote.last * (10_000 + PRICE_BUFFER_BPS),
                                         10_000 * quote.tick_size) * quote.tick_size)
        return max(quote.last, quote.asks[0][0], limit) * 10_000 <= reference * (10_000 + MAX_BUY_PREMIUM_BPS)
    except (InvalidOperation, ValueError, TypeError, AttributeError, ZeroDivisionError):
        return False


class GuardedMarket(XtDataMarket):
    """Cancel over-cap buys before their next tick reaches the simulator."""
    def __init__(self, ledger, *, partial_quotes=False):
        super().__init__(partial_quotes=partial_quotes)
        self.ledger = ledger

    def quotes(self, symbols, model):
        quotes = super().quotes(symbols, model)
        state = self.ledger.state
        guard = state.get('transformer_reference') or {}
        references = guard.get('prices', {}) if guard.get('day') == state.get('day') else {}
        cancel = [o for o in self.ledger.open_orders() if o['side'] == 'BUY' and o['symbol'] in quotes
                  and not buy_within_limit(quotes[o['symbol']], references.get(o['symbol']))]
        if cancel:
            with self.ledger.transaction():
                for order in cancel:
                    self.ledger._cancel(order, int(time.time() * 1000), 'Transformer buy exceeds reference cap')
        return quotes


def cuda0_needed(previous_day, now=None):
    local = now or datetime.now(CHINA)
    return local.strftime('%Y%m%d') > previous_day and (local.hour, local.minute) >= (9, 15)


def rank_predictions(symbols, predictions, minimum=100, top_n=100):
    values = np.asarray(predictions)
    if (values.shape != (len(symbols), 20) or not np.isfinite(values).all()
            or len(set(symbols)) != len(symbols)):
        raise ValueError('Invalid Transformer prediction array or stock axis')
    if len(symbols) < minimum or top_n < 1:
        raise ValueError('Insufficient model candidates')
    scores = {symbol: float(values[i, 19]) for i, symbol in enumerate(symbols)}
    ranked = sorted(symbols, key=lambda s: (-scores[s], s))
    return {'selected': ranked[:top_n], 'candidate_count': len(ranked),
            'scores': {s: {'score': scores[s]} for s in ranked[:max(top_n * 2, 200)]}}


def build_signal(previous_day):
    # On this Windows installation torch must be loaded before xtquant.
    import torch  # noqa: F401

    market = XtDataMarket()
    try:
        symbols, _ = market.refresh_universe()
        dates = [normalize_date(x) for x in market.xtdata.get_trading_dates('SH', '20200101', previous_day, -1)]
        dates = sorted(set(d for d in dates if d <= previous_day))[-HISTORY_SESSIONS:]
        if len(dates) < 380 or dates[-1] != previous_day:
            raise MarketNotReady('Incomplete QMT trading calendar')
        industries = pd.read_csv(INDUSTRY, dtype=str).drop_duplicates('ts_code').set_index('ts_code')['industry'].to_dict()
        # Unmapped stocks cannot participate in industry normalization.
        symbols = [s for s in symbols if s in industries and isinstance(industries[s], str) and industries[s]]
        if len(symbols) < 100:
            raise MarketNotReady('Insufficient stocks with frozen industry labels')
        LOG.warning('TRANSFORMER_PREPARE universe=%d start=%s end=%s', len(symbols), dates[0], dates[-1])
        raw, adjusted, reports, actions = {}, {}, {}, {}
        for offset in range(0, len(symbols), 100):
            batch = symbols[offset:offset + 100]
            market.xtdata.download_history_data2(batch, '1d', dates[0], previous_day + '235959', incrementally=True)
            market.xtdata.download_financial_data2(batch, ['PershareIndex'], '20200101', previous_day)
            unadjusted = market.xtdata.get_market_data_ex(['open','high','low','close','preClose','amount'], batch, '1d', dates[0], previous_day, -1, 'none', False)
            adjusted_batch = market.xtdata.get_market_data_ex(['close'], batch, '1d', dates[0], previous_day, -1, 'front_ratio', False)
            financial = market.xtdata.get_financial_data(batch, ['PershareIndex'], '20200101', previous_day, report_type='announce_time')
            for symbol in batch:
                a, b = unadjusted.get(symbol), adjusted_batch.get(symbol)
                if a is None or b is None or a.empty or b.empty:
                    continue
                action = market.xtdata.get_divid_factors(symbol, start_time='20200101', end_time=previous_day)
                if not isinstance(action, pd.DataFrame):
                    continue
                raw[symbol], adjusted[symbol] = a, b
                reports[symbol] = financial.get(symbol, {}).get('PershareIndex', pd.DataFrame())
                actions[symbol] = action
            LOG.warning('TRANSFORMER_DATA %d/%d loaded=%d', min(offset + len(batch), len(symbols)), len(symbols), len(raw))
        if len(raw) < max(100, math.ceil(len(symbols) * 0.9)):
            raise MarketNotReady('Insufficient QMT histories: {}/{}'.format(len(raw), len(symbols)))
        panel = assemble_qmt_panel(pd.Index(dates), raw, adjusted, reports, actions, industries)
        LOG.warning('TRANSFORMER_FACTORS stocks=%d', len(raw))
        scores = training_scores(panel)
        indices, windows = select_windows(scores, panel['pool'].iloc[-60:].to_numpy(dtype=bool))
        selected_symbols = [panel['pool'].columns[i] for i in indices]
        if len(selected_symbols) < max(100, math.ceil(len(symbols) * 0.5)):
            raise MarketNotReady('Insufficient complete 60-day windows: {}/{}'.format(len(selected_symbols), len(symbols)))
        LOG.warning('TRANSFORMER_INFERENCE windows=%d device=cuda:1; cuda:0 assists near open', len(selected_symbols))
        predictions = predict_adaptive(windows, needs_assistance=lambda: cuda0_needed(previous_day), batch_size=64)
        result = rank_predictions(selected_symbols, predictions)
        references = panel['close'].iloc[-1]
        result['reference_close'] = {s: float(references[s]) for s in result['selected']
                                     if np.isfinite(references[s]) and references[s] > 0}
        if len(result['reference_close']) != len(result['selected']):
            raise MarketNotReady('Missing signal-day close for selected stocks')
        result['universe_count'] = len(symbols)
        result['source'] = 'QMT approximate PB, static frozen industry, front_ratio'
        return result
    finally:
        market.close()


def worker_entry(previous_day, output, log_path, cache_path):
    configure_logging(log_path)
    faulthandler.dump_traceback_later(45, repeat=True)
    try:
        payload = {'signal': build_signal(previous_day)}
        cache_path = Path(cache_path)
        temp = cache_path.with_suffix('.tmp')
        temp.write_text(json.dumps({'date': previous_day, 'fingerprint': FINGERPRINT,
                                    'completed_at_ms': int(time.time() * 1000),
                                    'signal': payload['signal']}, ensure_ascii=False), encoding='utf-8')
        temp.replace(cache_path)
    except Exception as exc:
        LOG.exception('TRANSFORMER_SIGNAL_FAILED')
        payload = {'error': type(exc).__name__ + ': ' + str(exc)}
    Path(output).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


class TransformerWorker:
    def __init__(self, log_path, cache_path=DEFAULT_CACHE):
        self.log_path, self.process, self.directory, self.previous_day = log_path, None, None, None
        self.cache_path = Path(cache_path)
        self.deadline = 0.0

    def cached(self, previous_day, before_ms=None):
        try:
            cache = json.loads(self.cache_path.read_text(encoding='utf-8'))
            if cache.get('date') != previous_day or cache.get('fingerprint') != FINGERPRINT:
                return None
            completed = cache.get('completed_at_ms')
            if type(completed) is not int or completed <= 0:
                return None
            if before_ms is not None and (completed >= before_ms or self.cache_path.stat().st_mtime_ns // 1_000_000 >= before_ms):
                return None
            signal = cache['signal']
            if not isinstance(signal.get('selected'), list) or not signal['selected'] or not isinstance(signal.get('scores'), dict):
                return None
            references = signal.get('reference_close')
            if not isinstance(references, dict) or any(
                type(references.get(s)) not in (int, float) or not math.isfinite(references[s])
                or references[s] <= 0 for s in signal['selected']
            ):
                return None
            return signal
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def poll(self, previous_day, old):
        cached = self.cached(previous_day)
        if cached is not None:
            if self.process is not None:
                self.close()
            return cached
        if self.process is not None and self.previous_day != previous_day:
            self.close()
        if self.process is None:
            self.directory = tempfile.TemporaryDirectory(prefix='transformer-signal-')
            output = Path(self.directory.name) / 'result.json'
            self.process = multiprocessing.get_context('spawn').Process(target=worker_entry, args=(previous_day, output, self.log_path, self.cache_path), daemon=True)
            self.process.start()
            self.previous_day = previous_day
            self.deadline = time.monotonic() + 1800
            LOG.warning('TRANSFORMER_WORKER pid=%s signal_date=%s', self.process.pid, previous_day)
            return None
        if self.process.exitcode is None:
            if time.monotonic() >= self.deadline:
                self.close()
                raise MarketNotReady('Transformer signal preparation timed out after 30 minutes')
            return None
        try:
            if self.process.exitcode != 0:
                raise MarketNotReady('Transformer worker exit code ' + str(self.process.exitcode))
            payload = json.loads((Path(self.directory.name) / 'result.json').read_text(encoding='utf-8'))
            if 'error' in payload:
                raise MarketNotReady(payload['error'])
            return payload['signal']
        finally:
            self.close()

    def close(self):
        if self.process is not None:
            if self.process.is_alive():
                self.process.kill()
            self.process.join()
            self.process.close()
            self.process = None
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None


class TransformerRotation(K9Rotation):
    def _orders(self, now, quotes):
        state = self.ledger.state
        plan = state.get('plan') or {}
        guard = state.get('transformer_reference') or {}
        references = guard.get('prices', {}) if guard.get('day') == state.get('day') else {}
        targets = plan.get('targets', {})
        filtered = {}
        for symbol, quote in quotes.items():
            held = state['positions'].get(symbol, {}).get('quantity', 0)
            if targets.get(symbol, 0) < held or buy_within_limit(quote, references.get(symbol)):
                filtered[symbol] = quote
        super()._orders(now, filtered)

    def step(self, now):
        super().step(now)
        if trading_time(now):
            try:
                quotes = self.market.quotes(['000001.SZ', '600000.SH'], self.ledger.model)
                for quote in quotes.values():
                    self.ledger.observe(quote, now)
            except MarketNotReady as exc:
                self._wait(now, 'Tick 行情暂不可用: ' + str(exc))

    def _signal_for_day(self, now, today, previous_day):
        local = datetime.fromtimestamp(now / 1000, CHINA)
        if (local.hour, local.minute) >= (9, 30):
            cutoff = int(local.replace(hour=9, minute=30, second=0, microsecond=0).timestamp() * 1000)
            result = self.signal_worker.cached(previous_day, before_ms=cutoff)
            if result is None:
                self.signal_worker.close()
                self._wait(now, '开盘前信号未准备好，今日不生成交易计划，等待盘后准备下一交易日信号')
                self.day = today
                return
        else:
            result = self.signal_worker.poll(previous_day, set(self.ledger.state['positions']))
        if result is None:
            self._wait(now, 'Transformer 正在准备历史数据和模型信号')
            return
        references = result.get('reference_close', {})
        if not isinstance(references, dict) or any(
            s not in references or not isinstance(references[s], (int, float))
            or not math.isfinite(references[s]) or references[s] <= 0
            for s in result.get('selected', [])):
            raise MarketNotReady('Signal missing valid reference closing prices')
        self.signal = dict(result, day=today, previous_day=previous_day)
        self.day = today
        with self.ledger.transaction():
            self.ledger.state['transformer_reference'] = {'day': today, 'prices': references}
            self.ledger.event(now, 'TRANSFORMER_SIGNAL', {
                'previous_day': previous_day, 'candidate_count': result['candidate_count'],
                'selected': result['selected'], 'scores': result['scores'],
                'reference_close': references, 'max_buy_premium_bps': MAX_BUY_PREMIUM_BPS,
                'input': 'QMT approximate PB and static frozen industries', 'horizon': 20,
            })


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--run', action='store_true')
    modes.add_argument('--observe-only', action='store_true')
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--capital', type=int, default=1_000_000)
    parser.add_argument('--poll-seconds', type=float, default=0.5)
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll_seconds) or not 0.5 <= args.poll_seconds <= 5:
        parser.error('poll-seconds must be between 0.5 and 5')
    configure_logging(DEFAULT_LOG)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with writer_lock(args.db):
        model = load_model(args.db) if args.db.is_file() else create_model(args.capital)
        ledger = Ledger(args.db, model, FINGERPRINT)
        market, worker = None, None
        try:
            market = GuardedMarket(ledger, partial_quotes=args.run)
            if args.observe_only:
                if ledger.open_orders():
                    raise RuntimeError('Cannot enter observation mode with open orders')
                worker = TransformerWorker(DEFAULT_LOG)
                next_check = 0.0
                prepared_day = None
                with ledger.transaction():
                    ledger.event(int(time.time() * 1000), 'WAIT_FOR_QUOTES',
                                 {'reason': '模拟交易已暂停，正在观察 Tick 行情'})
                while True:
                    now = int(time.time() * 1000)
                    ledger.heartbeat(now, date_at(now))
                    if trading_time(now):
                        try:
                            for quote in market.quotes(['000001.SZ', '600000.SH'], model).values():
                                ledger.observe(quote, now)
                        except MarketNotReady as exc:
                            LOG.warning('TRANSFORMER_OBSERVATION_WAIT %s', exc)
                    local = datetime.fromtimestamp(now / 1000, CHINA)
                    if (local.weekday() < 5 and (local.hour, local.minute) >= (15, 10)
                            and time.monotonic() >= next_check):
                        next_check = time.monotonic() + 10
                        today = local.strftime('%Y%m%d')
                        try:
                            if today in market.calendar(today):
                                signal = worker.poll(today, set())
                                if signal is not None and prepared_day != today:
                                    prepared_day = today
                                    with ledger.transaction():
                                        ledger.event(now, 'WAIT_FOR_QUOTES', {'reason': '模拟交易已暂停；下一交易日信号已准备'})
                        except MarketNotReady as exc:
                            LOG.warning('TRANSFORMER_PREPARE_NEXT_DAY %s', exc)
                            next_check = time.monotonic() + 60
                    time.sleep(args.poll_seconds)
            worker = TransformerWorker(DEFAULT_LOG)
            ledger.recover(int(time.time() * 1000))
            rotation = TransformerRotation(ledger, market, signal_worker=worker)
            LOG.warning('TRANSFORMER PAPER ONLY: approximate inputs, no broker orders')
            while True:
                now = int(time.time() * 1000)
                rotation.step(now)
                local = datetime.fromtimestamp(now / 1000, CHINA)
                if local.weekday() < 5 and (local.hour, local.minute) >= (15, 10):
                    today = local.strftime('%Y%m%d')
                    try:
                        if today in market.calendar(today):
                            worker.poll(today, set())
                    except MarketNotReady as exc:
                        LOG.warning('TRANSFORMER_PREPARE_NEXT_DAY %s', exc)
                time.sleep(args.poll_seconds)
        finally:
            if worker is not None:
                worker.close()
            if market is not None:
                market.close()
            ledger.close()


if __name__ == '__main__':
    multiprocessing.freeze_support()
    main()
