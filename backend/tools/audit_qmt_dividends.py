"""Reconcile QMT pre-order cash logs with trades; never modify broker equity.

Usage: python -m tools.audit_qmt_dividends --log LOG --operations EXPORT --output JSON
Only the last run in a concatenated log is inspected. Dividend amounts are
indicative, using ex-date pre-order shares, not verified record-date entitlement.
Residuals are unexplained available-fund changes, not necessarily dividends.
This tool does not calculate corrected returns or simulate reinvestment.
"""

import argparse
import ast
import csv
import io
import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path


def finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('Non-finite audit amount')
    return number


def load_cash_flows(path, slippage):
    raw = Path(path).read_bytes()
    for encoding in ('utf-8-sig', 'gb18030', 'utf-16'):
        try:
            text = raw.decode(encoding)
        except UnicodeError:
            continue
        if '\t' in text and '\u64cd\u4f5c\u65f6\u95f4' in text:
            break
    else:
        raise ValueError('Unsupported operations encoding/header')
    reader = csv.DictReader(io.StringIO(text), delimiter='\t')
    required = {'\u64cd\u4f5c\u65f6\u95f4', '\u64cd\u4f5c\u7c7b\u578b',
                '\u64cd\u4f5c\u4ef7\u683c', '\u6570\u91cf', '\u4ea4\u6613\u8d39\u7528'}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError('Detailed operations with price and quantity are required')
    flows = defaultdict(float)
    count = 0
    for row in reader:
        if None in row:
            raise ValueError('Malformed operations row')
        side = row['\u64cd\u4f5c\u7c7b\u578b']
        if side not in ('\u4e70\u5165', '\u5356\u51fa'):
            raise ValueError('Unsupported trade side: ' + side)
        date = datetime.strptime(row['\u64cd\u4f5c\u65f6\u95f4'],
                                 '%Y-%m-%d %H:%M:%S').strftime('%Y%m%d')
        price = finite_number(row['\u64cd\u4f5c\u4ef7\u683c'])
        shares = finite_number(row['\u6570\u91cf'])
        fee = finite_number(row['\u4ea4\u6613\u8d39\u7528'])
        if price <= 0 or shares <= 0 or shares != int(shares) or fee < 0:
            raise ValueError('Invalid trade price, quantity or fee')
        value = price * shares
        flows[date] += value * (1 if side == '\u5356\u51fa' else -1) - fee - value * slippage
        count += 1
    if not count:
        raise ValueError('Empty operations export')
    return flows, count


def audit(log_path, operations_path, slippage=0.0005, tolerance=0.01):
    if not 0 <= finite_number(slippage) < 1 or finite_number(tolerance) <= 0:
        raise ValueError('Invalid slippage or tolerance')
    text = Path(log_path).read_text(encoding='utf-8-sig')
    runs = text.count('start back test mode')
    text = text.rsplit('start back test mode', 1)[-1]
    accounts = []
    events = []
    for line in text.splitlines():
        if 'ACCOUNT_AUDIT_V1: {' in line:
            accounts.append(json.loads(line.split('ACCOUNT_AUDIT_V1: ', 1)[1]))
        if 'BROKER_DATA_AUDIT_V1: {' in line:
            event = json.loads(line.split('BROKER_DATA_AUDIT_V1: ', 1)[1])
            if event['query'].startswith('dividend_factors:') and event.get('status') == 'returned':
                response = ast.literal_eval(event['raw_response'])
                if not isinstance(response, dict):
                    raise ValueError('Unexpected dividend schema')
                if response:
                    events.append((event, response))
    if len(accounts) < 2:
        raise ValueError('At least two daily account records are required')
    dates = [a['date'] for a in accounts]
    if dates != sorted(set(dates)):
        raise ValueError('Account dates must be unique and increasing')
    flows, count = load_cash_flows(operations_path, slippage)
    if set(flows) - set(dates):
        raise ValueError('Trades outside logged account dates; check run/export pairing')
    if dates[-1] in flows:
        raise ValueError('Final-day trades lack a next-day cash snapshot')
    residuals = []
    for previous, current in zip(accounts, accounts[1:]):
        observed = (finite_number(current['available_funds'])
                    - finite_number(previous['available_funds']))
        expected = flows.get(previous['date'], 0.0)
        residuals.append({'date': current['date'], 'trade_date': previous['date'],
                          'observed_cash_change': observed, 'trade_cash_flow': expected,
                          'unexplained_cash_change': observed - expected})
    by_date = {a['date']: a for a in accounts}
    dividends = []
    for event, response in events:
        symbol = event['query'].split(':', 1)[1]
        if event['date'] not in by_date:
            raise ValueError('Dividend event lacks account snapshot')
        for timestamp, values in response.items():
            if not isinstance(values, (list, tuple)) or len(values) != 7:
                raise ValueError('Unexpected dividend factor fields')
            shares = by_date[event['date']]['held_shares'].get(symbol, 0)
            per_share = finite_number(values[0])
            dividends.append({'date': event['date'], 'symbol': symbol,
                              'source_timestamp': timestamp, 'raw_factors': values,
                              'ex_date_pre_order_shares': shares,
                              'cash_dividend_per_share': per_share,
                              'indicative_gross_cash': shares * per_share,
                              'entitlement_verified': False})
    return {
        'log_run_count': runs, 'selected_run': 'last',
        'account_days': len(accounts), 'trade_count': count,
        'slippage_assumption': slippage, 'cash_tolerance': tolerance,
        'max_abs_cash_residual': max(abs(r['unexplained_cash_change']) for r in residuals),
        'all_cash_changes_explained_by_trades': all(
            abs(r['unexplained_cash_change']) <= tolerance for r in residuals),
        'indicative_dividend_total': sum(d['indicative_gross_cash'] for d in dividends),
        'limitations': [
            'Available funds are not total cash; frozen/settlement changes can affect residuals.',
            'Ex-date shares do not establish record-date entitlement or payment date.',
            'Only queried events are covered; missing events are not zero dividends.',
            'No corrected NAV, reinvestment, tax or counterfactual strategy return is calculated.',
        ],
        'dividend_events': dividends, 'daily_cash_reconciliation': residuals,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', required=True)
    parser.add_argument('--operations', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--slippage', type=float, default=0.0005)
    args = parser.parse_args()
    report = audit(args.log, args.operations, args.slippage)
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                           allow_nan=False), encoding='utf-8')
    print('Cash reconciliation report:', args.output)


if __name__ == '__main__':
    main()
