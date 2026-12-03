"""Serve a local, read-only dashboard for paper-trading ledgers."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from ..local_paper import OPEN, Model, notional

ROOT = Path(__file__).resolve().parent
ASSETS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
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


def read_ledger(ledger: Path) -> dict:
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

    history = [
        {'day': day, 'timestamp': stamp, 'equity': json.loads(body)['equity_cents']}
        for day, stamp, body in reversed(nav_rows)
    ]
    plan = state.get('plan') or {}
    targets = plan.get('targets', {})
    positions = {s: p for s, p in state['positions'].items() if p['quantity'] > 0}
    marks = state['marks']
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
        value = notional(mark['price'], quantity) if mark else None
        cost = position['cost'] if position else None
        rows.append({
            'symbol': symbol,
            'quantity': quantity,
            'target': targets.get(symbol, 0) if plan else None,
            'price': mark['price'] if mark else None,
            'quote_at': mark['timestamp'] if mark else None,
            'value': value if position else None,
            'pnl': value - cost if value is not None and cost is not None else None,
            'pnl_pct': (value - cost) / cost if value is not None and cost else None,
        })
    held = [row for row in rows if row['quantity'] > 0]
    if any(row['value'] is None for row in held):
        raise ValueError('Missing valuation for a held symbol')
    market_value = sum(row['value'] for row in held)
    cash = state['cash']
    target_rows = [row for row in rows if row['symbol'] in targets]
    positive = [row for row in target_rows if row['target'] > 0]
    nav_at = history[-1]['timestamp'] if history else None
    quote_at = max((mark['timestamp'] for mark in marks.values()), default=None)
    if state['day'] and (not history or history[-1]['day'] < state['day']):
        history.append({'day': state['day'], 'timestamp': quote_at, 'equity': cash + market_value})
        history = history[-60:]
    elif history and history[-1]['day'] == state['day']:
        history[-1] = {'day': state['day'], 'timestamp': max(nav_at, quote_at or 0),
                       'equity': cash + market_value}

    return {
        'day': state['day'], 'signal_day': plan.get('day'), 'nav_at': nav_at, 'quote_at': quote_at,
        'account': {'equity': cash + market_value, 'market_value': market_value,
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


def handler_for(experiments: dict[str, Experiment]):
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
            except (BrokenPipeError, ConnectionResetError):
                pass

        def send_json(self, status, payload):
            self.send_bytes(status, json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8'),
                            'application/json; charset=utf-8')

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
            elif route.startswith('/api/experiments/') and route.endswith('/snapshot'):
                key = route.removeprefix('/api/experiments/').removesuffix('/snapshot')
                experiment = experiments.get(key)
                if experiment is None:
                    self.send_json(404, {'error': '未找到该实验。'})
                    return
                try:
                    snapshot = read_ledger(experiment.ledger)
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
                    self.log_error('Ledger %s: %s', key, error)
                    self.send_json(503, {'error': '暂时无法读取账本，请检查实验配置和运行状态。'})
                    return
                self.send_json(200, snapshot)
            else:
                self.send_json(404, {'error': '未找到该页面。'})

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'experiments.toml')
    parser.add_argument('--port', type=int, default=8766)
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
