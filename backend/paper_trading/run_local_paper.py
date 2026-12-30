"""Local ETF simulation using direct read-only xtdata market data."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from paper_trading import qmt_etf_group_paper as strategy
from paper_trading.internal_feed import LogFeed, MarketNotReady, feed_config, prepare_feed
from paper_trading.local_paper import (
    LOT, Ledger, Model, Quote, ceil_div, date_at, encode,
    import_qmt_log, milli, notional, trading_time, unit_nav, writer_lock,
)

LOG = logging.getLogger('local_paper')
DEFAULT_DB = Path(__file__).parent / 'local_paper_data' / 'etf_group_xtdata.sqlite3'
DEFAULT_FEED_LOG = Path(strategy.PAPER_CLIENT_ROOT) / 'userdata' / 'log'
DEFAULT_FEED_SCRIPT = Path(__file__).parents[2] / '.qmt_bridge' / 'internal_market_feed.py'
DIRECT_FEED_VERSION = 'xtdata_direct_v1'


def integer(value, name):
    number = float(value)
    if isinstance(value, bool) or not math.isfinite(number) or number < 0 or int(number) != number:
        raise ValueError('Invalid nonnegative integer: ' + name)
    return int(number)


def normalize_date(value):
    text = str(value)
    if len(text) >= 13 and text[:13].isdigit():
        return date_at(int(text[:13]))
    if len(text) == 8 and text.isdigit():
        datetime.strptime(text, '%Y%m%d')
        return text
    raise ValueError('Unsupported QMT date: ' + text)


def quote_from_tick(symbol, raw, detail, model):
    if not isinstance(detail, dict):
        raise ValueError('Missing instrument: ' + symbol)
    if not isinstance(raw, dict) or not raw.get('time') or not raw.get('lastPrice'):
        raise MarketNotReady('Waiting for timestamped price: ' + symbol)
    if raw.get('stockStatus') is None:
        raise ValueError('Missing QMT stockStatus: ' + symbol)
    status = integer(raw['stockStatus'], 'stockStatus')

    def levels(price_key, size_key, reverse):
        prices, sizes = raw.get(price_key), raw.get(size_key)
        if prices is None or sizes is None or len(prices) == 0:
            raise MarketNotReady('Waiting for order book: ' + symbol)
        if not isinstance(prices, (list, tuple)) or not isinstance(sizes, (list, tuple)) \
                or not prices or len(prices) != len(sizes):
            raise ValueError('Missing/mismatched order book: ' + symbol)
        result = []
        padding = False
        for price, size in zip(prices, sizes):
            quantity = integer(size, size_key) * model.depth_unit
            if price == 0 and quantity == 0:
                padding = True
                continue
            if padding:
                raise ValueError('Book contains a gap: ' + symbol)
            result.append((milli(price), quantity))
        if [p for p, _ in result] != sorted({p for p, _ in result}, reverse=reverse):
            raise ValueError('Unsorted/duplicate book: ' + symbol)
        return tuple(result)

    return Quote(
        symbol=symbol, timestamp=integer(raw['time'], 'time'), last=milli(raw['lastPrice']),
        volume=integer(raw['volume'], 'volume') * model.volume_unit,
        bids=levels('bidPrice', 'bidVol', True), asks=levels('askPrice', 'askVol', False),
        lower=milli(detail['DownStopPrice']), upper=milli(detail['UpStopPrice']),
        tick_size=milli(detail['PriceTick']),
        halted=status not in (3, 13),
    )


class QmtMarket:
    """Local log consumer. All QMT calls run in qmt_internal_feed.py."""

    def __init__(self, log_path=DEFAULT_FEED_LOG, clock=None):
        self.feed = LogFeed(log_path, feed_config(strategy), clock)
        self.details = {}

    def _metadata(self):
        data = self.feed.get('metadata', 120000)
        if data['day'] != date_at(self.feed.clock()):
            raise MarketNotReady('Waiting for current-day internal QMT metadata')
        return data

    def calendar(self, today):
        data = self._metadata()
        if data['day'] != today:
            raise RuntimeError('Internal calendar day mismatch')
        dates = [normalize_date(value) for value in data['calendar']]
        if not dates or dates != sorted(set(dates)) or dates[-1] > today:
            raise RuntimeError('Invalid/missing exchange calendar')
        return dates

    def history(self, previous_day):
        data = self._metadata()
        if data['previous_day'] != previous_day:
            raise RuntimeError('Internal history cutoff mismatch')
        raw = data['histories']
        if not isinstance(raw, dict):
            raise RuntimeError('Invalid historical market data')
        result = {}
        for symbol in strategy.ETF_UNIVERSE:
            frame = raw.get(symbol)
            if frame is None:
                raise RuntimeError('Missing internal history record: ' + symbol)
            dates = [normalize_date(value) for value in frame['dates']]
            if len(dates) != len(frame['close']):
                raise RuntimeError('History dates/prices length mismatch: ' + symbol)
            if not dates:
                result[symbol] = []
                continue
            if dates != sorted(set(dates)) or dates[-1] > previous_day:
                raise RuntimeError('Future/duplicate history: ' + symbol)
            result[symbol] = list(frame['close']) if dates[-1] == previous_day else []
        return result

    def check_actions(self, symbols, start, end):
        actions = self._metadata()['actions']
        for symbol in symbols:
            dates = actions.get(symbol)
            if not isinstance(dates, list):
                raise RuntimeError('Corporate-action query failed: ' + symbol)
            if any(start <= normalize_date(day) <= end for day in dates):
                raise RuntimeError(
                    'CORPORATE_ACTION_RECONCILIATION_REQUIRED: ' + symbol + ' ' + start + '-' + end
                    + '; no estimated dividend or split will be posted')

    def quotes(self, symbols, model):
        if not symbols:
            # Even an all-cash portfolio must not run against a stopped producer.
            self.feed.get('ticks', model.max_quote_age_ms)
            return {}
        self.details = dict(self._metadata()['details'])
        for symbol in symbols:
            if not isinstance(self.details.get(symbol), dict):
                raise RuntimeError('Missing instrument detail: ' + symbol)
        ticks = self.feed.get('ticks', model.max_quote_age_ms)
        if not isinstance(ticks, dict):
            raise MarketNotReady('Waiting for tick response')
        return {symbol: quote_from_tick(symbol, ticks.get(symbol), self.details[symbol], model)
                for symbol in sorted(symbols)}

    def close(self):
        # Stopping the consumer does not stop another process or QMT strategy.
        self.feed.files.clear()


class Rotation:
    def __init__(self, ledger, market, clock=None):
        self.ledger = ledger
        self.market = market
        self.clock = clock
        self.day = None
        self.signal = None
        self.due = False
        self.last_nav = 0
        self.quote_wait_since = None
        self.quote_wait_reason = None

    def _wait_quotes(self, now, reason):
        if self.quote_wait_since is None:
            self.quote_wait_since = now
            with self.ledger.transaction():
                self.ledger.state['previous_ticks'] = {}
        if self.quote_wait_reason != reason:
            LOG.warning('WAIT: %s', reason)
            with self.ledger.transaction():
                self.ledger.event(now, 'WAIT_FOR_QUOTES', {'reason': reason})
            self.quote_wait_reason = reason
        if now - self.quote_wait_since >= strategy.QUOTE_WAIT_TIMEOUT_SECONDS * 1000:
            raise RuntimeError('Realtime quote wait timed out: ' + reason)

    def _prepare_day(self, now):
        today = date_at(now)
        dates = self.market.calendar(today)
        if today not in dates:
            return False
        if len(dates) < 2:
            raise RuntimeError('Previous trading day unavailable')
        state = self.ledger.state
        anchor = state['anchor'] or today
        if anchor not in dates:
            raise RuntimeError('Rebalance anchor absent from exchange calendar')
        checked = state['actions_checked']
        start = checked or today
        # Include the last checked date on restart: an earlier empty query is not proof.
        self.market.check_actions(list(state['positions']), start, today)
        self.ledger.heartbeat(now, today)
        with self.ledger.transaction():
            self.ledger.state['actions_checked'] = today
        self.market.details.clear()
        self.due = (dates.index(today) - dates.index(anchor)) % strategy.REBALANCE_DAYS == 0
        self.signal = None
        if self.due and state['last_signal_day'] != today:
            histories = self.market.history(dates[-2])
            signal = strategy.calculate_targets(histories)
            unavailable = {symbol for symbol, detail in signal['details'].items()
                           if detail['reason'] in ('insufficient_history', 'invalid_price_history')}
            if len(strategy.ETF_UNIVERSE) - len(unavailable) < strategy.MIN_HISTORY_READY \
                    or unavailable.intersection(state['positions']):
                raise RuntimeError('Insufficient completed history; download/verify daily bars in QMT')
            self.signal = signal
            with self.ledger.transaction():
                self.ledger.event(now, 'SIGNAL', {
                    'previous_day': dates[-2], 'histories': histories, 'result': signal})
        self.day = today
        return True

    def step(self, now):
        ledger = self.ledger
        ledger.heartbeat(now)
        if not trading_time(now):
            self.quote_wait_since = None
            self.quote_wait_reason = None
            return
        try:
            if self.day != date_at(now) and not self._prepare_day(now):
                return
        except MarketNotReady as exc:
            self._wait_quotes(self.clock() if self.clock else now, str(exc))
            return
        state = ledger.state
        plan = state['plan']
        symbols = set(state['positions'])
        if self.signal:
            symbols.update(self.signal['selected'])
        elif plan:
            symbols.update(plan['targets'])
        cash_before = state['cash']
        try:
            quotes = self.market.quotes(sorted(symbols), ledger.model)
        except MarketNotReady as exc:
            received = self.clock() if self.clock is not None else now
            ledger.heartbeat(received)
            self._wait_quotes(received, str(exc))
            return
        now = self.clock() if self.clock is not None else now
        ledger.heartbeat(now)
        if date_at(now) != self.day or not trading_time(now):
            return
        blocked = []
        for quote in quotes.values():
            reason = ledger.observe(quote, now)
            if reason:
                blocked.append(quote.symbol + ':' + reason)
        if blocked:
            self._wait_quotes(now, 'execution guard paused: ' + ', '.join(blocked))
            return
        if any(quote.halted or not 0 <= now - quote.timestamp <= ledger.model.max_quote_age_ms
               for quote in quotes.values()):
            self._wait_quotes(now, 'halted or stale/future quote; no new local orders')
            return
        snapshot = ledger.snapshot(now)
        if snapshot['stale_marks']:
            self._wait_quotes(now, 'stale valuation marks')
            return
        self.quote_wait_since = None
        self.quote_wait_reason = None
        if self.signal is not None:
            weights = self.signal['weights']
            equity = snapshot['equity_cents']
            targets = {
                symbol: int(equity * weights[symbol] * 10 / quotes[symbol].last / LOT) * LOT
                for symbol in symbols}
            ledger.set_plan(now, targets, weights)
            self.signal = None
        if ledger.state['plan']:
            self._orders(now, quotes)
        if state['cash'] != cash_before or now - self.last_nav >= 60000:
            report = ledger.record_nav(now)
            LOG.info('LOCAL_NAV %s', encode(report))
            self.last_nav = now

    def _orders(self, now, quotes):
        ledger = self.ledger
        state = ledger.state
        plan = state['plan']
        targets = plan['targets']

        def attempted(symbol, side):
            matching = [o for o in state['orders'] if o['plan_day'] == plan['day']
                        and o['symbol'] == symbol and o['side'] == side]
            return any(o['status'] != 'FILLED' for o in matching)

        for symbol, position in list(state['positions'].items()):
            difference = position['quantity'] - targets.get(symbol, 0)
            if difference < LOT or attempted(symbol, 'SELL'):
                continue
            sellable = min(difference, ledger.available_shares(symbol)) // LOT * LOT
            if not sellable:
                continue
            quote = quotes[symbol]
            if not quote.bids:
                continue
            limit = max(quote.lower, int(quote.last * (1 - strategy.PRICE_BUFFER))
                        // quote.tick_size * quote.tick_size)
            quantity = min(sellable, ledger.model.child_order_notional_cents * 10
                           // limit // LOT * LOT)
            if not quantity:
                continue
            ledger.submit(now, symbol, 'SELL', quantity, limit, quote.last, quote.tick_size)
        if any(o['side'] == 'SELL' for o in ledger.open_orders()):
            return
        equity = ledger.snapshot(now)['equity_cents']
        for symbol, target in sorted(targets.items()):
            held = state['positions'].get(symbol, {}).get('quantity', 0)
            difference = target - held
            if difference < LOT or attempted(symbol, 'BUY'):
                continue
            quote = quotes[symbol]
            if not quote.asks:
                continue
            limit = min(quote.upper, ceil_div(
                math.ceil(quote.last * (1 + strategy.PRICE_BUFFER)), quote.tick_size) * quote.tick_size)
            group = strategy.SYMBOL_TO_GROUP[symbol]
            exposures = {key: 0 for key in strategy.GROUP_BUDGETS}
            for name, position in state['positions'].items():
                exposures[strategy.SYMBOL_TO_GROUP[name]] += notional(
                    quotes[name].last, position['quantity'])
            for order in ledger.open_orders():
                if order['side'] == 'BUY':
                    exposures[strategy.SYMBOL_TO_GROUP[order['symbol']]] += notional(
                        order['limit'], order['remaining'])
            room = max(0, min(int(equity * strategy.GROUP_BUDGETS[group]) - exposures[group],
                              int(equity * sum(strategy.GROUP_BUDGETS.values()))
                              - sum(exposures.values()), ledger.available_cash()))
            quantity = min(difference, room * 10 // limit) // LOT * LOT
            quantity = min(quantity, ledger.model.child_order_notional_cents * 10 // limit // LOT * LOT)
            while quantity and notional(limit, quantity) + ledger.model.fee(
                    notional(limit, quantity)) > ledger.available_cash():
                quantity -= LOT
            if quantity:
                ledger.submit(now, symbol, 'BUY', quantity, limit, quote.last, quote.tick_size)


def read_report(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        state = json.loads(db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
        latest = db.execute('SELECT body FROM daily_nav ORDER BY timestamp DESC LIMIT 1').fetchone()
        counts = dict(db.execute('SELECT kind,COUNT(*) FROM events GROUP BY kind'))
        unfilled = [{key: order[key] for key in (
            'id', 'symbol', 'side', 'quantity', 'remaining', 'status', 'reason')}
            for order in state['orders'] if order['remaining']]
        fills = [json.loads(row[0]) for row in db.execute(
            "SELECT body FROM events WHERE kind='FILL' ORDER BY id")]
        navs = [json.loads(row[0]) for row in db.execute(
            'SELECT body FROM daily_nav ORDER BY timestamp')]
        navs = [nav for nav in navs if not nav['stale_marks']]
        peak, drawdown = 1.0, 0.0
        for nav in navs:
            value = unit_nav(state, nav['equity_cents'], nav['timestamp'])
            peak = max(peak, value)
            drawdown = max(drawdown, 1 - value / peak)
        traded = sum(fill['quantity'] for fill in fills)
        submitted = sum(order['quantity'] for order in state['orders'])
        slippage = sum(
            (fill['price_milli'] - fill['reference_milli'])
            * (1 if fill['side'] == 'BUY' else -1) * fill['quantity'] for fill in fills)
        markouts = [json.loads(row[0]) for row in db.execute(
            "SELECT body FROM events WHERE kind='MARKOUT' ORDER BY id")]
        missed_markouts = [json.loads(row[0]) for row in db.execute(
            "SELECT body FROM events WHERE kind='MARKOUT_MISSED' ORDER BY id")]
        markout_summary = {}
        for horizon in (60000, 300000):
            values = [row['markout_bps'] for row in markouts if row['horizon_ms'] == horizon]
            missed = sum(row['horizon_ms'] == horizon for row in missed_markouts)
            markout_summary[str(horizon)] = {
                'count': len(values), 'missed': missed,
                'adverse_share': sum(value < 0 for value in values) / len(values) if values else None,
                'average_bps': sum(values) / len(values) if values else None,
                'min_bps': min(values) if values else None,
                'max_bps': max(values) if values else None,
            }
        return {
            'mode': 'LOCAL_SIMULATION_ONLY', 'settings': state['settings'],
            'cash_cents': state['cash'], 'positions': state['positions'],
            'latest_nav': json.loads(latest[0]) if latest else None, 'event_counts': counts,
            'fees_cents': sum(fill['fee_cents'] for fill in fills),
            'filled_shares': traded, 'unfilled_orders': unfilled,
            'share_fill_ratio': traded / submitted if submitted else None,
            'observed_return': value - 1 if navs else None,
            'sampled_daily_drawdown': drawdown if navs else None,
            'daily_observations': len(navs),
            'target_shortfalls': {
                symbol: target - state['positions'].get(symbol, {}).get('quantity', 0)
                for symbol, target in (state['plan'] or {}).get('targets', {}).items()
                if target != state['positions'].get(symbol, {}).get('quantity', 0)},
            'implementation_shortfall_cents': slippage / 10,
            'markout_summary': markout_summary,
            'pending_markouts': len(state.get('pending_markouts', [])),
            'execution_guard_blocks': counts.get('QUOTE_BLOCKED', 0),
            'broker_log_rows': db.execute('SELECT COUNT(*) FROM broker_logs').fetchone()[0],
            'limitations': [
                'Model fills, not exchange/broker fills; queue priority is unknown.',
                'Quote unit multipliers and T+0 rules require independent verification.',
                'Corporate actions halt for reconciliation; no automatic dividend estimates.',
                'No retrospective fills during downtime; NAV uses last observed prices.',
            ],
        }


def execution_fingerprint(poll_seconds):
    poll_seconds = float(poll_seconds)
    if poll_seconds.is_integer():
        poll_seconds = int(poll_seconds)
    return hashlib.sha256(encode({
        'strategy': strategy._strategy_fingerprint(), 'price_buffer': strategy.PRICE_BUFFER,
        'minimum_history': strategy.MIN_HISTORY_READY, 'history_count': strategy.HISTORY_COUNT,
        'quote_wait_seconds': strategy.QUOTE_WAIT_TIMEOUT_SECONDS,
        'poll_seconds': poll_seconds, 'execution_version': 3,
        'feed': DIRECT_FEED_VERSION,
    }).encode()).hexdigest()


def migrate_etf_fee(path, poll_seconds):
    # Migrate only the direct-feed strategy whose current runner can reopen this ledger.
    with writer_lock(path), closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)) as db:
        db.execute('BEGIN IMMEDIATE')
        state = json.loads(db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
        settings = state['settings']
        model = settings['model']
        if (settings['strategy'] != execution_fingerprint(poll_seconds)
                or state['fingerprint'] != hashlib.sha256(encode(settings).encode()).hexdigest()
                or model.get('sell_tax_bps', 0) != 0 or model['minimum_fee_cents'] != 500
                or model['commission_bps'] not in (3, 0.341)):
            raise ValueError('Unexpected ETF strategy or fee settings')
        if model['commission_bps'] == 0.341:
            return
        if any(o['status'] in ('OPEN', 'PARTIAL') for o in state['orders']):
            raise RuntimeError('Cannot change fees while orders are open')
        model['commission_bps'] = 0.341
        state['fingerprint'] = hashlib.sha256(encode(settings).encode()).hexdigest()
        db.execute('UPDATE state SET body=? WHERE id=1', (encode(state),))
        db.execute('INSERT INTO events(timestamp,kind,body) VALUES(?,?,?)',
                   (int(time.time() * 1000), 'COMMISSION_CHANGE', encode({'old_bps': 3, 'new_bps': 0.341})))
        db.commit()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--run', action='store_true')
    mode.add_argument('--check-data', action='store_true')
    mode.add_argument('--check-feed', action='store_true')
    mode.add_argument('--report', action='store_true')
    mode.add_argument('--init', action='store_true')
    mode.add_argument('--migrate-etf-fee', action='store_true')
    mode.add_argument('--import-qmt-log', type=Path)
    mode.add_argument('--prepare-feed', action='store_true',
                      help='Generate a standalone read-only script to import into QMT')
    parser.add_argument('--feed-script', type=Path, default=DEFAULT_FEED_SCRIPT)
    parser.add_argument('--feed-log', type=Path, default=DEFAULT_FEED_LOG)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB)
    parser.add_argument('--capital', type=int, help='Virtual CNY only; required on initialization')
    parser.add_argument('--depth-unit', type=int, choices=(1, 100))
    parser.add_argument('--volume-unit', type=int, choices=(1, 100))
    parser.add_argument('--t0-symbol', action='append', default=[])
    parser.add_argument('--commission-bps', type=float, default=0.341)
    parser.add_argument('--minimum-fee-cents', type=int, default=500)
    parser.add_argument('--slippage-bps', type=int, default=5)
    parser.add_argument('--participation-bps', type=int, default=100)
    parser.add_argument('--depth-bps', type=int, default=1000)
    parser.add_argument('--child-order-notional-cny', type=int, default=50000)
    parser.add_argument('--max-spread-bps', type=int, default=50)
    parser.add_argument('--max-tick-jump-bps', type=int, default=100)
    parser.add_argument('--max-depth-drop-bps', type=int, default=7000)
    parser.add_argument('--poll-seconds', type=float, default=2)
    parser.add_argument('--log-encoding', default='utf-8')
    args = parser.parse_args(argv)
    if args.migrate_etf_fee:
        migrate_etf_fee(args.db, args.poll_seconds)
        return
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.prepare_feed:
        print('QMT internal read-only script (not started):',
              prepare_feed(args.feed_script, feed_config(strategy)))
        return
    if args.report:
        print(json.dumps(read_report(args.db), ensure_ascii=True, indent=2))
        return
    if args.check_feed:
        market = QmtMarket(args.feed_log)
        try:
            today = date_at(int(time.time() * 1000))
            dates = market.calendar(today)
            ticks = market.feed.get('ticks', 10000)
            tick = ticks.get('510300.SH', {})
            if not tick or not tick.get('time'):
                raise RuntimeError('No timestamped ETF quote returned by QMT')
            age = int(time.time() * 1000) - integer(tick['time'], 'time')
            if not 0 <= age <= 10000:
                raise MarketNotReady('Internal quote is stale/future; no live feed success')
            if not all(tick.get(key) for key in ('askPrice', 'bidPrice', 'askVol', 'bidVol')):
                raise MarketNotReady('Internal quote has no complete order book')
            print(encode({'mode': 'READ_ONLY_INTERNAL_QMT_CHECK', 'last_calendar_day': dates[-1],
                          'quote_timestamp': tick.get('time'), 'fields': sorted(tick),
                          'book_present': bool(tick.get('askPrice')),
                          'not_a_market_hours_execution_test': True}))
        except MarketNotReady as exc:
            parser.exit(1, 'FEED_NOT_READY: ' + str(exc)
                        + '\nQMT import file: ' + str(DEFAULT_FEED_SCRIPT) + '\n')
        finally:
            market.close()
        return
    if args.check_data:
        from paper_trading.xtdata_etf_market import XtDataETFMarket

        market = XtDataETFMarket()
        try:
            today = date_at(int(time.time() * 1000))
            dates = market.calendar(today)
            model = Model(100_000, depth_unit=100, volume_unit=100)
            sample = '510300.SH'
            quote = market.quotes([sample], model)[sample]
            now = int(time.time() * 1000)
            age = now - quote.timestamp
            if not 0 <= age <= model.max_quote_age_ms:
                raise MarketNotReady('xtdata tick is stale/future; no live-data check passed')
            print(encode({
                'mode': 'READ_ONLY_XTDATA_CHECK', 'last_calendar_day': dates[-1],
                'symbol': sample, 'quote_timestamp': quote.timestamp, 'quote_age_ms': age,
                'book_levels': {'bids': len(quote.bids), 'asks': len(quote.asks)},
                'volume_unit': model.volume_unit, 'depth_unit': model.depth_unit,
                'not_a_market_hours_execution_test': True,
                'not_a_broker_or_order_test': True,
            }))
        except MarketNotReady as exc:
            parser.exit(1, 'XTDATA_NOT_READY: ' + str(exc) + '\n')
        finally:
            market.close()
        return
    if not math.isfinite(args.poll_seconds) or not 0.1 <= args.poll_seconds <= 5:
        parser.error('--poll-seconds must be between 0.1 and 5')
    if args.import_qmt_log:
        report = read_report(args.db)
        settings = report['settings']
        stored = dict(settings['model'])
        stored['t0_symbols'] = tuple(stored['t0_symbols'])
        model = Model(**stored)
    else:
        if args.capital is None or args.depth_unit is None or args.volume_unit is None:
            parser.error('--capital, --depth-unit and --volume-unit must be explicitly specified')
        if set(args.t0_symbol) - set(strategy.ETF_UNIVERSE):
            parser.error('--t0-symbol must be in this strategy universe')
        model = Model(
            initial_cash_cents=args.capital * 100, depth_unit=args.depth_unit,
            volume_unit=args.volume_unit, t0_symbols=tuple(sorted(args.t0_symbol)),
            commission_bps=(int(args.commission_bps) if args.commission_bps.is_integer() else args.commission_bps),
            minimum_fee_cents=args.minimum_fee_cents,
            slippage_bps=args.slippage_bps, participation_bps=args.participation_bps,
            depth_bps=args.depth_bps,
            child_order_notional_cents=args.child_order_notional_cny * 100,
            max_spread_bps=args.max_spread_bps,
            max_tick_jump_bps=args.max_tick_jump_bps,
            max_depth_drop_bps=args.max_depth_drop_bps)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with writer_lock(args.db):
        fingerprint = (settings['strategy'] if args.import_qmt_log
                       else execution_fingerprint(args.poll_seconds))
        ledger = Ledger(args.db, model, fingerprint)
        market = None
        try:
            if args.import_qmt_log:
                print('Imported diagnostic rows:', import_qmt_log(
                    ledger, args.import_qmt_log, args.log_encoding))
                return
            if args.init:
                print('Initialized LOCAL SIMULATION ledger:', args.db)
                return
            from paper_trading.xtdata_etf_market import XtDataETFMarket

            market = XtDataETFMarket()
            ledger.recover(int(time.time() * 1000))
            rotation = Rotation(ledger, market, clock=lambda: int(time.time() * 1000))
            LOG.warning('LOCAL SIMULATION ONLY; no broker account or order API is used')
            while True:
                rotation.step(int(time.time() * 1000))
                time.sleep(args.poll_seconds)
        except KeyboardInterrupt:
            ledger.stop(int(time.time() * 1000), 'operator stopped')
        except Exception as exc:
            ledger.stop(int(time.time() * 1000), str(exc))
            raise
        finally:
            ledger.close()
            if market is not None:
                market.close()


if __name__ == '__main__':
    main()
