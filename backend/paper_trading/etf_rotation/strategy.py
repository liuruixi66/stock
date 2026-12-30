"""Transparent, long-only ETF rotation signals; this module never submits orders."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Mapping

import numpy as np

from .gpu_research import (
    DEFAULT_PARAMETERS,
    PricePanel,
    SearchParameters,
    _scheduled_signal_index,
    _validate_rebalance_offset,
)


@dataclass(frozen=True)
class AssetSignal:
    symbol: str
    group: str
    short_momentum: float | None
    momentum: float | None
    annualized_volatility: float | None
    trend_mean: float | None
    score: float | None
    eligible: bool
    selected: bool
    target_weight: float
    reason: str


@dataclass(frozen=True)
class StrategyDecision:
    as_of_date: str
    signal_date: str
    rebalance_due: bool
    target_weights: dict[str, float]
    cash_weight: float
    signals: tuple[AssetSignal, ...]


def _validate_parameters(parameters: SearchParameters) -> None:
    integer_fields = (
        parameters.short_window,
        parameters.momentum_window,
        parameters.trend_window,
        parameters.volatility_window,
        parameters.holdings_per_group,
        parameters.rebalance_days,
    )
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1
           for value in integer_fields):
        raise ValueError('Strategy windows, holdings, and rebalance_days must be positive integers')
    if not (
        parameters.short_window < parameters.momentum_window < parameters.trend_window
        and parameters.volatility_window <= parameters.momentum_window
    ):
        raise ValueError('Strategy windows must satisfy short < momentum < trend and volatility <= momentum')
    if (not math.isfinite(parameters.target_volatility)
            or parameters.target_volatility < 0
            or not math.isfinite(parameters.max_asset_volatility)
            or parameters.max_asset_volatility <= 0
            or not math.isfinite(parameters.shrinkage)
            or not 0 <= parameters.shrinkage <= 1):
        raise ValueError('Invalid volatility target, asset volatility cap, or shrinkage')


def _validate_budgets(
    group_budgets: Mapping[str, float], groups: set[str],
) -> dict[str, float]:
    if set(group_budgets) != groups:
        raise ValueError(f'Provide exactly one budget for each group; expected {sorted(groups)}')
    budgets = {}
    for group, value in group_budgets.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f'Invalid group budget for {group!r}')
        budget = float(value)
        if not math.isfinite(budget) or not 0 <= budget <= 1:
            raise ValueError(f'Invalid group budget for {group!r}')
        budgets[group] = budget
    if sum(budgets.values()) > 1 + 1e-9:
        raise ValueError('Group budgets exceed 100% of account equity')
    return budgets


def generate_decision(
    panel: PricePanel,
    group_budgets: Mapping[str, float],
    parameters: SearchParameters = DEFAULT_PARAMETERS,
    as_of_index: int | None = None,
    rebalance_offset: int = 0,
) -> StrategyDecision:
    """Build the latest rebalance target from completed prices only.

    Rebalance dates are anchored at row ``-rebalance_offset`` before this panel,
    matching ``gpu_research._simulate``.
    A decision made on a row is intended for execution after that row is complete.
    On non-rebalance rows, the previous scheduled signal and its targets are returned.
    """
    _validate_parameters(parameters)
    if not panel.dates or not panel.symbols or len(panel.groups) != len(panel.symbols):
        raise ValueError('Price panel must contain dates, symbols, and one group per symbol')
    if panel.prices.shape != (len(panel.dates), len(panel.symbols)):
        raise ValueError('Price panel dimensions do not match its dates and symbols')
    if len(set(panel.symbols)) != len(panel.symbols):
        raise ValueError('Price panel symbols must be unique')

    if as_of_index is None:
        as_of_index = len(panel.dates) - 1
    if (isinstance(as_of_index, bool) or not isinstance(as_of_index, int)
            or not 0 <= as_of_index < len(panel.dates)):
        raise ValueError('as_of_index must identify a row in the price panel')
    _validate_rebalance_offset(rebalance_offset)

    groups = set(panel.groups)
    budgets = _validate_budgets(group_budgets, groups)
    signal_index = _scheduled_signal_index(
        as_of_index, parameters.rebalance_days, rebalance_offset,
    )
    if signal_index < 0:
        raise ValueError(
            'Price panel must include the last scheduled rebalance row; '
            'provide more history or the prior signal separately',
        )
    rebalance_due = (
        (as_of_index + rebalance_offset) % parameters.rebalance_days == 0
    )
    prices = panel.prices[:signal_index + 1]
    if np.any(np.isinf(prices)):
        raise ValueError('Visible price history cannot contain infinite prices')
    observed = prices[np.isfinite(prices)]
    if np.any(observed <= 0):
        raise ValueError('Visible observed prices must be positive')

    latest = prices[-1]
    target_weights = {symbol: 0.0 for symbol in panel.symbols}
    symbol_order = {symbol: index for index, symbol in enumerate(panel.symbols)}
    signals_by_symbol: dict[str, dict] = {}
    eligible_by_group: dict[str, list[dict]] = {group: [] for group in groups}

    for index, (symbol, group) in enumerate(zip(panel.symbols, panel.groups)):
        signal = {
            'symbol': symbol,
            'group': group,
            'short_momentum': None,
            'momentum': None,
            'annualized_volatility': None,
            'trend_mean': None,
            'score': None,
            'eligible': False,
            'selected': False,
            'target_weight': 0.0,
            'reason': 'insufficient_history',
        }
        signals_by_symbol[symbol] = signal
        required_history = max(
            parameters.short_window + 1,
            parameters.momentum_window + 1,
            parameters.trend_window,
            parameters.volatility_window + 1,
        )
        if len(prices) < required_history:
            continue

        column = prices[:, index]
        short_start = len(column) - 1 - parameters.short_window
        momentum_start = len(column) - 1 - parameters.momentum_window
        trend_start = len(column) - parameters.trend_window
        volatility_start = len(column) - parameters.volatility_window - 1
        short_prices = column[short_start:]
        momentum_prices = column[momentum_start:]
        trend_prices = column[trend_start:]
        volatility_prices = column[volatility_start:]
        if (len(short_prices) != parameters.short_window + 1
                or len(momentum_prices) != parameters.momentum_window + 1
                or len(trend_prices) != parameters.trend_window
                or len(volatility_prices) != parameters.volatility_window + 1
                or not all(np.all(np.isfinite(values)) for values in (
                    short_prices, momentum_prices, trend_prices, volatility_prices,
                ))):
            continue

        short_momentum = float(short_prices[-1] / short_prices[0] - 1)
        momentum = float(momentum_prices[-1] / momentum_prices[0] - 1)
        trend_mean = float(np.mean(trend_prices))
        daily_returns = volatility_prices[1:] / volatility_prices[:-1] - 1
        annualized_volatility = float(np.std(daily_returns, ddof=0) * math.sqrt(252))
        signal.update({
            'short_momentum': short_momentum,
            'momentum': momentum,
            'annualized_volatility': annualized_volatility,
            'trend_mean': trend_mean,
        })

        if short_momentum <= 0 or momentum <= 0:
            signal['reason'] = 'nonpositive_momentum'
            continue
        if latest[index] <= trend_mean:
            signal['reason'] = 'below_trend'
            continue
        if (annualized_volatility <= 1e-8
                or annualized_volatility > parameters.max_asset_volatility):
            signal['reason'] = 'volatility_out_of_range'
            continue

        score = (0.4 * short_momentum + 0.6 * momentum) / max(
            annualized_volatility, 0.03,
        )
        signal.update({'score': score, 'eligible': True, 'reason': 'not_selected'})
        eligible_by_group[group].append(signal)

    for group, candidates in eligible_by_group.items():
        budget = budgets[group]
        if budget <= 0 or not candidates:
            continue
        candidates.sort(key=lambda item: (-item['score'], symbol_order[item['symbol']]))
        selected = candidates[:parameters.holdings_per_group]
        inverse_volatility = [
            1 / max(item['annualized_volatility'], 0.03) for item in selected
        ]
        inverse_total = sum(inverse_volatility)
        equal_weight = 1 / len(selected)
        allocations = [
            (1 - parameters.shrinkage) * inverse / inverse_total
            + parameters.shrinkage * equal_weight
            for inverse in inverse_volatility
        ]
        conservative_volatility = sum(
            allocation * item['annualized_volatility']
            for allocation, item in zip(allocations, selected)
        )
        exposure = min(
            parameters.target_volatility / conservative_volatility, 1.0,
        ) if conservative_volatility > 0 else 0.0
        for item, allocation in zip(selected, allocations):
            weight = allocation * exposure * budget
            item.update({
                'selected': True,
                'target_weight': weight,
                'reason': 'selected',
            })
            target_weights[item['symbol']] = weight

    invested = sum(target_weights.values())
    if invested > 1 + 1e-6 or not math.isfinite(invested):
        raise RuntimeError('Calculated target weights exceed available account equity')
    cash_weight = max(0.0, 1.0 - invested)
    signals = tuple(
        AssetSignal(**signals_by_symbol[symbol]) for symbol in panel.symbols
    )
    return StrategyDecision(
        as_of_date=panel.dates[as_of_index],
        signal_date=panel.dates[signal_index],
        rebalance_due=rebalance_due,
        target_weights=target_weights,
        cash_weight=cash_weight,
        signals=signals,
    )