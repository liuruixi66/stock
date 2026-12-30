"""TFRegime25a forward experiment. QMT simulation ticks, local SQLite fills only."""
from __future__ import annotations

import argparse
import logging
import os
import random
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from paper_trading.internal_feed import MarketNotReady
from paper_trading.k9_factor_paper import is_candidate_symbol
from paper_trading.local_paper import (
    CHINA, LOT, Ledger, ceil_div, date_at, milli, notional, trading_time, writer_lock,
)
from paper_trading.run_k9_factor_paper import (
    PRICE_BUFFER_BPS, XtDataMarket, configure_logging, create_model, quote_from_tick,
)
from paper_trading.start_paper_at_logon import DATA, ready
from tfregime25a import strategy

DB = DATA / 'tfregime25a_paper.sqlite3'
LOG = DB.with_suffix('.log')
WORK = DATA / 'tfregime25a'
PROBE = '000001.SZ'
CAPITAL = 10_000


def clock_ms():
    return time.time_ns() // 1_000_000


def local(now):
    return datetime.fromtimestamp(now / 1000, CHINA)


def due(dates, last):
    if last is None:
        return True
    if last not in dates or len(dates) - 1 - dates.index(last) > 20:
        raise ValueError('上次调仓日不在日历内或已错过调仓，需核对')
    return len(dates) - 1 - dates.index(last) == 20


def completed(dates, today):
    if not dates or dates[-1] > today or strategy.CUTOFF not in dates:
        raise ValueError('QMT 交易日历异常')
    return [d for d in dates if strategy.CUTOFF <= d < today]


def calendar(market, today):
    dates = market.calendar(today)
    if not ready(market.xtdata.get_data_dir(), dates):
        raise RuntimeError('未连接 QMT 模拟行情端')
    return dates


def wallet(ledger, today):
    state = ledger.state
    if ledger.open_orders() or state['day'] != today:
        raise ValueError('模拟账本存在未结委托或尚未换日')
    positions = [dict(code=s, shares=p['quantity'], sellable=p['available'])
                 for s, p in sorted(state['positions'].items())]
    return dict(trade_date=today, cash=state['cash'] / 100, positions=positions,
                last_rebalance=state['last_signal_day'], reconciled=True)


def preview_today(state, day):
    obj = state.get('tf_preview')
    return obj if obj and obj['plan']['trade_date'] == day else None


def fund_weekly(ledger, dates, now):
    """Credit one simulated deposit per China calendar week, starting this week."""
    current = local(now)
    today = current.strftime('%Y%m%d')
    if not dates or dates[-1] != today:
        return
    state = ledger.state
    monday = current.date() - timedelta(days=current.weekday())
    deposits = state.get('tf_deposits')
    if deposits and deposits[-1]['week'] >= monday.strftime('%Y%m%d'):
        return
    # The opening review must see the exact wallet frozen by the preview.
    if ledger.open_orders() or (preview_today(state, today) and current.strftime('%H%M') < '0945'):
        return
    if state['day'] != today:
        ledger.heartbeat(now, today)
    week = date.fromisoformat(deposits[-1]['week']) + timedelta(weeks=1) if deposits else monday
    with ledger.transaction():
        equity = ledger.snapshot(now)['equity_cents']
        while week <= monday:
            amount = random.randint(1000, 5000) * 100
            entry = dict(week=week.strftime('%Y%m%d'), timestamp=now,
                         amount_cents=amount, equity_before_cents=equity)
            state['cash'] += amount
            state.setdefault('tf_deposits', []).append(entry)
            ledger.event(now, 'TF_WEEKLY_DEPOSIT', entry)
            equity += amount
            week += timedelta(weeks=1)


def prepare_now(ledger, dates, now):
    day = date_at(now)
    return (dates[-1] == day and '0800' <= local(now).strftime('%H%M') < '0930'
            and not preview_today(ledger.state, day) and due(dates, ledger.state['last_signal_day']))


def infer(dates, account, stamp):
    WORK.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK) as name:
        folder = Path(name)
        strategy.write(folder / 'request.json',
                       dict(completed=dates, account=account, manifest=stamp))
        env = dict(os.environ, PYTHONPATH=str(WORK / 'inference_lib'))
        command = [sys.executable, '-B', '-X', 'utf8', '-m', 'paper_trading.tfregime_inference', name]
        result = subprocess.run(command, cwd=DATA.parents[1], env=env, timeout=240,
                                capture_output=True, encoding='utf8', errors='replace',
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            logging.error('Inference failed %s', result.stderr[-1500:])
            raise RuntimeError(inference_failure(result.stderr))
        output = folder / ('plan.json' if account is not None else 'audit.json')
        obj = strategy.read(output)
        if account is None:
            output.replace(WORK / 'audit.json')
        return obj


def inference_failure(stderr):
    detail = next((line.strip() for line in reversed(stderr.splitlines()) if line.strip()), '')
    return '日线或模型核验失败：' + detail[:180] if detail else '日线或模型核验失败'


def accept_preview(ledger, obj, dates, now, stamp):
    plan = obj['plan']
    day = date_at(now)
    if (not prepare_now(ledger, dates, now) or plan['trade_date'] != day
            or plan['signal'] != dates[-2] or plan['mode'] != strategy.MODE
            or plan['manifest'] != stamp or strategy.fingerprint(plan) != obj['digest']
            or plan['account'] != wallet(ledger, day)):
        raise ValueError('预案时间、模型、数据截止日或账户不匹配')
    with ledger.transaction():
        ledger.state['tf_preview'] = obj
        ledger.event(now, 'TF_PREVIEW', obj)


def read_ticks(market, symbols, model, day):
    market.subscribe(symbols)
    details = {s: market.xtdata.get_instrument_detail(s) for s in symbols}
    ticks = market.xtdata.get_full_tick(sorted(symbols))
    if not isinstance(ticks, dict):
        raise MarketNotReady('等待 QMT Tick')
    quotes, rows = {}, []
    for s in sorted(symbols):
        detail, raw = details[s], ticks.get(s)
        if not detail or not raw or str(detail.get('TradingDay')) != day:
            continue
        name = str(detail.get('InstrumentName') or '').strip()
        if not name or detail.get('InstrumentID') != s[:6]:
            raise ValueError('证券主数据缺失或代码不符 ' + s)
        try:
            q = quote_from_tick(s, raw, detail, model)
        except MarketNotReady:
            continue
        if milli(detail['PreClose']) != milli(raw['lastClose']):
            raise ValueError('Tick 与证券前收不一致 ' + s)
        quotes[s] = q
        rows.append(dict(date=date_at(q.timestamp), time=local(q.timestamp).strftime('%H:%M:%S'),
                         code=s, open=raw['open'], price=raw['lastPrice'], prev_ref=raw['lastClose'],
                         lower=detail['DownStopPrice'], upper=detail['UpStopPrice'],
                         normal='1' if is_candidate_symbol(s, name) else '0',
                         tradable='1' if not q.halted and q.bids and q.asks else '0'))
    return quotes, rows


def submit_review(ledger, obj, rows, quotes, now, stamp):
    """Freeze one local plan. Only confirmed virtual sales can release slots."""
    state, day = ledger.state, date_at(now)
    plan = obj['plan']
    after = None
    if state['last_signal_day'] == day:
        if state.get('tf_sales') != day or ledger.open_orders():
            return
        sales = [o for o in state['orders'] if o['plan_day'] == day and o['side'] == 'SELL']
        if not sales or any(o['status'] != 'FILLED' for o in sales):
            return
        after = dict(wallet(ledger, day), last_rebalance=plan['account']['last_rebalance'])
    elif plan['account'] != wallet(ledger, day):
        raise ValueError('模拟账本自盘前已变化')
    review = strategy.review(obj, rows, after, local(now), stamp)
    targets = {s: p['quantity'] for s, p in state['positions'].items()}
    orders = []
    remaining_cash = ledger.available_cash()
    exits = review['exit_review']
    for item in exits or review['entry_review']:
        symbol = item['code']
        q = quotes[symbol]
        qty = item['shares']
        if exits:
            limit = max(q.lower, q.last * (10000 - PRICE_BUFFER_BPS)
                        // (10000 * q.tick_size) * q.tick_size)
            targets[symbol] = 0
        else:
            limit = min(q.upper, ceil_div(q.last * (10000 + PRICE_BUFFER_BPS),
                                          10000 * q.tick_size) * q.tick_size)
            budget = int(min(plan['budget']['ticket'], plan['market'][symbol]['turnover20'] * .001) * 100)
            while qty:
                amount = notional(limit, qty)
                reserved = amount + ledger.model.fee(amount)
                if reserved <= min(budget, remaining_cash):
                    remaining_cash -= reserved
                    break
                qty -= LOT
            if not qty:
                continue
            targets[symbol] = qty
        orders.append((symbol, 'SELL' if exits else 'BUY', qty, limit, q.last, q.tick_size))
    weights = {s: qty * quotes[s].last / 1000 / plan['budget']['equity'] for s, qty in targets.items()}
    # A restart must see either a complete batch or the preceding state. Already
    # filled sales are committed by observe() before the next entry review.
    with ledger.transaction():
        if after is None:
            ledger.set_plan(now, targets, weights)
        else:
            state['plan'].update(targets=targets, weights=weights)
        state['tf_sales'] = day if exits else None
        ledger.event(now, 'TF_REVIEW', dict(review=review, rows=rows, targets=targets))
        for order in orders:
            ledger.submit(now, *order)


def review_progress(ledger, day, minute):
    orders = [o for o in ledger.state['orders'] if o['plan_day'] == day]
    if ledger.open_orders():
        return '今日计划已记录，等待 Tick 撮合'
    if any(o['status'] == 'CANCELLED' for o in orders):
        return '今日未成交部分已撤单，不再补单'
    if ledger.state.get('tf_sales') == day:
        return '卖出已成交，等待买入复核' if minute < '0945' else '卖出已成交，已过买入复核窗口'
    return '今日模拟委托已全部成交' if orders else '今日复核结束，未生成模拟委托'


def observe_tick(ledger, quote, now):
    """Allow asynchronous books, but never clear a rejection by replaying a Tick."""
    mark = ledger.state['marks'].get(quote.symbol)
    if mark and quote.timestamp <= mark['timestamp']:
        return (quote.timestamp == mark['timestamp'] and quote.last == mark['price']
                and not mark.get('blocked'))
    ledger.observe(quote, now)
    return not ledger.state['marks'][quote.symbol].get('blocked')


def report(ledger, now, label, message, symbols=(), latest=None, *, live=False, outside=False,
           probe=False, stopped=False):
    status = dict(mode='tfregime25a', label=label, message=message, symbols=sorted(symbols),
                  updated_at=now, latest_tick=latest, live=live, outside=outside, probe=probe, stopped=stopped)
    old = ledger.state.get('tick_status', {})
    changed = any(status[k] != old.get(k) for k in ('label', 'message', 'symbols', 'live', 'probe'))
    if not changed and latest == old.get('latest_tick') and now - old.get('updated_at', 0) < 5000:
        return
    with ledger.transaction():
        ledger.state['tick_status'] = status
        if changed:
            ledger.event(now, 'TICK_STATUS', status)
            logging.info('%s %s %s', label, message, sorted(symbols))


def step(ledger, market, dates, stamp, clock=clock_ms, note='', *, client=None):
    now = clock()
    today = date_at(now)
    state = ledger.state
    session = dates[-1] == today
    if session and state['day'] != today:
        ledger.heartbeat(now, today)
    obj = preview_today(state, today)
    active = session and trading_time(now)
    minute = local(now).strftime('%H%M')
    review = bool(active and obj and '0935' <= minute < '0945')
    if ledger.open_orders():
        if review:
            ledger.heartbeat(now)
        else:
            ledger.stop(now, '开盘复核窗口结束')
    if not note:
        if not session:
            note = '非交易日'
        elif state['last_signal_day'] == today:
            note = review_progress(ledger, today, minute)
        elif not due(dates, state['last_signal_day']):
            note = '非调仓日 · 每 20 个交易日调仓'
        elif obj:
            note = '已生成盘前预案' if minute < '0945' else '已过开盘复核窗口，未执行调仓'
        else:
            note = '等待盘前预案' if minute < '0930' else '今日无盘前预案，等待下一交易日'
    if not active:
        last = state.get('tick_status') or {}
        report(ledger, now, '非策略行情时段', note, last.get('symbols', ()),
               last.get('latest_tick'), outside=True, probe=last.get('probe', not state['positions']))
        return
    held = set(state['positions'])
    if client is None:
        client = market.xtdata.get_client()
    symbols = held | (set(obj['plan']['market']) if review else set())
    probe = not symbols
    if probe:
        symbols = {PROBE}
    if held and state.get('actions_checked') != today:
        market.check_actions(held, state.get('actions_checked') or state['last_signal_day'], today)
        with ledger.transaction():
            state['actions_checked'] = today
    quotes, rows = read_ticks(market, symbols, ledger.model, today)
    # xtdata can reconnect transparently. Subscription IDs and the verified
    # simulation endpoint belong to the previous client, so start a new session.
    if market.xtdata.get_client() is not client:
        raise MarketNotReady('QMT 连接已切换，等待重新核验模拟端和订阅 Tick')
    now = clock()
    if date_at(now) != today or not trading_time(now) or (review and local(now).strftime('%H%M') >= '0945'):
        if ledger.open_orders():
            ledger.stop(now, '行情请求跨过撮合窗口')
        return
    latest = max((q.timestamp for q in quotes.values()), default=None)
    fresh = {s for s, q in quotes.items() if date_at(q.timestamp) == today and
             0 <= now - q.timestamp <= ledger.model.max_quote_age_ms}
    live = fresh == symbols
    if not probe:
        if review and live:
            if state.get('tf_actions') != today:
                market.check_actions(symbols, today, today)
                if market.xtdata.get_client() is not client:
                    raise MarketNotReady('QMT 连接已切换，开盘复核中止')
                with ledger.transaction():
                    state['tf_actions'] = today
                    state['actions_checked'] = today
                now = clock()
                if (date_at(now) != today or not '0935' <= local(now).strftime('%H%M') < '0945'
                        or any(not 0 <= now - q.timestamp <= ledger.model.max_quote_age_ms
                               for q in quotes.values())):
                    return
            for row in rows:
                q = quotes[row['code']]
                prev = obj['plan']['market'][row['code']]['close']
                valid = strategy.validate_quote(row, local(now), prev)
                if not valid or not q.lower < q.last < q.upper:
                    with ledger.transaction():
                        for order in ledger.open_orders():
                            if order['symbol'] == q.symbol:
                                ledger._cancel(order, now, '行情或风险状态受限')
        blocked = False
        for s in sorted(fresh):
            if not live and ledger.open_orders():
                break
            if not trading_time(quotes[s].timestamp) or not observe_tick(ledger, quotes[s], now):
                blocked = True
        if review and live and not blocked:
            submit_review(ledger, obj, rows, quotes, now, stamp)
        if state['last_signal_day'] == today:
            note = review_progress(ledger, today, local(now).strftime('%H%M'))
        if review and blocked:
            note += ' · 行情未通过风控，等待新 Tick'
        if (state['last_signal_day'] and live and not ledger.snapshot(now)['stale_marks']
                and now - state.get('tf_nav_at', 0) >= 60000):
            ledger.record_nav(now)
            with ledger.transaction():
                state['tf_nav_at'] = now
    label = ('Tick 探针已连接' if probe else 'Tick 行情已连接') if live else '等待最新 Tick'
    report(ledger, now, label, note, symbols, latest, probe=probe, live=live)


def run(ledger, market, stamp):
    client = market.xtdata.get_client()
    ledger.recover(clock_ms())
    with ledger.transaction():
        ledger.state.pop('tf_actions', None)
    day, dates, retry, check_at = None, [], 0, 0
    future = None
    error = ''
    audit = strategy.read(WORK / 'audit.json') if (WORK / 'audit.json').exists() else {}
    with ThreadPoolExecutor(max_workers=1) as worker:
        while True:
            now = clock_ms()
            today = date_at(now)
            if day != today or now >= check_at:
                dates = calendar(market, today)
                if market.xtdata.get_client() is not client:
                    raise MarketNotReady('QMT 连接已切换，等待重新核验模拟端和订阅 Tick')
                if day != today:
                    retry, error = 0, ''
                day, check_at = today, now + 30_000
            if future and future.done():
                try:
                    accept_preview(ledger, future.result(), dates, clock_ms(), stamp)
                    error = ''
                except Exception as exc:
                    logging.exception('盘前准备失败')
                    retry = now + 60_000
                    error = '盘前准备失败：' + str(exc)[:180]
                future = None
            if not future:
                fund_weekly(ledger, dates, now)
            if not future and now >= retry and prepare_now(ledger, dates, now):
                ledger.heartbeat(now, today)
                market.check_actions(list(ledger.state['positions']),
                                     ledger.state['actions_checked'] or today, today)
                future = worker.submit(infer, completed(dates, today), wallet(ledger, today), stamp)
            note = '正在核验日线和运行 8 个模型' if future else error
            if not note and dates[-1] == today and audit.get('manifest') == stamp and audit.get('through') == dates[-2] and (
                    not ledger.state['last_signal_day'] and not preview_today(ledger.state, today)
                    and local(now).hour >= 10):
                note = f"日线已验证至 {dates[-2]} · 今日无盘前预案，等待下一交易日"
            step(ledger, market, dates, stamp, clock=clock_ms, note=note, client=client)
            time.sleep(1 if trading_time(now) else 5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ('init', 'check-data', 'run'):
        mode.add_argument('--' + name, action='store_true')
    args = parser.parse_args()
    stamp = strategy.check()
    configure_logging(LOG)
    if args.check_data:
        with closing(XtDataMarket()) as market:
            market.xtdata.enable_hello = False
            market.xtdata.connect()
            today = date_at(clock_ms())
            print(infer(completed(calendar(market, today), today), None, stamp))
        return
    with writer_lock(DB):
        if not args.init and not DB.is_file():
            raise FileNotFoundError('请先初始化独立模拟账本')
        with closing(Ledger(DB, create_model(CAPITAL), strategy.MODE + '|qmt-tick-v1|' + stamp)) as ledger:
            if args.init:
                print('TFRegime25a 本地纸面模拟', DB)
                return
            try:
                with closing(XtDataMarket()) as market:
                    market.xtdata.enable_hello = False
                    market.xtdata.connect()
                    run(ledger, market, stamp)
            except (Exception, KeyboardInterrupt) as exc:
                now = clock_ms()
                ledger.stop(now, str(exc))
                report(ledger, now, '实验暂停', str(exc) or '手动停止', stopped=True)
                logging.exception('实验已暂停')
                raise


if __name__ == '__main__':
    main()
