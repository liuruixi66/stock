"""Offline joint-block scenarios for experiment 17; never connects to QMT."""

import argparse
import json
import re
from pathlib import Path

import numpy as np


SYMBOLS = ('510300.SH', '511010.SH', '518880.SH')


def load_prices(log):
    text = Path(log).read_text(encoding='utf-8-sig')
    text = text.rsplit('start back test mode', 1)[-1]
    text = re.sub(r'【[^】]*】[ \t]*', '', text)
    rows = []
    account_dates = []
    for match in re.finditer(r'ACCOUNT_AUDIT_V1:\s*(\{[^\n]*\})', text):
        record = json.loads(match.group(1))
        account_dates.append(record['date'])
        if record.get('strategy_mode') != 'fixed_baseline':
            raise ValueError('Expected experiment 17 fixed baseline log')
        if record.get('fixed_baseline_market_filter', False):
            raise ValueError('Market filter must be disabled')
        if record.get('price_basis') != 'front_ratio':
            raise ValueError('Expected front_ratio history')
    import ast

    dates = []
    for match in re.finditer(
            r'EXECUTION_BASIS_OPEN:\s*front_ratio\s+(\d{8})\s+(\{[^\n]*\})', text):
        prices = ast.literal_eval(match.group(2))
        rows.append([prices[symbol] for symbol in SYMBOLS])
        dates.append(match.group(1))
    values = np.asarray(rows, dtype=float)
    if len(values) < 252 or np.any(~np.isfinite(values)) or np.any(values <= 0):
        raise ValueError('Insufficient or invalid joint price history')
    if dates != sorted(set(dates)):
        raise ValueError('Dates must be unique and increasing')
    if dates != account_dates:
        raise ValueError('Price dates must match all daily account records')
    return dates, values


def simulate(returns, initial_prices, paths=10000, days=1260, seed=17, block=20):
    """Rebalance at opens with experiment-17 lots, cash and execution thresholds."""
    returns = np.asarray(returns, dtype=float)
    if (returns.ndim != 2 or returns.shape[1] != 3 or len(returns) < block
            or np.any(~np.isfinite(returns)) or np.any(returns <= -1)
            or paths <= 0 or days <= 0 or block <= 0):
        raise ValueError('Invalid simulation inputs')
    prices = np.broadcast_to(np.asarray(initial_prices, dtype=float), (paths, 3)).copy()
    if np.any(~np.isfinite(prices)) or np.any(prices <= 0):
        raise ValueError('Invalid initial prices')
    rng = np.random.default_rng(seed)
    shares = np.zeros((paths, 3))
    cash = np.full(paths, 1000000.0)
    peak = cash.copy()
    drawdown = np.zeros(paths)
    fees = np.zeros(paths)
    trades = np.zeros(paths, dtype=int)
    starts = np.zeros(paths, dtype=int)
    for day in range(days + 1):
        balance = cash + np.sum(shares * prices, axis=1)
        peak = np.maximum(peak, balance)
        drawdown = np.maximum(drawdown, 1 - balance / peak)
        if day % 5 == 0 and day < days:
            targets = np.floor(balance[:, None] * 0.2 / prices / 100) * 100
            sell = np.maximum(shares - targets, 0)
            retain = (sell > 0) & (targets > 0) & (sell * prices < balance[:, None] * 0.03)
            targets = np.where(retain, shares, targets)
            sell = np.maximum(shares - targets, 0)
            notional = sell * prices
            commission = np.where(sell > 0, np.maximum(notional * 0.00015, 5), 0)
            cash += np.sum(notional * (1 - 0.0005) - commission, axis=1)
            shares -= sell
            fees += np.sum(commission + notional * 0.0005, axis=1)
            trades += np.sum(sell > 0, axis=1)
            room = np.maximum(0, balance * 0.6 - np.sum(shares * prices, axis=1))
            for asset in range(3):
                price = prices[:, asset]
                wanted = np.maximum(targets[:, asset] - shares[:, asset], 0)
                wanted = np.where(wanted * price >= balance * 0.03, wanted, 0)
                affordable = np.floor(np.minimum(cash / 1.005, room) / price / 100) * 100
                buy = np.minimum(wanted, affordable)
                value = buy * price
                commission = np.where(buy > 0, np.maximum(value * 0.00015, 5), 0)
                cash -= value * 1.0005 + commission
                shares[:, asset] += buy
                room -= value
                fees += commission + value * 0.0005
                trades += buy > 0
        if np.any(cash < -1e-6):
            raise RuntimeError('Negative simulated cash')
        if day == days:
            break
        if day % block == 0:
            starts = rng.integers(0, len(returns) - block + 1, size=paths)
        prices *= 1 + returns[starts + day % block]
    cagr = (balance / 1000000) ** (252 / days) - 1
    return {
        'cagr': cagr, 'drawdown': drawdown, 'balance': balance,
        'cost': fees, 'trades': trades,
    }


def summarize(result):
    return {
        'cagr_percentiles_5_25_50_75_95': np.percentile(
            result['cagr'], [5, 25, 50, 75, 95]).tolist(),
        'drawdown_percentiles_50_90_95_99': np.percentile(
            result['drawdown'], [50, 90, 95, 99]).tolist(),
        'fraction_cagr_at_least_6pct': float(np.mean(result['cagr'] >= 0.06)),
        'fraction_terminal_loss': float(np.mean(result['balance'] < 1000000)),
        'fraction_drawdown_over_20pct': float(np.mean(result['drawdown'] > 0.20)),
        'median_cost': float(np.median(result['cost'])),
        'median_trades': float(np.median(result['trades'])),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    dates, prices = load_prices(args.log)
    returns = prices[1:] / prices[:-1] - 1
    logs = np.log1p(returns)
    scenarios = {
        'historical_joint_blocks_20': returns,
        'gold_zero_log_drift': np.expm1(logs - [0, 0, logs[:, 2].mean()]),
        'all_assets_zero_log_drift': np.expm1(logs - logs.mean(axis=0)),
        'higher_volatility_1_5x': np.expm1(
            logs.mean(axis=0) + 1.5 * (logs - logs.mean(axis=0))),
    }
    report = {
        'source_dates': [dates[0], dates[-1]],
        'observations': len(prices),
        'paths_per_scenario': 10000, 'horizon_trading_days': 1260, 'seed': 17,
        'initial_prices': prices[-1].tolist(),
        'annualized_historical_log_drift': (logs.mean(axis=0) * 252).tolist(),
        'return_correlation': np.corrcoef(returns.T).tolist(),
        'limitations': [
            'Conditional scenario frequencies, not calibrated future probabilities.',
            'Joint moving blocks preserve within-block dependence, not all regimes.',
            'Uses adjusted open-to-open observations, not the QMT close NAV.',
            'Future shares start at final observed adjusted prices; no extra dividends.',
            'No leverage, interest on cash, market filter or portfolio stop.',
            'Historical drift and vendor adjustments may not recur; unobserved crises absent.',
            'Costs, 100-share lots, 3% threshold, 60% cap and 5-day rebalances modeled.',
        ],
        'scenarios': {},
    }
    for name, data in scenarios.items():
        report['scenarios'][name] = summarize(simulate(data, prices[-1]))
    report['scenarios']['historical_joint_blocks_60'] = summarize(
        simulate(returns, prices[-1], block=60))
    Path(args.output).write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
