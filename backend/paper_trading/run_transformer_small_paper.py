"""One independent 10,000 CNY Transformer account; QMT quotes, local fills only."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime
import logging
import time

from paper_trading.internal_feed import MarketNotReady
from paper_trading.local_paper import CHINA, LOT, Ledger, ceil_div, date_at, notional, trading_time, writer_lock
from paper_trading.run_k9_factor_paper import (
    K9Rotation, PRICE_BUFFER_BPS, configure_logging, create_model, quote_is_actionable,
)
from paper_trading.run_transformer_paper import (
    DATA, GuardedMarket, TransformerRotation, TransformerWorker,
)
from paper_trading.start_paper_at_logon import ready
from paper_trading.transformer_small_account import (
    CAPITAL_BANDS, Config, affordable_shares, ordinary_symbol, price_cents,
)

CONFIG = Config(*CAPITAL_BANDS[0])
FINGERPRINT = 'transformer_small_tick_v1|step2000|qmt-top100|10000|2slots|20sessions|50pct|3bps'
DB = DATA / 'transformer_small_paper.sqlite3'
LOG = DB.with_suffix('.log')


def small_model():
    return replace(create_model(CONFIG.capital_cny), slippage_bps=CONFIG.slippage_bps)


def select_candidates(ledger, signal, now):
    equity = ledger.snapshot(now)['equity_cents']
    budget = equity * CONFIG.exposure_bps // 10000 // CONFIG.max_positions
    selected = []
    for symbol in signal['selected']:
        if not ordinary_symbol(symbol) or symbol in selected:
            continue
        close = price_cents(signal['reference_close'][symbol])
        if symbol in ledger.state['positions'] or affordable_shares(
                budget, close, date_at(now), CONFIG.slippage_bps):
            selected.append(symbol)
        if len(selected) == CONFIG.max_positions:
            break
    return selected, budget


class SmallRotation(TransformerRotation):
    def _signal_for_day(self, now, today, previous_day):
        state = self.ledger.state
        anchor = state['anchor']
        if anchor:
            dates = self.market.calendar(today)
            if anchor not in dates or dates[-1] != today:
                raise MarketNotReady('交易日历缺少调仓锚点或当日日期')
            elapsed = len(dates) - 1 - dates.index(anchor)
            if elapsed % CONFIG.interval:
                self.day = today
                old_targets = state['plan']['targets']
                positions = state['positions']
                # Carry only unfinished exits. Yesterday's buys must not be resubmitted.
                targets = {s: p['quantity'] if old_targets.get(s, 0) else 0
                           for s, p in positions.items()}
                if 0 in targets.values():
                    self.ledger.set_plan(now, targets, {s: 0.0 for s in targets})
                self.last_wait = None
                return

        local = datetime.fromtimestamp(now / 1000, CHINA)
        cutoff = int(local.replace(hour=9, minute=30, second=0, microsecond=0).timestamp() * 1000)
        signal = self.signal_worker.cached(previous_day, before_ms=cutoff)
        if signal is None:
            if now >= cutoff:
                self.day = today
                self._wait(now, '缺少开盘前完成的上一交易日信号，今日不建仓')
            else:
                self.next_signal_retry = now + 5_000
                self._wait(now, '等待原 Transformer 模拟盘的盘后信号')
            return
        selected, budget = select_candidates(self.ledger, signal, now)
        prices = {s: signal['reference_close'][s] for s in selected}
        self.signal = {'day': today, 'previous_day': previous_day,
                       'selected': selected, 'slot_budget': budget}
        self.day = today
        self.last_wait = None
        with self.ledger.transaction():
            state['transformer_reference'] = {'day': today, 'prices': prices, 'slot_budget': budget}
            self.ledger.event(now, 'TRANSFORMER_SIGNAL', {
                **self.signal, 'reference_close': prices, 'candidate_count': signal['candidate_count'],
                'horizon': 20, 'source': 'read-only shared pre-open cache',
            })

    def _prepare_plan(self, now, quotes):
        state = self.ledger.state
        signal = self.signal
        selected = signal['selected']
        excluded = self._record_limit_up_exclusions(now, quotes, selected)
        positions = state['positions']
        targets = {s: p['quantity'] if s in selected else 0 for s, p in positions.items()}
        for symbol in selected:
            if symbol in positions or symbol in excluded:
                continue
            quote = quotes.get(symbol)
            if quote is None or not quote_is_actionable(quote, now, self.ledger.model):
                self._wait(now, '等待可交易的最新 Tick：' + symbol)
                return
            limit = buy_limit(quote)
            qty = signal['slot_budget'] * 10 // limit // LOT * LOT
            while qty:
                value = notional(limit, qty)
                if value + self.ledger.model.fee(value) <= signal['slot_budget']:
                    break
                qty -= LOT
            targets[symbol] = qty
        weights = {s: CONFIG.exposure_bps / 10000 / CONFIG.max_positions if q else 0.0
                   for s, q in targets.items()}
        self.ledger.set_plan(now, targets, weights)
        self.signal = None
        self.last_wait = None
        logging.info('Small paper plan %s targets=%s', signal['day'], targets)

    def _orders(self, now, quotes):
        state = self.ledger.state
        targets = state['plan']['targets']
        allowed = {}
        for symbol, quote in quotes.items():
            held = state['positions'].get(symbol, {}).get('quantity', 0)
            if targets.get(symbol, 0) < held:
                if quote.last > quote.lower:
                    allowed[symbol] = quote
                continue
            if not targets.get(symbol) or held or not quote_is_actionable(quote, now, self.ledger.model):
                continue
            # A delayed sale can move the buy limit above the original all-in slot budget.
            value = notional(buy_limit(quote), targets[symbol])
            if value + self.ledger.model.fee(value) <= state['transformer_reference']['slot_budget']:
                allowed[symbol] = quote
        super()._orders(now, allowed)

    def step(self, now):
        # Only watch this account's positions and candidates, not the large account's probes.
        K9Rotation.step(self, now)

    def report(self, now, label, message, symbols=(), *, live=False, stopped=False, latest=None):
        status = {'label': label, 'message': message, 'updated_at': now,
                  'symbols': sorted(symbols), 'live': live, 'stopped': stopped, 'latest_tick': latest}
        old = self.ledger.state.get('tick_status', {})
        with self.ledger.transaction():
            self.ledger.state['tick_status'] = status
            if old.get('label') != label or old.get('symbols') != status['symbols']:
                self.ledger.event(now, 'TICK_STATUS', status)
                logging.info('%s %s symbols=%s', label, message, status['symbols'])


def buy_limit(quote):
    return min(quote.upper, ceil_div(quote.last * (10000 + PRICE_BUFFER_BPS),
                                     10000 * quote.tick_size) * quote.tick_size)


def subscribe_preview(rotation, now):
    """Subscribe while closed; never pass snapshots to the matching engine."""
    day = date_at(now)
    dates = rotation.market.calendar(day)
    local = datetime.fromtimestamp(now / 1000, CHINA)
    if not dates or (len(dates) == 1 and dates[-1] == day and local.hour < 15):
        raise MarketNotReady('QMT 交易日历为空')
    completed = dates[-2] if dates[-1] == day and local.hour < 15 else dates[-1]
    signal = rotation.signal_worker.cached(completed)
    state = rotation.ledger.state
    symbols = set(state['positions'])
    if rotation.signal:
        symbols.update(rotation.signal['selected'])
    elif state['plan'] and state['plan']['day'] == day and local.hour < 15:
        symbols.update(s for s, q in state['plan']['targets'].items() if q)
    elif signal and not symbols:
        symbols.update(select_candidates(rotation.ledger, signal, now)[0])
    quotes = rotation.market.quotes(symbols, rotation.ledger.model)
    latest = max((q.timestamp for q in quotes.values()), default=None)
    message = f'{completed} 信号已缓存' if signal else f'等待 {completed} 盘后信号'
    message += f' · Tick 快照 {len(quotes)}/{len(symbols)}'
    if latest:
        message += ' · 最近快照 ' + datetime.fromtimestamp(latest / 1000, CHINA).strftime('%m-%d %H:%M:%S')
    rotation.report(now, '等待交易时段', message, symbols, latest=latest)


def run(ledger, market):
    worker = TransformerWorker(LOG)
    rotation = SmallRotation(ledger, market, signal_worker=worker)
    ledger.recover(int(time.time() * 1000))
    next_status = 0
    previous_session = None
    dates = []
    try:
        while True:
            now = int(time.time() * 1000)
            today = date_at(now)
            session = trading_time(now)
            local = datetime.fromtimestamp(now / 1000, CHINA)
            if session != previous_session:
                next_status = 0
                previous_session = session
            try:
                if now >= next_status:
                    dates = market.calendar(today)
                    if not ready(market.xtdata.get_data_dir(), dates):
                        raise RuntimeError('QMT 模拟行情源校验失败，停止本地模拟')
                if dates[-1] == today and (session or (local.hour == 9 and local.minute < 35)):
                    rotation.step(now)
                elif ledger.open_orders():
                    ledger.heartbeat(now)
                if now >= next_status:
                    if session and dates[-1] == today:
                        marks = ledger.state['marks']
                        fresh = [s for s, mark in marks.items()
                                 if 0 <= now - mark['timestamp'] <= ledger.model.max_quote_age_ms]
                        message = rotation.last_wait or '20交易日调仓 · 最多2只 · 目标仓位50%'
                        rotation.report(now, 'Tick 行情已连接' if fresh else '等待最新 Tick',
                                        message, fresh, live=bool(fresh))
                    else:
                        subscribe_preview(rotation, now)
                    next_status = now + (5000 if session else 30000)
            except MarketNotReady as exc:
                rotation.report(now, '等待 QMT 行情', str(exc))
                logging.warning('QMT market not ready: %s', exc)
                next_status = 0
                time.sleep(5)
                continue
            time.sleep(.5 if session else 2)
    except (KeyboardInterrupt, RuntimeError, ValueError, OSError) as exc:
        now = int(time.time() * 1000)
        ledger.stop(now, str(exc) or 'operator stopped')
        rotation.report(now, '模拟盘已停止', str(exc) or '手动停止', stopped=True)
        raise
    finally:
        worker.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', required=True)
    parser.parse_args()
    configure_logging(LOG)
    with writer_lock(DB):
        ledger = Ledger(DB, small_model(), FINGERPRINT)
        try:
            market = GuardedMarket(ledger)
            try:
                market.xtdata.enable_hello = False
                market.xtdata.connect()
                run(ledger, market)
            finally:
                market.close()
        finally:
            ledger.close()


if __name__ == '__main__':
    main()
