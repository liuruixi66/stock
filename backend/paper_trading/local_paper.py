"""Persistent, quote-driven ETF simulator. No broker or account APIs."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

CHINA = timezone(timedelta(hours=8))
OPEN = ('OPEN', 'PARTIAL')
LOT = 100


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def date_at(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, CHINA).strftime('%Y%m%d')


def unit_nav(state, equity_cents, timestamp=None):
    """Undo units issued at each pre-deposit valuation. No timestamp means current cash."""
    value = equity_cents
    for entry in reversed(state.get('tf_deposits', ())):
        if timestamp is None or entry['timestamp'] <= timestamp:
            before = entry['equity_before_cents']
            value = value / (before + entry['amount_cents']) * before
    return value / state['settings']['model']['initial_cash_cents']


def trading_time(milliseconds):
    now = datetime.fromtimestamp(milliseconds / 1000, CHINA)
    clock = now.strftime('%H%M%S')
    return now.weekday() < 5 and (
        '093500' <= clock < '112500' or '130000' <= clock < '145000')


def milli(value):
    number = Decimal(str(value))
    scaled = number * 1000
    if not number.is_finite() or number <= 0 \
            or abs(scaled - scaled.to_integral_value()) > Decimal('0.000001'):
        raise ValueError('Expected positive price on a 0.001 CNY grid')
    return int(scaled.to_integral_value())


def notional(price, quantity):
    if quantity % LOT:
        raise ValueError('Only whole 100-share ETF lots are supported')
    return price * quantity // 10


def position_value(mark, position):
    """Only daily total-return simulation may carry adjusted fractional shares."""
    if 'factor' in position and 'raw' in mark:
        return round(mark['raw'] * position['quantity'] * 100)
    return notional(mark['price'], position['quantity'])


def ceil_div(value, divisor):
    return (value + divisor - 1) // divisor


@dataclass(frozen=True)
class Model:
    initial_cash_cents: int
    depth_unit: int
    volume_unit: int
    commission_bps: int | float = 3
    minimum_fee_cents: int = 500
    sell_tax_bps: int = 0
    slippage_bps: int = 5
    participation_bps: int = 100
    depth_bps: int = 1000
    latency_ms: int = 1000
    max_quote_age_ms: int = 10000
    max_gap_ms: int = 10000
    order_timeout_ms: int = 300000
    child_order_notional_cents: int = 5000000
    max_spread_bps: int = 50
    max_tick_jump_bps: int = 100
    max_depth_drop_bps: int = 7000
    t0_symbols: tuple[str, ...] = ()

    def __post_init__(self):
        for key, value in asdict(self).items():
            if key not in ('t0_symbols', 'commission_bps') and (type(value) is not int or value < 0):
                raise ValueError('Model parameters must be nonnegative integers: ' + key)
        if type(self.commission_bps) not in (int, float):
            raise ValueError('Commission must be a nonnegative thousandth-basis-point increment')
        rate = Decimal(str(self.commission_bps))
        if (not rate.is_finite() or not 0 <= rate <= 1000
                or rate * 1000 != (rate * 1000).to_integral_value()):
            raise ValueError('Commission must be a nonnegative thousandth-basis-point increment')
        if self.initial_cash_cents <= 0 or self.depth_unit not in (1, 100) \
                or self.volume_unit not in (1, 100):
            raise ValueError('Positive capital and explicit 1/100 quote units are required')
        if not 0 < self.participation_bps <= 10000 or not 0 < self.depth_bps <= 10000:
            raise ValueError('Participation/depth fractions must be in (0, 10000] bps')
        if min(self.latency_ms, self.max_quote_age_ms, self.max_gap_ms,
               self.order_timeout_ms) <= 0:
            raise ValueError('Timing limits must be positive')
        if self.slippage_bps > 1000 or self.commission_bps > 1000:
            raise ValueError('Fee/slippage exceeds supported range')
        if self.sell_tax_bps > 1000:
            raise ValueError('Sell tax exceeds supported range')
        if self.child_order_notional_cents <= 0 or self.max_spread_bps <= 0 \
                or self.max_tick_jump_bps <= 0 or not 0 <= self.max_depth_drop_bps < 10000:
            raise ValueError('Execution guard limits are invalid')
        if not isinstance(self.t0_symbols, tuple) or any(
                not isinstance(symbol, str) or not symbol for symbol in self.t0_symbols):
            raise ValueError('T+0 symbols must be a tuple of instrument codes')
        if len(set(self.t0_symbols)) != len(self.t0_symbols):
            raise ValueError('Duplicate T+0 symbols')

    def fee(self, turnover):
        rate_millibps = int(Decimal(str(self.commission_bps)) * 1000)
        return max(self.minimum_fee_cents,
                   ceil_div(turnover * rate_millibps, 10_000_000)) if turnover else 0

    def sell_tax(self, turnover):
        return ceil_div(turnover * self.sell_tax_bps, 10000) if turnover else 0


@dataclass(frozen=True)
class Quote:
    symbol: str
    timestamp: int
    last: int
    volume: int
    bids: tuple[tuple[int, int], ...]
    asks: tuple[tuple[int, int], ...]
    lower: int
    upper: int
    tick_size: int
    halted: bool = False

    def __post_init__(self):
        if any(type(value) is not int for value in (
                self.timestamp, self.last, self.volume, self.lower, self.upper, self.tick_size)):
            raise ValueError('Quote integer fields are required')
        if self.timestamp <= 0 or self.volume < 0 or not 0 < self.lower <= self.last <= self.upper \
                or self.tick_size <= 0:
            raise ValueError('Invalid quote price, timestamp, volume or daily limits')
        for side, reverse in ((self.bids, True), (self.asks, False)):
            prices = [level[0] for level in side]
            if prices != sorted(set(prices), reverse=reverse):
                raise ValueError('Book levels must be unique and sorted')
            for price, quantity in side:
                if type(price) is not int or type(quantity) is not int \
                        or quantity <= 0 or not self.lower <= price <= self.upper \
                        or price % self.tick_size:
                    raise ValueError('Invalid book price or size')
        if self.bids and self.asks and self.bids[0][0] >= self.asks[0][0]:
            raise ValueError('Crossed/locked book cannot be simulated')


@contextmanager
def writer_lock(path):
    """OS-owned lock is released on process death; the marker file is retained."""
    lock_path = Path(str(path) + '.writer.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('Another local-paper writer owns this database') from exc
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class Ledger:
    def __init__(self, path, model, strategy_fingerprint):
        self.model = model
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL,
                kind TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS daily_nav (
                day TEXT PRIMARY KEY, timestamp INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS broker_logs (
                digest TEXT PRIMARY KEY, source TEXT NOT NULL, line_number INTEGER NOT NULL,
                text TEXT NOT NULL);
        ''')
        model_settings = asdict(model)
        if model_settings.get('sell_tax_bps') == 0:
            model_settings.pop('sell_tax_bps')
        settings = json.loads(encode(
            {'version': 1, 'model': model_settings, 'strategy': strategy_fingerprint}))
        fingerprint = hashlib.sha256(encode(settings).encode()).hexdigest()
        row = self.db.execute('SELECT body FROM state WHERE id=1').fetchone()
        if row:
            self.state = json.loads(row[0])
            self.state.setdefault('pending_markouts', [])
            if self.state['fingerprint'] != fingerprint:
                self.db.close()
                raise ValueError('Model/strategy changed: use a new database, never reset this ledger')
        else:
            self.state = {
                'fingerprint': fingerprint, 'settings': settings,
                'cash': model.initial_cash_cents, 'positions': {}, 'orders': [],
                'marks': {}, 'previous_ticks': {}, 'day': None, 'anchor': None,
                'plan': None, 'last_signal_day': None, 'actions_checked': None,
                'realized_pnl': 0, 'next_order': 1, 'pending_markouts': [],
            }
            with self.db:
                self.db.execute('INSERT INTO state VALUES (1, ?)', (encode(self.state),))

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        before = copy.deepcopy(self.state)
        try:
            self.db.execute('BEGIN IMMEDIATE')
            yield
            self._assert_balances()
            self.db.execute('UPDATE state SET body=? WHERE id=1', (encode(self.state),))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            self.state = before
            raise

    def event(self, now, kind, body):
        self.db.execute('INSERT INTO events(timestamp,kind,body) VALUES (?,?,?)',
                        (now, kind, encode(body)))

    def open_orders(self):
        return [order for order in self.state['orders'] if order['status'] in OPEN]

    def reserve(self, order):
        if order['side'] != 'BUY' or order['status'] not in OPEN:
            return 0
        remaining_value = notional(order['limit'], order['remaining'])
        return remaining_value + self.model.fee(order['turnover'] + remaining_value) - order['fee']

    def available_cash(self):
        return self.state['cash'] - sum(self.reserve(order) for order in self.open_orders())

    def available_shares(self, symbol):
        position = self.state['positions'].get(symbol, {})
        return position.get('available', 0) - sum(
            order['remaining'] for order in self.open_orders()
            if order['symbol'] == symbol and order['side'] == 'SELL')

    def _assert_balances(self):
        if self.available_cash() < 0:
            raise RuntimeError('Ledger invariant: negative available cash')
        for symbol, position in self.state['positions'].items():
            if not 0 <= position['available'] <= position['quantity'] \
                    or position['cost'] < 0 or self.available_shares(symbol) < 0:
                raise RuntimeError('Ledger invariant: invalid position ' + symbol)

    def _cancel(self, order, now, reason):
        order.update(status='CANCELLED', reason=reason)
        self.event(now, 'CANCEL', order)

    def recover(self, now):
        with self.transaction():
            for order in self.open_orders():
                self._cancel(order, now, 'restart: no retrospective fills')
            self.state['previous_ticks'] = {}
            self.event(now, 'SESSION_START', {'mode': 'LOCAL_SIMULATION_ONLY',
                                             'settings': self.state['settings']})

    def heartbeat(self, now, trading_day=None):
        with self.transaction():
            if trading_day and self.state['day'] != trading_day:
                if self.state['day'] and trading_day < self.state['day']:
                    raise RuntimeError('Clock moved before ledger trading day')
                for order in self.open_orders():
                    self._cancel(order, now, 'trading day changed')
                for position in self.state['positions'].values():
                    position['available'] = position['quantity']
                self.state['previous_ticks'] = {}
                self.state['day'] = trading_day
                self.event(now, 'TRADING_DAY', {'day': trading_day})
            for order in self.open_orders():
                if now - order['created'] >= self.model.order_timeout_ms or not trading_time(now):
                    self._cancel(order, now, 'timeout or execution window closed')

    def stop(self, now, reason):
        with self.transaction():
            for order in self.open_orders():
                self._cancel(order, now, reason)
            self.event(now, 'STOP', {'reason': reason})

    def snapshot(self, now):
        market_value = 0
        stale = []
        for symbol, position in self.state['positions'].items():
            mark = self.state['marks'].get(symbol)
            if mark is None:
                raise RuntimeError('No valuation price for held symbol: ' + symbol)
            market_value += position_value(mark, position)
            if not 0 <= now - mark['timestamp'] <= self.model.max_quote_age_ms:
                stale.append(symbol)
        return {
            'mode': 'LOCAL_SIMULATION_ONLY', 'timestamp': now, 'cash_cents': self.state['cash'],
            'available_cash_cents': self.available_cash(), 'market_value_cents': market_value,
            'equity_cents': self.state['cash'] + market_value, 'stale_marks': stale,
            'realized_pnl_cents': self.state['realized_pnl'],
            'positions': copy.deepcopy(self.state['positions']),
            'marks': copy.deepcopy(self.state['marks']),
            'open_orders': copy.deepcopy(self.open_orders()),
            'last_signal_day': self.state['last_signal_day'],
            'valuation': 'last_observed_prices_not_official_close',
        }

    def record_nav(self, now):
        snapshot = self.snapshot(now)
        with self.transaction():
            self.db.execute('INSERT OR REPLACE INTO daily_nav VALUES (?,?,?)',
                            (date_at(now), now, encode(snapshot)))
            self.event(now, 'NAV', snapshot)
        return snapshot

    def _plan_write(self):
        """Join a caller's atomic plan-and-orders transaction, if present."""
        return nullcontext() if self.db.in_transaction else self.transaction()

    def set_plan(self, now, targets, weights):
        day = date_at(now)
        with self._plan_write():
            if self.state['last_signal_day'] == day:
                raise RuntimeError('A plan already exists for this signal day')
            if any(type(q) is not int or q < 0 or q % LOT for q in targets.values()):
                raise ValueError('Invalid target quantities')
            for order in self.open_orders():
                self._cancel(order, now, 'new rebalance plan')
            self.state['plan'] = {'day': day, 'targets': targets, 'weights': weights}
            self.state['last_signal_day'] = day
            self.state['anchor'] = self.state['anchor'] or day
            self.event(now, 'PLAN', self.state['plan'])

    def submit(self, now, symbol, side, quantity, limit, reference, tick_size=1,
               *, retry_cancelled=False):
        if not trading_time(now) or self.state['day'] != date_at(now):
            raise ValueError('Order outside initialized trading day/window')
        if side not in ('BUY', 'SELL') or type(quantity) is not int or quantity <= 0 \
                or quantity % LOT or type(limit) is not int or limit <= 0 \
                or type(reference) is not int or reference <= 0 or tick_size <= 0 or limit % tick_size:
            raise ValueError('Invalid local order')
        if notional(limit, quantity) > self.model.child_order_notional_cents:
            raise ValueError('Order exceeds child order notional limit')
        plan = self.state['plan']
        if plan is None:
            raise ValueError('No frozen plan')
        if any(order['plan_day'] == plan['day'] and order['symbol'] == symbol
               and order['side'] == side and order['status'] != 'FILLED'
               and not (retry_cancelled and order['status'] == 'CANCELLED')
               for order in self.state['orders']):
            raise ValueError('No automatic retries within the same plan')
        order = {
            'id': self.state['next_order'], 'symbol': symbol, 'side': side, 'quantity': quantity,
            'remaining': quantity, 'limit': limit, 'reference': reference, 'created': now,
            'tax': 0,
            'plan_day': plan['day'], 'status': 'OPEN', 'turnover': 0, 'fee': 0, 'reason': None,
        }
        with self._plan_write():
            if side == 'BUY' and self.reserve(order) > self.available_cash():
                raise ValueError('Insufficient unreserved virtual cash')
            if side == 'SELL' and quantity > self.available_shares(symbol):
                raise ValueError('Insufficient settled, unreserved virtual shares')
            self.state['next_order'] += 1
            self.state['orders'].append(order)
            self.event(now, 'ORDER', order)
        return order['id']

    def _fill(self, order, quantity, price, now, quote):
        value = notional(price, quantity)
        fee_total = self.model.fee(order['turnover'] + value)
        fee = fee_total - order['fee']
        tax_total = self.model.sell_tax(order['turnover'] + value) \
            if order['side'] == 'SELL' else 0
        tax = tax_total - order.get('tax', 0)
        symbol = order['symbol']
        positions = self.state['positions']
        if order['side'] == 'BUY':
            self.state['cash'] -= value + fee
            position = positions.setdefault(symbol, {'quantity': 0, 'available': 0, 'cost': 0})
            position['quantity'] += quantity
            position['cost'] += value + fee
            if symbol in self.model.t0_symbols:
                position['available'] += quantity
        else:
            position = positions[symbol]
            cost = position['cost'] * quantity // position['quantity']
            position['quantity'] -= quantity
            position['available'] -= quantity
            position['cost'] -= cost
            self.state['cash'] += value - fee - tax
            self.state['realized_pnl'] += value - fee - tax - cost
            if not position['quantity']:
                del positions[symbol]
        order['remaining'] -= quantity
        order.update(turnover=order['turnover'] + value, fee=fee_total, tax=tax_total,
                     status='PARTIAL' if order['remaining'] else 'FILLED')
        self.event(now, 'FILL', {
            'order_id': order['id'], 'symbol': symbol, 'side': order['side'],
            'quantity': quantity, 'price_milli': price, 'fee_cents': fee,
            'sell_tax_cents': tax,
            'reference_milli': order['reference'], 'quote_timestamp': quote.timestamp,
            'remaining': order['remaining'], 'source': 'MODEL_NOT_BROKER',
        })
        self.state['pending_markouts'].append({
            'symbol': symbol, 'side': order['side'], 'fill_price': price,
            'quantity': quantity, 'fill_timestamp': quote.timestamp, 'recorded': [],
        })

    def _execution_price(self, order, raw, quote):
        if order['side'] == 'BUY':
            price = ceil_div(raw * (10000 + self.model.slippage_bps),
                             10000 * quote.tick_size) * quote.tick_size
            executable = price <= order['limit']
        else:
            price = raw * (10000 - self.model.slippage_bps) \
                // (10000 * quote.tick_size) * quote.tick_size
            executable = price >= order['limit']
        return price, executable and quote.lower <= price <= quote.upper

    def observe(self, quote, now):
        symbol = quote.symbol
        with self.transaction():
            previous = self.state['previous_ticks'].get(symbol)
            if previous and quote.timestamp <= previous['timestamp']:
                return
            self.event(now, 'QUOTE', asdict(quote))
            fresh = 0 <= now - quote.timestamp <= self.model.max_quote_age_ms
            if not fresh or date_at(quote.timestamp) != self.state['day']:
                self.state['previous_ticks'].pop(symbol, None)
                self.event(now, 'QUOTE_BLOCKED', {'symbol': symbol, 'reason': 'stale/future/wrong day'})
                return 'stale_or_wrong_day'
            mark = {'price': quote.last, 'timestamp': quote.timestamp}
            self.state['marks'][symbol] = mark

            def reject(reason, **details):
                # Keep the decision with the mark, including across recover(), which
                # clears the previous ticks used to calculate matching liquidity.
                mark['blocked'] = reason
                self.event(now, 'QUOTE_BLOCKED', dict(symbol=symbol, reason=reason, **details))
                return reason

            current = {
                'timestamp': quote.timestamp, 'volume': quote.volume, 'credit': 0,
                'last': quote.last,
                'bid_depth': quote.bids[0][1] if quote.bids else 0,
                'ask_depth': quote.asks[0][1] if quote.asks else 0,
            }
            self.state['previous_ticks'][symbol] = current
            if quote.bids and quote.asks:
                midpoint = (quote.bids[0][0] + quote.asks[0][0]) // 2
                spread_bps = (quote.asks[0][0] - quote.bids[0][0]) * 10000 // midpoint
                if spread_bps > self.model.max_spread_bps:
                    return reject('spread_limit', spread_bps=spread_bps)
            if previous is None or quote.halted or not trading_time(quote.timestamp) \
                    or not trading_time(now):
                if previous is None and not quote.halted and trading_time(quote.timestamp) \
                        and trading_time(now):
                    self._record_markouts(quote, now)
                return
            previous_last = previous.get('last', quote.last)
            jump_bps = abs(quote.last - previous_last) * 10000 // previous_last
            if jump_bps > self.model.max_tick_jump_bps:
                return reject('price_jump', jump_bps=jump_bps)
            for side, depth in (('bid', current['bid_depth']), ('ask', current['ask_depth'])):
                old_depth = previous.get(side + '_depth', depth)
                if old_depth and depth * 10000 < old_depth * (10000 - self.model.max_depth_drop_bps):
                    return reject('depth_collapse', side=side, previous_depth=old_depth, depth=depth)
            self._record_markouts(quote, now)
            gap = quote.timestamp - previous['timestamp']
            delta = quote.volume - previous['volume']
            if gap > self.model.max_gap_ms or delta < 0:
                reject('gap/volume reset')
                return
            # A resting order must obey the same book requirement as a new order.
            if (self.state['plan'] or {}).get('require_two_sided') and not (quote.bids and quote.asks):
                return
            books = {
                'BUY': [[p, q * self.model.depth_bps // 10000 // LOT * LOT] for p, q in quote.asks],
                'SELL': [[p, q * self.model.depth_bps // 10000 // LOT * LOT] for p, q in quote.bids],
            }
            eligible = [
                order for order in self.open_orders()
                if order['symbol'] == symbol
                and previous['timestamp'] >= order['created'] + self.model.latency_ms
                and now - order['created'] < self.model.order_timeout_ms
                and books[order['side']]
                and self._execution_price(order, books[order['side']][0][0], quote)[1]]
            if not eligible:
                return
            budget = delta * self.model.participation_bps + previous.get('credit', 0)
            capacity = budget // (10000 * LOT) * LOT
            # Retain only fractional lots, never bank unused historical liquidity.
            self.state['previous_ticks'][symbol]['credit'] = budget % (10000 * LOT)
            for order in eligible:
                for level in books[order['side']]:
                    price, executable = self._execution_price(order, level[0], quote)
                    if not executable:
                        break
                    quantity = min(order['remaining'], level[1], capacity)
                    if quantity:
                        self._fill(order, quantity, price, now, quote)
                        level[1] -= quantity
                        capacity -= quantity
                    if not order['remaining'] or not capacity:
                        break

    def _record_markouts(self, quote, now):
        pending = self.state['pending_markouts']
        if not pending:
            return
        horizons = (60000, 300000)
        for item in pending:
            if item['symbol'] != quote.symbol:
                continue
            for horizon in horizons:
                if horizon in item['recorded'] or quote.timestamp < item['fill_timestamp'] + horizon:
                    continue
                due = item['fill_timestamp'] + horizon
                if quote.timestamp > due + self.model.max_quote_age_ms:
                    self.event(now, 'MARKOUT_MISSED', {
                        'symbol': quote.symbol, 'side': item['side'],
                        'horizon_ms': horizon, 'reason': 'no quote near horizon'})
                    item['recorded'].append(horizon)
                    continue
                direction = 1 if item['side'] == 'BUY' else -1
                mark_price = (quote.bids[0][0] + quote.asks[0][0]) // 2 \
                    if quote.bids and quote.asks else quote.last
                markout_bps = direction * (mark_price - item['fill_price']) * 10000 // item['fill_price']
                self.event(now, 'MARKOUT', {
                    'symbol': quote.symbol, 'side': item['side'], 'quantity': item['quantity'],
                    'fill_price': item['fill_price'], 'mark_price': mark_price,
                    'fill_timestamp': item['fill_timestamp'], 'quote_timestamp': quote.timestamp,
                    'horizon_ms': horizon, 'markout_bps': markout_bps,
                })
                item['recorded'].append(horizon)
        self.state['pending_markouts'] = [
            item for item in pending if len(item['recorded']) < len(horizons)]


def import_qmt_log(ledger, path, encoding='utf-8'):
    """Import diagnostic evidence only. Never infer virtual trades from text."""
    prefixes = ('ETF100_PAPER_ORDER_CALLBACK:', 'ETF100_PAPER_DEAL_CALLBACK:',
                'ETF100_PAPER_SUBMITTED_NOT_FILLED:', 'ETF100_PAPER_FILL_CONFIRMED:',
                'ETF100_PAPER_ORDER_ERROR:', 'ETF100_PAPER_STOPPED:')
    imported = 0
    with Path(path).open(encoding=encoding, errors='strict') as stream, ledger.db:
        for number, line in enumerate(stream, 1):
            if not any(prefix in line for prefix in prefixes):
                continue
            digest = hashlib.sha256(line.encode('utf-8')).hexdigest()
            cursor = ledger.db.execute(
                'INSERT OR IGNORE INTO broker_logs VALUES (?,?,?,?)',
                (digest, str(Path(path).resolve()), number, line.rstrip('\r\n')))
            imported += cursor.rowcount
    return imported
