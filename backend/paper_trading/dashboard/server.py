"""Serve a local, read-only dashboard for paper-trading ledgers."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from ..local_paper import CHINA, OPEN, Model, date_at, notional, position_value, unit_nav
from .benchmarks import BenchmarkFeed
from .symbol_info import SymbolDirectory
from .universe import describe

ROOT = Path(__file__).resolve().parent
SCALE_STATUS = (ROOT.parents[2] / '实验数据' / '研究项目' /
                'full_a_seed_search_20261230' / 'status.json')
ASSETS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/compare': ('compare.html', 'text/html; charset=utf-8'),
    '/shared.js': ('shared.js', 'text/javascript; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/compare.js': ('compare.js', 'text/javascript; charset=utf-8'),
    '/styles.css': ('styles.css', 'text/css; charset=utf-8'),
}


@dataclass(frozen=True)
class Experiment:
    id: str
    name: str
    ledger: Path


def load_experiments(config_path: Path) -> dict[str, Experiment]:
    with config_path.open('rb') as source:
        entries = tomllib.load(source).get('experiments')
    if not isinstance(entries, list) or not entries:
        raise ValueError('Expected at least one [[experiments]] entry')

    experiments = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Each experiment must be a table')
        key, name, ledger = (entry.get(field) for field in ('id', 'name', 'ledger'))
        if not isinstance(key, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,47}', key):
            raise ValueError(f'Invalid experiment id: {key!r}')
        if key in experiments:
            raise ValueError(f'Duplicate experiment id: {key}')
        if any(not isinstance(value, str) or not value.strip() for value in (name, ledger)):
            raise ValueError(f'Experiment {key} needs a name and a ledger path')
        experiments[key] = Experiment(key, name.strip(), (config_path.parent / ledger).resolve())
    return experiments


def writer_running(ledger: Path) -> bool | None:
    """Inspect the existing lock without creating a marker or blocking a Windows writer."""
    try:
        with Path(str(ledger) + '.writer.lock').open('rb', buffering=0) as stream:
            if os.name == 'nt':
                # Windows rejects even a read of the byte locked by msvcrt.locking.
                import _winapi
                import msvcrt
                _winapi.ReadFile(msvcrt.get_osfhandle(stream.fileno()), 1)
            else:
                import fcntl
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
            return False
    except FileNotFoundError:
        return False
    except OSError as exc:
        return True if getattr(exc, 'winerror', None) == 33 else None


def wait_note(row, day):
    if not row or date_at(row[0]) != day:
        return None
    reason = json.loads(row[1]).get('reason', '')
    candidates = re.match(r'waiting for fresh quotes for (\d+/\d+) K9 candidates:', reason)
    if candidates:
        reason = f'候选报价符合交易条件 {candidates[1]}，等待其余报价'
    elif reason == 'halted, stale, wide-spread, or otherwise blocked ETF quote':
        reason = 'ETF 报价未通过交易检查，可能停牌、报价过期或价差过大'
    elif reason == 'stale ETF valuation marks':
        reason = 'ETF 持仓估值报价已过期'
    return {'updated_at': row[0], 'message': reason} if reason else None


def read_ledger(ledger: Path, *, summary_only: bool = False) -> dict:
    # Keep state and NAV on the same read transaction, including while a writer is active in WAL mode.
    with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('BEGIN')
        saved = db.execute('SELECT body FROM state WHERE id = 1').fetchone()
        if saved is None:
            raise ValueError('Ledger has not been initialized')
        state = json.loads(saved[0])
        nav_rows = db.execute(
            'SELECT day, timestamp, body FROM daily_nav ORDER BY day DESC LIMIT 60'
        ).fetchall()
        strategy = state['settings']['strategy']
        transformer = strategy.startswith('transformer_step2000_qmt_approx')
        combo = strategy.startswith('factor_combo_20261209_')
        # Avoid a full scan of tick history on each refresh. The large Transformer
        # can record its only decision at the open and keep observing all day.
        if transformer:
            wait_row = db.execute("SELECT timestamp, body FROM events WHERE kind='WAIT_FOR_QUOTES' ORDER BY id DESC LIMIT 1").fetchone()
        else:
            wait_row = db.execute(
                "SELECT timestamp, body FROM events WHERE kind='WAIT_FOR_QUOTES' "
                "AND id > (SELECT MAX(id) FROM events) - 4096 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        pool, signal_row = describe(db, ledger, state)

    history = [
        {'day': day, 'timestamp': stamp, 'equity': json.loads(body)['equity_cents']}
        for day, stamp, body in reversed(nav_rows)
    ]
    positions = {s: p for s, p in state['positions'].items() if p['quantity'] > 0}
    marks = state['marks']
    if positions.keys() - marks.keys():
        raise ValueError('Missing valuation for a held symbol')
    values = {s: position_value(marks[s], p) for s, p in positions.items()}
    market_value = sum(values.values())
    cash = state['cash']
    equity = cash + market_value
    nav_at = history[-1]['timestamp'] if history else None
    # Opening-review candidates can have quotes before a plan or a first NAV.
    # The TF runner reports those timestamps separately in tick_status.
    valuation_marks = (marks[s] for s in positions) if strategy.startswith('tfregime25a/') else marks.values()
    quote_at = max((m['timestamp'] for m in valuation_marks if m.get('timestamp')), default=None)
    day = state['day']
    if day and (not history or history[-1]['day'] < day):
        # A new day's heartbeat alone is not a valuation.
        if quote_at and date_at(quote_at) == day:
            history.append({'day': day, 'timestamp': quote_at, 'equity': equity})
            history = history[-60:]
    elif history and history[-1]['day'] == day and not strategy.startswith('tfregime25a/full_a_daily_v2|'):
        history[-1] = {'day': day, 'timestamp': max(nav_at, quote_at or 0), 'equity': equity}

    model_age = state.get('settings', {}).get('model', {}).get('max_quote_age_ms', 10_000)
    now_ms = int(datetime.now(CHINA).timestamp() * 1000)
    held_quotes = [marks[s].get('timestamp') for s in positions]
    runtime = {
        'pool': pool,
        'writer_running': writer_running(ledger), 'quote_at': quote_at,
        'tick_status': state.get('tick_status'), 'held_quotes': held_quotes,
        'last_wait': wait_note(wait_row, date_at(now_ms)),
        'last_signal_day': state.get('last_signal_day'),
        'plan_day': (state.get('plan') or {}).get('day'),
        'position_quote_count': len(held_quotes),
        'stale_position_quotes': sum(not stamp or not 0 <= now_ms - stamp <= model_age for stamp in held_quotes),
        'quote_age_ms': now_ms - quote_at if quote_at else None,
        'max_quote_age_ms': model_age,
    }
    deposits = state.get('tf_deposits')
    if deposits:
        principal = state['settings']['model']['initial_cash_cents'] + sum(d['amount_cents'] for d in deposits)
        runtime['funding'] = {
            'principal_cents': principal, 'last': deposits[-1], 'count': len(deposits),
            'unit_nav': unit_nav(state, equity),
        }
        for point in history:
            # Today's point uses current cash even if the last tick predates the deposit.
            daily = strategy.startswith('tfregime25a/full_a_daily_v2|')
            at = None if point['day'] == day and not daily else point['timestamp']
            point['unit_nav'] = unit_nav(state, point['equity'], at)
    if summary_only:
        initial_cash = state['settings']['model']['initial_cash_cents']
        if type(initial_cash) is not int or initial_cash <= 0:
            raise ValueError('Invalid initial capital')
        return {
            'initial_cash': initial_cash, 'equity': equity, 'market_value': market_value,
            'position_count': len(positions), 'history': history, **runtime,
        }

    plan = state.get('plan') or {}
    targets = plan.get('targets', {})
    all_orders = state['orders']
    orders = [o for o in all_orders if o['plan_day'] == state['day']]
    pending_buys = [o for o in all_orders if o['side'] == 'BUY' and o['status'] in OPEN]
    reserved = 0
    if pending_buys:
        model_settings = state['settings']['model'].copy()
        if 't0_symbols' in model_settings:
            model_settings['t0_symbols'] = tuple(model_settings['t0_symbols'])
        model = Model(**model_settings)
        for order in pending_buys:
            value = notional(order['limit'], order['remaining'])
            reserved += value + model.fee(order['turnover'] + value) - order['fee']

    rows = []
    for symbol in sorted(positions.keys() | targets.keys()):
        position = positions.get(symbol)
        quantity = position['quantity'] if position else 0
        mark = marks.get(symbol)
        value = values.get(symbol)
        cost = position['cost'] if position else None
        rows.append({
            'symbol': symbol,
            'quantity': quantity,
            'target': targets.get(symbol, 0) if plan else None,
            'price': mark['price'] if mark else None,
            'quote_at': mark.get('timestamp') if mark else None,
            'cost_price': cost / quantity / 100 if cost is not None and quantity else None,
            'value': value,
            'pnl': value - cost if value is not None and cost is not None else None,
            'pnl_pct': (value - cost) / cost if value is not None and cost else None,
        })
    held = [row for row in rows if row['quantity'] > 0]
    target_rows = [row for row in rows if row['symbol'] in targets]
    positive = [row for row in target_rows if row['target'] > 0]

    result = {
        'day': day, 'signal_day': plan.get('day'), 'nav_at': nav_at, **runtime,
        'account': {'equity': equity, 'market_value': market_value,
                    'initial_cash': state['settings']['model']['initial_cash_cents'],
                    'available_cash': cash - reserved, 'quantity': sum(r['quantity'] for r in held)},
        'progress': {
            'covered': sum(row['quantity'] > 0 for row in positive),
            'positive': len(positive),
            'exact': sum(row['quantity'] == row['target'] for row in positive),
            'to_exit': sum(row['target'] == 0 for row in held),
            'filled_quantity': sum(o['quantity'] - o['remaining'] for o in orders),
        },
        'positions': held, 'targets': target_rows, 'orders': list(reversed(orders)),
        'history': history,
    }
    if strategy.startswith('transformer_small_tick_'):
        rules = re.fullmatch(
            r'transformer_small_tick_v1\|step(\d+)\|qmt-top\d+\|\d+\|(\d+)slots\|(\d+)sessions\|(\d+)pct\|\d+bps',
            strategy)
        if rules:
            result['rotation'] = {
                'model': f'Step{rules[1]}', 'max_positions': int(rules[2]),
                'sessions': int(rules[3]), 'exposure': int(rules[4]) / 100,
            }
    elif transformer:
        prep = transformer_preparation(ledger.parent / 'transformer_paper.log', bool(plan))
        signal_ready = bool(signal_row and state.get('day') and
                            datetime.fromtimestamp(signal_row[0] / 1000, CHINA).strftime('%Y%m%d') == state['day'] and
                            (not wait_row or signal_row[0] >= wait_row[0]) and
                            (not prep or signal_row[0] >= prep['updated_at']))
        if signal_ready:
            prep = None
        if not plan and wait_row and (prep is None or wait_row[0] > prep['updated_at']):
            reason = json.loads(wait_row[1]).get('reason', '')
            if reason and not signal_ready:
                prep = {'message': reason, 'updated_at': wait_row[0]}
        result['preparation'] = prep
        result['signal_ready'] = signal_ready
    elif combo:
        prep = factor_combo_preparation(
            ledger.parent / 'factor_combo_20261209.log', bool(plan), signal_row)
        result['preparation'] = prep
        result['signal_ready'] = bool(signal_row and state.get('day') and
                                      datetime.fromtimestamp(signal_row[0] / 1000, CHINA).strftime('%Y%m%d') == state['day'])
    return result


def transformer_preparation(path: Path, has_plan: bool) -> dict | None:
    if has_plan or not path.is_file():
        return None
    try:
        with path.open('rb') as stream:
            stream.seek(max(0, path.stat().st_size - 65536))
            lines = stream.read().decode('utf-8', errors='replace').splitlines()
        for line in reversed(lines):
            if not any(k in line for k in ('TRANSFORMER_PREPARE', 'TRANSFORMER_DATA ',
                                           'TRANSFORMER_FACTORS', 'TRANSFORMER_INFERENCE',
                                           'TRANSFORMER_SIGNAL_FAILED', 'TRANSFORMER_WORKER')):
                continue
            stamp = int(datetime.strptime(line[:23], '%Y-%m-%d %H:%M:%S,%f').replace(tzinfo=CHINA).timestamp() * 1000)
            progress = re.search(r'TRANSFORMER_DATA (\d+)/(\d+) loaded=(\d+)', line)
            if progress:
                label = f'正在准备历史数据：{progress[1]}/{progress[2]} 只'
            elif 'TRANSFORMER_SIGNAL_FAILED' in line:
                label = '数据准备失败，请查看运行日志'
            elif 'TRANSFORMER_INFERENCE' in line:
                label = '正在进行模型推理'
            elif 'TRANSFORMER_FACTORS' in line:
                label = '正在计算因子'
            else:
                label = '正在准备数据'
            return {'message': label, 'updated_at': stamp}
    except (OSError, ValueError):
        return None
    return None


def factor_combo_preparation(path: Path, has_plan: bool, signal_row) -> dict | None:
    if has_plan or not path.is_file():
        return None
    try:
        with path.open('rb') as stream:
            stream.seek(max(0, path.stat().st_size - 65536))
            lines = stream.read().decode('utf-8', errors='replace').splitlines()
        for line in reversed(lines):
            if 'K9_HISTORY_BATCH ' in line:
                progress = re.search(r'K9_HISTORY_BATCH (\d+)/(\d+) symbols=(\d+) loaded=(\d+)', line)
                if not progress:
                    continue
                stamp = int(datetime.strptime(line[:23], '%Y-%m-%d %H:%M:%S,%f').replace(tzinfo=CHINA).timestamp() * 1000)
                if signal_row and signal_row[0] >= stamp:
                    return None
                return {'message': f'正在准备历史数据：{progress[1]}/{progress[2]} 只', 'updated_at': stamp}
            if 'K9_WAIT preparing K9 daily signal' in line:
                stamp = int(datetime.strptime(line[:23], '%Y-%m-%d %H:%M:%S,%f').replace(tzinfo=CHINA).timestamp() * 1000)
                if signal_row and signal_row[0] >= stamp:
                    return None
                return {'message': '等待首轮信号生成', 'updated_at': stamp}
    except (OSError, ValueError):
        return None
    return None

def handler_for(experiments: dict[str, Experiment], directory: SymbolDirectory | None = None):
    benchmarks = BenchmarkFeed()
    symbols = directory if directory is not None else SymbolDirectory()

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_request(self, code='-', size='-'):
            if str(code).startswith('5'):
                super().log_request(code, size)

        def send_bytes(self, status, data, content_type):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def send_json(self, status, payload):
            self.send_bytes(status, json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8'),
                            'application/json; charset=utf-8')

        def snapshot(self, experiment, *, summary_only=False):
            try:
                data = read_ledger(experiment.ledger, summary_only=summary_only)
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
                self.log_error('Ledger %s: %s', experiment.id, error)
                return {'error': '暂时无法读取账本，请检查实验配置和运行状态。'}
            if not summary_only:
                # Fetch after closing the ledger transaction. The stock feed is display-only.
                rows = data['positions'] + data['targets']
                orders = data['orders']
                daily = (data.get('tick_status') or {}).get('mode') == 'daily_bar'
                quotes = {} if daily else benchmarks.snapshot_quotes({row['symbol'] for row in rows})
                for row in rows:
                    quote = quotes.get(row['symbol'], {})
                    row['live_price'] = quote.get('price')
                    row['live_quote_at'] = quote.get('timestamp')
                labels = symbols.labels(row['symbol'] for row in rows + orders)
                for row in rows + orders:
                    label = labels.get(row['symbol'], {})
                    row['name'] = label.get('name')
                    row['industry'] = label.get('industry')
            return data

        def do_GET(self):
            host = self.headers.get('Host')
            port = self.server.server_port
            if host not in {f'127.0.0.1:{port}', f'localhost:{port}'}:
                self.send_json(403, {'error': '请通过本机地址访问看板。'})
                return
            route = urlsplit(self.path).path
            if route in ASSETS:
                filename, content_type = ASSETS[route]
                self.send_bytes(200, (ROOT / filename).read_bytes(), content_type)
            elif route == '/api/experiments':
                self.send_json(200, [{'id': item.id, 'name': item.name} for item in experiments.values()])
            elif route == '/api/compare':
                self.send_json(200, [
                    {'id': item.id, 'name': item.name, **self.snapshot(item, summary_only=True)}
                    for item in experiments.values()
                ])
            elif route == '/api/benchmarks':
                try:
                    indices = benchmarks.snapshot()
                except (RuntimeError, TimeoutError) as error:
                    self.log_error('Benchmarks: %s', error)
                    self.send_json(503, {'error': '指数行情暂不可用，请检查 QMT 模拟行情连接。'})
                    return
                self.send_json(200, indices)
            elif route.startswith('/api/experiments/') and route.endswith('/snapshot'):
                key = route.removeprefix('/api/experiments/').removesuffix('/snapshot')
                experiment = experiments.get(key)
                if experiment is None:
                    self.send_json(404, {'error': '未找到该实验。'})
                    return
                snapshot = self.snapshot(experiment)
                if key == 'tfregime25a-full-a-100k':
                    try:
                        study = json.loads(SCALE_STATUS.read_text(encoding='utf-8'))
                        if isinstance(study, dict) and isinstance(study.get('rows'), list):
                            snapshot = {**snapshot, 'scale_study': study}
                    except (OSError, ValueError):
                        pass  # The independent training job never blocks the control account.
                self.send_json(503 if 'error' in snapshot else 200, snapshot)
            else:
                self.send_json(404, {'error': '未找到该页面。'})

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'experiments.toml')
    parser.add_argument('--port', type=int, default=8767)
    args = parser.parse_args()
    try:
        experiments = load_experiments(args.config.resolve())
        server = ThreadingHTTPServer(('127.0.0.1', args.port), handler_for(experiments))
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')
    with server:
        print(f'Paper trading dashboard: http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
