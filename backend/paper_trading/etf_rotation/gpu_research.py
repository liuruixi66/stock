"""Two-GPU, long-only ETF rotation parameter search; never connects to a broker."""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import tempfile

import numpy as np


@dataclass(frozen=True)
class SearchParameters:
    short_window: int
    momentum_window: int
    trend_window: int
    volatility_window: int
    holdings_per_group: int
    rebalance_days: int
    target_volatility: float
    max_asset_volatility: float = 0.45
    shrinkage: float = 0.25


@dataclass(frozen=True)
class PricePanel:
    dates: tuple[str, ...]
    symbols: tuple[str, ...]
    groups: tuple[str, ...]
    prices: np.ndarray


DEFAULT_PARAMETERS = SearchParameters(
    short_window=10, momentum_window=60, trend_window=120, volatility_window=20,
    holdings_per_group=2, rebalance_days=5, target_volatility=0.15,
)


def _validate_rebalance_offset(rebalance_offset: int) -> None:
    if (isinstance(rebalance_offset, bool) or not isinstance(rebalance_offset, int)
            or rebalance_offset < 0):
        raise ValueError('rebalance_offset must be a nonnegative integer')


def _scheduled_signal_index(
    index: int, rebalance_days: int, rebalance_offset: int = 0,
) -> int:
    """Return a local row index for a cadence anchored before the current panel."""
    absolute_index = index + rebalance_offset
    return (absolute_index // rebalance_days) * rebalance_days - rebalance_offset


def candidate_grid() -> list[SearchParameters]:
    """Return a fixed, reviewable search space rather than unbounded tuning."""
    candidates = []
    for short in (5, 10, 20):
        for momentum in (20, 60, 120):
            if short >= momentum:
                continue
            for trend in (60, 120, 180):
                if trend <= momentum:
                    continue
                for volatility in (10, 20):
                    if volatility > momentum:
                        continue
                    for holdings in (1, 2, 3):
                        for rebalance in (5, 10, 20):
                            for target_volatility in (0.10, 0.15, 0.20):
                                for max_asset_volatility in (0.30, 0.45, 0.60):
                                    for shrinkage in (0.0, 0.25, 0.5):
                                        candidates.append(SearchParameters(
                                            short_window=short,
                                            momentum_window=momentum,
                                            trend_window=trend,
                                            volatility_window=volatility,
                                            holdings_per_group=holdings,
                                            rebalance_days=rebalance,
                                            target_volatility=target_volatility,
                                            max_asset_volatility=max_asset_volatility,
                                            shrinkage=shrinkage,
                                        ))
    return candidates


def _parse_day(value: str) -> str:
    value = value.strip()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        try:
            return datetime.strptime(value, '%Y%m%d').date().isoformat()
        except ValueError as exc:
            raise ValueError(f'Invalid date {value!r}; use YYYY-MM-DD or YYYYMMDD') from exc


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def load_panel(path: str | Path, price_column: str = 'adj_close') -> PricePanel:
    """Read normalized daily bars and reject duplicate or internally missing prices.

    Required CSV columns: date, symbol, group, and the selected price column.
    A symbol may begin later than others, but gaps after its first bar are rejected.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f'Input price CSV not found: {path}')
    rows = []
    symbols_to_group: dict[str, str] = {}
    seen = set()
    with path.open('r', newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream)
        required = {'date', 'symbol', 'group', price_column}
        missing = required.difference(reader.fieldnames or ())
        if missing:
            raise ValueError(f'CSV is missing required columns: {sorted(missing)}')
        for line, row in enumerate(reader, 2):
            day = _parse_day(row['date'])
            symbol = row['symbol'].strip()
            group = row['group'].strip()
            if not symbol or not group:
                raise ValueError(f'Empty symbol or group on CSV line {line}')
            key = (day, symbol)
            if key in seen:
                raise ValueError(f'Duplicate daily bar for {symbol} on {day}')
            seen.add(key)
            previous_group = symbols_to_group.setdefault(symbol, group)
            if previous_group != group:
                raise ValueError(f'Symbol {symbol} has more than one group')
            try:
                price = float(row[price_column])
            except (TypeError, ValueError) as exc:
                raise ValueError(f'Invalid {price_column} for {symbol} on {day}') from exc
            if not math.isfinite(price) or price <= 0:
                raise ValueError(f'Nonpositive or nonfinite price for {symbol} on {day}')
            rows.append((day, symbol, group, price))

    if not rows:
        raise ValueError('Input CSV contains no price rows')
    dates = tuple(sorted({row[0] for row in rows}))
    symbols = tuple(sorted(symbols_to_group))
    date_index = {day: index for index, day in enumerate(dates)}
    symbol_index = {symbol: index for index, symbol in enumerate(symbols)}
    prices = np.full((len(dates), len(symbols)), np.nan, dtype=np.float32)
    for day, symbol, _, price in rows:
        prices[date_index[day], symbol_index[symbol]] = price

    for symbol, column in symbol_index.items():
        observations = np.flatnonzero(np.isfinite(prices[:, column]))
        if not len(observations):
            raise ValueError(f'No valid observations for {symbol}')
        expected = np.arange(observations[0], observations[-1] + 1)
        if not np.array_equal(observations, expected):
            observed = set(observations.tolist())
            missing_day = dates[next(index for index in expected if index not in observed)]
            raise ValueError(f'Missing price for {symbol} on {missing_day}')

    groups = tuple(symbols_to_group[symbol] for symbol in symbols)
    return PricePanel(dates, symbols, groups, prices)


def parse_budgets(value: str, groups: tuple[str, ...]) -> dict[str, float]:
    budgets = {}
    for item in value.split(','):
        if not item.strip():
            continue
        try:
            name, number = item.split('=', 1)
            budget = float(number)
        except ValueError as exc:
            raise ValueError('Budgets must look like group=0.4,another=0.2') from exc
        name = name.strip()
        if not name or name in budgets or not math.isfinite(budget) or not 0 <= budget <= 1:
            raise ValueError(f'Invalid or duplicate group budget: {item}')
        budgets[name] = budget
    if set(budgets) != set(groups):
        raise ValueError(
            f'Provide exactly one budget for each CSV group; expected {sorted(groups)}',
        )
    if sum(budgets.values()) > 1 + 1e-9:
        raise ValueError('Group budgets exceed 100% of account equity')
    return budgets


def _precompute_features(torch, prices, parameters: list[SearchParameters]):
    nan = float('nan')
    valid_prices = torch.isfinite(prices)
    safe_prices = torch.where(valid_prices, prices, torch.zeros_like(prices))
    # Prefix sums below are shared across all parameter candidates on this GPU.
    price_prefix = torch.cat((
        torch.zeros((1, prices.shape[1]), dtype=prices.dtype, device=prices.device),
        torch.cumsum(safe_prices, dim=0),
    ), dim=0)
    valid_prefix = torch.cat((
        torch.zeros((1, prices.shape[1]), dtype=prices.dtype, device=prices.device),
        torch.cumsum(valid_prices.to(prices.dtype), dim=0),
    ), dim=0)

    def close_roll(window):
        sums = price_prefix[window:] - price_prefix[:-window]
        counts = valid_prefix[window:] - valid_prefix[:-window]
        out = torch.full_like(prices, nan)
        out[window - 1:] = torch.where(
            counts == window, sums / window, torch.full_like(sums, nan),
        )
        return out

    momentum_windows = {item.short_window for item in parameters}
    momentum_windows.update(item.momentum_window for item in parameters)
    trend_windows = {item.trend_window for item in parameters}
    volatility_windows = {item.volatility_window for item in parameters}
    momentums = {}
    for window in momentum_windows:
        counts = valid_prefix[window + 1:] - valid_prefix[:-(window + 1)]
        result = torch.full_like(prices, nan)
        current = safe_prices[window:]
        prior = safe_prices[:-window]
        values = current / torch.clamp(prior, min=1e-12) - 1
        result[window:] = torch.where(
            counts == window + 1, values, torch.full_like(values, nan),
        )
        momentums[window] = result

    trend_means = {window: close_roll(window) for window in trend_windows}
    returns = torch.full_like(prices, nan)
    returns[1:] = prices[1:] / prices[:-1] - 1
    return_valid = torch.isfinite(returns)
    safe_returns = torch.where(return_valid, returns, torch.zeros_like(returns))
    return_prefix = torch.cat((
        torch.zeros((1, prices.shape[1]), dtype=prices.dtype, device=prices.device),
        torch.cumsum(safe_returns, dim=0),
    ), dim=0)
    square_prefix = torch.cat((
        torch.zeros((1, prices.shape[1]), dtype=prices.dtype, device=prices.device),
        torch.cumsum(safe_returns.square(), dim=0),
    ), dim=0)
    return_count_prefix = torch.cat((
        torch.zeros((1, prices.shape[1]), dtype=prices.dtype, device=prices.device),
        torch.cumsum(return_valid.to(prices.dtype), dim=0),
    ), dim=0)
    volatilities = {}
    for window in volatility_windows:
        sums = return_prefix[window:] - return_prefix[:-window]
        sums_sq = square_prefix[window:] - square_prefix[:-window]
        counts = return_count_prefix[window:] - return_count_prefix[:-window]
        mean_return = sums / window
        variance = torch.clamp(sums_sq / window - mean_return.square(), min=0)
        result = torch.full_like(prices, nan)
        result[window - 1:] = torch.where(
            counts == window, torch.sqrt(variance * 252),
            torch.full_like(variance, nan),
        )
        volatilities[window] = result

    return momentums, trend_means, volatilities


def _batch_candidate_targets(
    torch, prices, groups, group_budgets, parameters: list[SearchParameters], features,
):
    momentums, trend_means, volatilities = features
    device = prices.device
    dates_count, symbol_count = prices.shape
    batch_count = len(parameters)
    short = torch.stack([
        momentums[item.short_window] for item in parameters
    ])
    medium = torch.stack([
        momentums[item.momentum_window] for item in parameters
    ])
    trend = torch.stack([
        trend_means[item.trend_window] for item in parameters
    ])
    volatility = torch.stack([
        volatilities[item.volatility_window] for item in parameters
    ])
    max_volatility = torch.tensor(
        [item.max_asset_volatility for item in parameters],
        dtype=prices.dtype, device=device,
    ).view(batch_count, 1, 1)
    target_volatility = torch.tensor(
        [item.target_volatility for item in parameters],
        dtype=prices.dtype, device=device,
    ).view(batch_count, 1, 1)
    shrinkage = torch.tensor(
        [item.shrinkage for item in parameters],
        dtype=prices.dtype, device=device,
    ).view(batch_count, 1, 1)
    holdings = torch.tensor(
        [item.holdings_per_group for item in parameters],
        dtype=torch.long, device=device,
    ).view(batch_count, 1, 1)
    targets = torch.zeros(
        (batch_count, dates_count, symbol_count),
        dtype=prices.dtype, device=device,
    )
    grouped_indices: dict[str, list[int]] = {}
    for index, group in enumerate(groups):
        grouped_indices.setdefault(group, []).append(index)

    for group, indices in grouped_indices.items():
        budget = group_budgets[group]
        if budget <= 0:
            continue
        index_tensor = torch.tensor(indices, dtype=torch.long, device=device)
        short_group = short[:, :, index_tensor]
        medium_group = medium[:, :, index_tensor]
        trend_group = trend[:, :, index_tensor]
        volatility_group = volatility[:, :, index_tensor]
        close = prices.unsqueeze(0)[:, :, index_tensor]
        eligible = (
            torch.isfinite(short_group) & torch.isfinite(medium_group)
            & torch.isfinite(trend_group) & torch.isfinite(volatility_group)
            & (short_group > 0) & (medium_group > 0) & (close > trend_group)
            & (volatility_group > 1e-8)
            & (volatility_group <= max_volatility)
        )
        scores = (0.4 * short_group + 0.6 * medium_group) / torch.clamp(
            volatility_group, min=0.03,
        )
        scores = torch.where(eligible, scores, torch.full_like(scores, -float('inf')))
        top_count = min(max(item.holdings_per_group for item in parameters), len(indices))
        selected_local = torch.argsort(
            scores, dim=2, descending=True, stable=True,
        )[:, :, :top_count]
        selected_scores = scores.gather(2, selected_local)
        selected_volatility = volatility_group.gather(2, selected_local)
        ranks = torch.arange(top_count, dtype=torch.long, device=device).view(1, 1, -1)
        selected_mask = torch.isfinite(selected_scores) & (ranks < holdings)
        inverse_volatility = torch.where(
            selected_mask,
            1 / torch.clamp(torch.nan_to_num(selected_volatility, nan=0.0), min=0.03),
            torch.zeros_like(selected_volatility),
        )
        inverse_total = inverse_volatility.sum(dim=2, keepdim=True)
        valid_count = selected_mask.sum(dim=2, keepdim=True).clamp(min=1)
        normalized_inverse = inverse_volatility / torch.clamp(inverse_total, min=1e-12)
        equal_weight = selected_mask.to(prices.dtype) / valid_count
        allocation = (1 - shrinkage) * normalized_inverse + shrinkage * equal_weight
        conservative_volatility = (
            allocation * torch.nan_to_num(selected_volatility, nan=0.0)
        ).sum(dim=2, keepdim=True)
        exposure = torch.where(
            conservative_volatility > 0,
            torch.clamp(target_volatility
                        / torch.clamp(conservative_volatility, min=1e-12), max=1),
            torch.zeros_like(conservative_volatility),
        )
        selected_weights = allocation * exposure * budget
        selected_global = index_tensor[selected_local]
        targets.scatter_add_(2, selected_global, selected_weights)

    if targets.shape != (batch_count, dates_count, symbol_count):
        raise RuntimeError('Internal target matrix shape mismatch')
    return targets


def _candidate_targets(torch, prices, groups, group_budgets, parameters, features):
    """Compatibility helper used by single-candidate tests and final evaluation."""
    result = _batch_candidate_targets(
        torch, prices, groups, group_budgets, [parameters], features,
    )
    return result[0].detach().cpu().numpy()


def _validate_cost_bps(cost_bps: float) -> None:
    if not math.isfinite(cost_bps) or not 0 <= cost_bps < 10000:
        raise ValueError('cost_bps must be finite and in [0, 10000)')


def _execute_rebalance(weights, target, can_trade, cost_rate, where):
    """Trade in units of pre-fee NAV; keep unquoted positions unchanged."""
    delta = where(can_trade, target - weights, 0.0)
    sells = (-delta).clip(min=0)
    buys = delta.clip(min=0)
    cash = 1 - weights.sum(axis=-1, keepdims=True)
    cash = (cash + sells.sum(axis=-1, keepdims=True) * (1 - cost_rate)).clip(min=0)
    buy_total = buys.sum(axis=-1, keepdims=True)
    required = buy_total * (1 + cost_rate)
    scale = (cash / where(required > 0, required, 1.0)).clip(max=1)
    buys = buys * scale
    return weights - sells + buys, (sells + buys).sum(axis=-1)


def _simulate(
    prices: np.ndarray, dates: tuple[str, ...], sparse_targets: np.ndarray,
    parameters: SearchParameters, cost_bps: float, start_index: int, end_index: int,
    rebalance_offset: int = 0,
) -> tuple[dict, np.ndarray]:
    day_count = len(dates)
    if prices.shape[0] != day_count or sparse_targets.shape != prices.shape:
        raise ValueError('Price and target arrays do not match the date axis')
    if not 0 <= start_index < end_index <= day_count:
        raise ValueError('Invalid evaluation date range')
    _validate_rebalance_offset(rebalance_offset)
    _validate_cost_bps(cost_bps)

    quotes = np.isfinite(prices) & (prices > 0)
    rows = np.arange(day_count)[:, None]
    last_quote = np.maximum.accumulate(np.where(quotes, rows, -1), axis=0)
    marks = np.take_along_axis(prices, last_quote.clip(min=0), axis=0).astype(np.float64)
    marks[last_quote < 0] = 1.0
    relatives = np.ones_like(marks[:-1])
    np.divide(marks[1:], marks[:-1], out=relatives, where=last_quote[:-1] >= 0)
    asset_returns = relatives - 1

    period_count = day_count - 1
    net = np.zeros(period_count, dtype=np.float64)
    turnover = np.zeros(period_count, dtype=np.float64)
    invested = np.zeros(period_count, dtype=np.float64)
    weights = np.zeros(prices.shape[1], dtype=np.float64)
    cost_rate = cost_bps / 10000
    for day_index in range(period_count):
        if day_index > 0:
            signal_index = _scheduled_signal_index(
                day_index - 1, parameters.rebalance_days, rebalance_offset,
            )
            if ((day_index - 1 + rebalance_offset) % parameters.rebalance_days == 0
                    and signal_index >= 0):
                weights, turnover[day_index] = _execute_rebalance(
                    weights, sparse_targets[signal_index], quotes[day_index],
                    cost_rate, np.where,
                )

        daily_return = float(np.sum(weights * asset_returns[day_index]))
        invested[day_index] = weights.sum()
        net[day_index] = daily_return - turnover[day_index] * cost_rate
        growth = 1 + net[day_index]
        if not math.isfinite(growth) or growth <= 0:
            raise ValueError('Portfolio net value is nonfinite or nonpositive')
        weights = weights * relatives[day_index] / growth

    return_indices = np.arange(1, day_count)
    mask = (return_indices >= start_index) & (return_indices < end_index)
    period = net[mask]
    if not len(period) or np.any(~np.isfinite(period)) or np.any(period <= -1):
        raise ValueError('Evaluation period contains invalid or insufficient returns')

    curve = np.concatenate(([1.0], np.cumprod(1 + period)))
    peak = np.maximum.accumulate(curve)
    max_drawdown = float(np.max(1 - curve / peak))
    total_return = float(curve[-1] - 1)
    cagr = float(curve[-1] ** (252 / len(period)) - 1) if curve[-1] > 0 else -1.0
    deviation = float(np.std(period, ddof=1)) if len(period) > 1 else 0.0
    sharpe = float(np.mean(period) / deviation * math.sqrt(252)) if deviation > 0 else 0.0
    turnover_values = turnover[mask]
    years = len(period) / 252
    metrics = {
        'start_date': dates[start_index],
        'end_date': dates[end_index - 1],
        'trading_days': int(len(period)),
        'total_net_return': total_return,
        'annualized_net_return': cagr,
        'max_drawdown': max_drawdown,
        'annualized_sharpe': sharpe,
        'one_way_turnover_per_year': float(turnover_values.sum() / years) if years else 0.0,
        'invested_day_fraction': float(np.mean(invested[mask] > 0)),
    }
    return metrics, net


def _objective(metrics: dict) -> float:
    return metrics['annualized_net_return'] - 0.5 * metrics['max_drawdown']


def _batch_metrics(
    torch, prices, targets, dates: tuple[str, ...],
    parameters: list[SearchParameters], cost_bps: float,
    evaluation_ranges: tuple[tuple[int, int], ...],
    rebalance_offset: int = 0,
) -> list[list[dict]]:
    _validate_rebalance_offset(rebalance_offset)
    _validate_cost_bps(cost_bps)
    batch_count, day_count, symbol_count = targets.shape
    rebalance_days = [item.rebalance_days for item in parameters]
    intervals = torch.tensor(
        rebalance_days,
        dtype=torch.long, device=prices.device,
    ).view(batch_count)
    cadences = set(rebalance_days)
    weights = torch.zeros(
        (batch_count, symbol_count), dtype=torch.float64, device=prices.device,
    )
    quotes = torch.isfinite(prices) & (prices > 0)
    rows = torch.arange(day_count, device=prices.device).unsqueeze(1)
    last_quote = torch.where(quotes, rows, -1).cummax(dim=0).values
    marks = prices.gather(0, last_quote.clamp(min=0)).to(torch.float64)
    marks = torch.where(last_quote >= 0, marks, 1.0)
    relatives = torch.where(last_quote[:-1] >= 0, marks[1:] / marks[:-1], 1.0)
    returns = relatives - 1
    net = torch.zeros(
        (batch_count, day_count - 1), dtype=torch.float64, device=prices.device,
    )
    turnover = torch.zeros_like(net)
    invested = torch.zeros_like(net)
    invalid_nav = torch.zeros(batch_count, dtype=torch.bool, device=prices.device)
    cost_rate = cost_bps / 10000
    for day_index in range(day_count - 1):
        absolute_signal_index = day_index - 1 + rebalance_offset
        if day_index > 0 and any(absolute_signal_index % days == 0 for days in cadences):
            scheduled = absolute_signal_index % intervals == 0
            weights, turnover[:, day_index] = _execute_rebalance(
                weights, targets[:, day_index - 1, :],
                scheduled.unsqueeze(1) & quotes[day_index], cost_rate, torch.where,
            )

        daily_return = (weights * returns[day_index]).sum(dim=1)
        invested[:, day_index] = weights.sum(dim=1)
        net[:, day_index] = daily_return - turnover[:, day_index] * cost_rate
        growth = 1 + net[:, day_index]
        valid_nav = torch.isfinite(growth) & (growth > 0)
        invalid_nav |= ~valid_nav
        weights = weights * relatives[day_index] / torch.where(
            valid_nav, growth, 1.0,
        ).unsqueeze(1)

    if torch.any(invalid_nav):
        raise ValueError('Portfolio net value is nonfinite or nonpositive')

    return_indices = torch.arange(1, day_count, dtype=torch.long, device=prices.device)
    results = [[] for _ in parameters]

    for start, end in evaluation_ranges:
        mask = (return_indices >= start) & (return_indices < end)
        period = net[:, mask].to(torch.float64)
        if period.shape[1] < 2:
            raise ValueError('Evaluation fold must contain at least two daily returns')
        if torch.any(~torch.isfinite(period)) or torch.any(period <= -1):
            raise ValueError('Evaluation fold contains invalid net returns')
        curve = torch.cat((
            torch.ones((batch_count, 1), dtype=period.dtype, device=prices.device),
            torch.cumprod(1 + period, dim=1),
        ), dim=1)
        peak = torch.cummax(curve, dim=1).values
        drawdown = (1 - curve / peak).amax(dim=1)
        ending = curve[:, -1]
        annualized = torch.pow(torch.clamp(ending, min=1e-12), 252 / period.shape[1]) - 1
        deviation = period.std(dim=1, unbiased=True)
        sharpe = torch.where(
            deviation > 0,
            period.mean(dim=1) / deviation * math.sqrt(252),
            torch.zeros_like(deviation),
        )
        turnover_period = turnover[:, mask].to(torch.float64)
        years = period.shape[1] / 252
        invested_period = invested[:, mask] > 0
        metrics = {
            'start_date': start,
            'end_date': end,
            'trading_days': period.shape[1],
            'total_net_return': ending - 1,
            'annualized_net_return': annualized,
            'max_drawdown': drawdown,
            'annualized_sharpe': sharpe,
            'one_way_turnover_per_year': turnover_period.sum(dim=1) / years,
            'invested_day_fraction': invested_period.to(torch.float64).mean(dim=1),
        }
        cpu_metrics = {name: value.detach().cpu().numpy() for name, value in metrics.items()
                       if name not in ('start_date', 'end_date', 'trading_days')}
        for index in range(batch_count):
            row = {
                'start_date': dates[start],
                'end_date': dates[end - 1],
                'trading_days': int(period.shape[1]),
            }
            row.update({
                name: float(values[index]) for name, values in cpu_metrics.items()
            })
            row['objective'] = _objective(row)
            results[index].append(row)
    return results


def _evaluate_candidate(
    csv_path: str, price_column: str, budgets: dict[str, float],
    parameters: SearchParameters, device_id: int, cost_bps: float,
    validation_ranges: tuple[tuple[int, int], ...], test_range: tuple[int, int] | None = None,
    rebalance_offset: int = 0,
) -> dict:
    import torch

    panel = load_panel(csv_path, price_column)
    device = torch.device(f'cuda:{device_id}')
    torch.cuda.set_device(device)
    torch.set_num_threads(1)
    tensor_prices = torch.as_tensor(panel.prices, dtype=torch.float32, device=device)
    features = _precompute_features(torch, tensor_prices, [parameters])
    targets = _candidate_targets(
        torch, tensor_prices, panel.groups, budgets, parameters, features,
    )
    validations = []
    for start, end in validation_ranges:
        metrics, _ = _simulate(
            panel.prices, panel.dates, targets, parameters, cost_bps, start, end,
            rebalance_offset,
        )
        validations.append({**metrics, 'objective': _objective(metrics)})
    result = {
        'parameters': asdict(parameters),
        'validation_folds': validations,
        'validation_objective': float(
            np.mean([item['objective'] for item in validations])
            - 0.25 * np.std([item['objective'] for item in validations]),
        ),
        'gpu': torch.cuda.get_device_name(device),
    }
    if test_range is not None:
        test, _ = _simulate(
            panel.prices, panel.dates, targets, parameters, cost_bps,
            test_range[0], test_range[1], rebalance_offset,
        )
        result['untouched_test'] = test
    return result


def _search_worker(
    csv_path: str, price_column: str, budgets: dict[str, float],
    parameters: list[SearchParameters], device_id: int, cost_bps: float,
    validation_ranges: tuple[tuple[int, int], ...], requested_batch_size: int,
    rebalance_offset: int = 0,
) -> dict:
    import torch

    panel = load_panel(csv_path, price_column)
    device = torch.device(f'cuda:{device_id}')
    torch.cuda.set_device(device)
    torch.set_num_threads(1)
    torch.cuda.reset_peak_memory_stats(device)
    tensor_prices = torch.as_tensor(panel.prices, dtype=torch.float32, device=device)
    features = _precompute_features(torch, tensor_prices, parameters)
    free_bytes, _ = torch.cuda.mem_get_info(device)
    bytes_per_candidate = len(panel.dates) * len(panel.symbols) * 64
    if bytes_per_candidate > free_bytes * 0.7:
        raise MemoryError(
            f'GPU {device_id} has insufficient free memory for even one candidate batch',
        )
    memory_batch_size = max(1, int(free_bytes * 0.35 / bytes_per_candidate))
    batch_size = min(requested_batch_size, memory_batch_size)
    results = []
    for offset in range(0, len(parameters), batch_size):
        batch = parameters[offset:offset + batch_size]
        targets = _batch_candidate_targets(
            torch, tensor_prices, panel.groups, budgets, batch, features,
        )
        fold_results = _batch_metrics(
            torch, tensor_prices, targets, panel.dates, batch, cost_bps,
            validation_ranges, rebalance_offset,
        )
        for candidate, folds in zip(batch, fold_results):
            objectives = [item['objective'] for item in folds]
            results.append({
                'parameters': asdict(candidate),
                'validation_folds': folds,
                'validation_objective': float(
                    np.mean(objectives) - 0.25 * np.std(objectives),
                ),
                'gpu': torch.cuda.get_device_name(device),
            })
        completed = min(offset + len(batch), len(parameters))
        print(
            f'GPU {device_id}: evaluated {completed}/{len(parameters)} candidates '
            f'(batch={batch_size})',
            flush=True,
        )
        del targets, fold_results
    return {
        'results': results,
        'device': {
            'index': device_id,
            'name': torch.cuda.get_device_name(device),
            'candidates': len(parameters),
            'batch_size': batch_size,
            'peak_allocated_mib': round(
                torch.cuda.max_memory_allocated(device) / (1024 ** 2), 1,
            ),
        },
    }


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        'w', encoding='utf-8', newline='\n', dir=path.parent,
        prefix=f'.{path.name}.', suffix='.tmp', delete=False,
    ) as stream:
        temporary = Path(stream.name)
        json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _split_ranges(dates: tuple[str, ...]) -> tuple[tuple[tuple[int, int], ...], tuple[int, int]]:
    count = len(dates)
    validation_start = int(count * 0.50)
    validation_middle = int(count * 0.65)
    test_start = int(count * 0.80)
    if (validation_start < 200 or validation_middle - validation_start < 60
            or test_start - validation_middle < 60 or count - test_start < 60):
        raise ValueError(
            'Need at least 200 warmup days and 60 days in each validation/test segment',
        )
    return (
        ((validation_start, validation_middle), (validation_middle, test_start)),
        (test_start, count),
    )


def run_search(
    csv_path: str | Path, output_dir: str | Path, *,
    price_column: str = 'adj_close', budget_text: str,
    devices: tuple[int, ...] = (0, 1), cost_bps: float = 6.5,
    batch_size: int = 128, rebalance_offset: int = 0,
) -> dict:
    import torch

    panel = load_panel(csv_path, price_column)
    budgets = parse_budgets(budget_text, tuple(sorted(set(panel.groups))))
    _validate_cost_bps(cost_bps)
    _validate_rebalance_offset(rebalance_offset)
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError('batch_size must be a positive integer')
    if not devices or len(set(devices)) != len(devices) or any(device < 0 for device in devices):
        raise ValueError('devices must be unique nonnegative CUDA device indices')
    available = torch.cuda.device_count()
    if any(device >= available for device in devices):
        raise RuntimeError(
            f'Requested CUDA devices {devices}, but PyTorch sees {available} device(s)',
        )
    validation_ranges, test_range = _split_ranges(panel.dates)
    maximum_window = max(item.trend_window for item in candidate_grid())
    if len(panel.dates) <= maximum_window + 200:
        raise ValueError('Price history is too short for the selected windows and date splits')

    candidates = candidate_grid()
    shards = [candidates[index::len(devices)] for index in range(len(devices))]
    results = []
    device_reports = []
    context = multiprocessing.get_context('spawn')
    with ProcessPoolExecutor(max_workers=len(devices), mp_context=context) as pool:
        futures = [
            pool.submit(
                _search_worker, str(Path(csv_path).resolve()), price_column,
                budgets, shard, device, cost_bps, validation_ranges, batch_size,
                rebalance_offset,
            )
            for device, shard in zip(devices, shards)
        ]
        for future in futures:
            completed = future.result()
            results.extend(completed['results'])
            device_reports.append(completed['device'])

    if len(results) != len(candidates):
        raise RuntimeError(
            f'GPU search returned {len(results)} of {len(candidates)} candidates',
        )
    results.sort(key=lambda row: (
        -row['validation_objective'],
        row['validation_folds'][0]['max_drawdown'],
        row['parameters']['rebalance_days'],
    ))
    winner = results[0]
    selected = SearchParameters(**winner['parameters'])
    test_result = _evaluate_candidate(
        str(Path(csv_path).resolve()), price_column, budgets, selected,
        devices[0], cost_bps, validation_ranges, test_range, rebalance_offset,
    )
    baseline_result = _evaluate_candidate(
        str(Path(csv_path).resolve()), price_column, budgets, DEFAULT_PARAMETERS,
        devices[0], cost_bps, validation_ranges, test_range, rebalance_offset,
    )
    source = Path(csv_path).resolve()
    report = {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'input_file': str(source),
        'input_sha256': _sha256_file(source),
        'price_column': price_column,
        'price_basis_warning': (
            'Returns use the selected price column; use a consistent adjusted total-return '
            'series for research. This report does not model exact fills or minimum fees.'
        ),
        'date_range': [panel.dates[0], panel.dates[-1]],
        'symbols': list(panel.symbols),
        'groups': sorted(set(panel.groups)),
        'group_budgets': budgets,
        'cost_bps_each_way': cost_bps,
        'rebalance_offset': rebalance_offset,
        'devices': [
            {'index': device, 'name': torch.cuda.get_device_name(device)}
            for device in devices
        ],
        'gpu_batch_execution': device_reports,
        'requested_batch_size_per_gpu': batch_size,
        'candidate_count': len(candidates),
        'selection_rule': (
            'Mean of two chronological validation-fold scores minus 0.25 times their '
            'population standard deviation; each score = annualized net return '
            '- 0.5 * max drawdown. Final 20% is evaluated only after selection.'
        ),
        'validation_ranges': [
            [panel.dates[start], panel.dates[end - 1]] for start, end in validation_ranges
        ],
        'untouched_test_range': [
            panel.dates[test_range[0]], panel.dates[test_range[1] - 1],
        ],
        'selected_parameters': winner['parameters'],
        'selected_validation': winner['validation_folds'],
        'selected_untouched_test': test_result['untouched_test'],
        'baseline_parameters': asdict(DEFAULT_PARAMETERS),
        'baseline_validation': baseline_result['validation_folds'],
        'baseline_untouched_test': baseline_result['untouched_test'],
        'top_validation_candidates': results[:25],
        'limitations': [
            'Research only; no order submission, account access or live-trading eligibility.',
            'The input universe must be point-in-time correct; current constituents create survivorship bias.',
            'The final test period must remain untouched after reviewing this report.',
            'Signals execute at the next trading row close; an ETF without a quote does not '
            'trade and remains valued at its last valid quote until a new quote is available.',
            'Fees are deducted from cash at a flat one-way rate. Target weights use pre-fee NAV; '
            'buys are scaled to fit cash after sells and fees. Minimum commission, spread, '
            'market impact, corporate-action cashflows and order-book fills are not modeled.',
            'Cash earns zero; the volatility scaler uses a conservative weighted-asset-volatility '
            'bound, not covariance optimization.',
            'ETF group labels and budgets are supplied by the caller and are not inferred.',
        ],
    }
    output = Path(output_dir).resolve()
    if (output / 'report.json').exists() or (output / 'strategy_params.json').exists():
        raise FileExistsError(f'Research output already exists: {output}')
    _atomic_json(output / 'report.json', report)
    _atomic_json(output / 'strategy_params.json', {
        'selected_parameters': winner['parameters'],
        'rebalance_days': winner['parameters']['rebalance_days'],
        'rebalance_offset': rebalance_offset,
        'selection_source': 'validation_folds_only',
        'untouched_test_metrics_are_not_for_reselection': True,
    })
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True, help='Normalized daily price CSV')
    parser.add_argument('--output', required=True, help='New output directory')
    parser.add_argument('--price-column', default='adj_close')
    parser.add_argument('--budgets', required=True, help='For example equity=0.4,bond=0.2')
    parser.add_argument('--devices', default='0,1', help='CUDA device indices, e.g. 0,1')
    parser.add_argument('--batch-size', type=int, default=128,
                        help='Maximum candidates per GPU tensor batch; auto-capped by free VRAM')
    parser.add_argument('--cost-bps', type=float, default=6.5,
                        help='Estimated cost per traded side in basis points')
    parser.add_argument(
        '--rebalance-offset', type=int, default=0,
        help='Trading rows before this input file where the fixed rebalance cadence starts',
    )
    args = parser.parse_args()
    devices = tuple(int(value.strip()) for value in args.devices.split(',') if value.strip())
    report = run_search(
        args.input, args.output, price_column=args.price_column,
        budget_text=args.budgets, devices=devices, cost_bps=args.cost_bps,
        batch_size=args.batch_size, rebalance_offset=args.rebalance_offset,
    )
    print(json.dumps({
        'selected_parameters': report['selected_parameters'],
        'selected_untouched_test': report['selected_untouched_test'],
        'baseline_untouched_test': report['baseline_untouched_test'],
        'report': str((Path(args.output).resolve() / 'report.json')),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
