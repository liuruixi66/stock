"""Static K9 equal-weight diagnostic strategy for local paper simulation."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path
from typing import Mapping, Sequence

import numpy as np
import pandas as pd


STRATEGY_VERSION = 'equal_weight_k9_diagnostic_v1'
STRATEGY_LABEL = 'equal_weight_k9_diagnostic'
FACTORS = (
    'reversal_1', 'amount_trend_20', 'overnight_reversal_5',
    'intraday_reversal_5', 'amihud_20', 'volatility_120',
    'ma_distance_60', 'residual_volatility_60', 'downside_volatility_60',
)
HISTORY_COUNT = 130
TOP_N = 100
EXPOSURE_BPS = 5000
MAX_POSITION_BPS = 200
MIN_AVERAGE_TURNOVER_CNY = 20_000_000
LOT_SIZE = 100

_CATALOG_PATH = (
    Path(__file__).parents[1] / 'research_backtest' / 'static_k9_final_recommendation'
    / 'factor_catalog_20261125.py'
)
_SPEC = importlib.util.spec_from_file_location('k9_factor_catalog', _CATALOG_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise ImportError('K9 research factor catalog is missing: ' + str(_CATALOG_PATH))
_CATALOG_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CATALOG_MODULE)
_FACTOR_CATALOG = {item['id']: item for item in _CATALOG_MODULE.catalog()}
FACTOR_DIRECTIONS = {factor: _FACTOR_CATALOG[factor]['direction'] for factor in FACTORS}


def robust_z(values: pd.Series) -> pd.Series:
    """Match the research diagnostic's clipped cross-sectional z-score."""
    numeric = pd.to_numeric(values, errors='coerce').replace([np.inf, -np.inf], np.nan)
    finite = numeric.dropna()
    if finite.empty:
        return pd.Series(np.nan, index=numeric.index, dtype='float64')
    median = float(finite.median())
    mad = float((finite - median).abs().median())
    lower = median - 3.0 * 1.4826 * mad
    upper = median + 3.0 * 1.4826 * mad
    clipped = finite.clip(lower=lower, upper=upper)
    mean = float(clipped.mean())
    std = float(np.sqrt(((clipped - mean) ** 2).mean()))
    result = pd.Series(np.nan, index=numeric.index, dtype='float64')
    if std <= 1e-15:
        result.loc[finite.index] = 0.0
    else:
        result.loc[finite.index] = (clipped - mean) / std
    return result


def cross_sectional_score(raw_factors: Mapping[str, pd.Series]) -> pd.Series:
    missing = set(FACTORS) - set(raw_factors)
    if missing:
        raise ValueError('Missing K9 factors: ' + ', '.join(sorted(missing)))
    parts = []
    for factor in FACTORS:
        direction = _FACTOR_CATALOG[factor]['direction']
        directed = raw_factors[factor].astype('float64') * direction
        parts.append(robust_z(directed).fillna(0.0).rename(factor))
    return pd.concat(parts, axis=1).mean(axis=1).sort_index()


def is_candidate_symbol(symbol: str, name: str = '') -> bool:
    code = str(symbol).upper()
    security_name = str(name).upper().replace(' ', '')
    if code.endswith('.BJ') or code.startswith(('68', '4', '8', '92')):
        return False
    if any(token in security_name for token in ('ST', '退', 'PT')):
        return False
    return True


def normalize_bar_date(value) -> str:
    text = str(value)
    if text.isdigit() and len(text) in (14, 17) and text[:2] in ('19', '20'):
        return text[:8]
    if text.isdigit() and len(text) == 8:
        return text
    if text.isdigit() and len(text) >= 13:
        from datetime import datetime, timezone, timedelta
        return datetime.fromtimestamp(int(text[:13]) / 1000,
                                      timezone(timedelta(hours=8))).strftime('%Y%m%d')
    if len(text) >= 10 and text[4] == '-' and text[7] == '-':
        return text[:10].replace('-', '')
    raise ValueError('Unsupported QMT daily-bar date: ' + text)


def assemble_factor_data(
    bars_by_symbol: Mapping[str, pd.DataFrame],
    names: Mapping[str, str],
    min_average_turnover_cny: float = MIN_AVERAGE_TURNOVER_CNY,
) -> tuple[dict, str]:
    symbols = sorted(symbol for symbol in bars_by_symbol
                     if is_candidate_symbol(symbol, names.get(symbol, '')))
    if not symbols:
        raise ValueError('No eligible mainland A-share symbols in QMT data')
    normalized = {}
    all_dates = set()
    required = ('open', 'high', 'low', 'close', 'pre_close', 'amount')
    aliases = {'pre_close': ('preClose', 'pre_close', 'lastClose')}
    for symbol in symbols:
        frame = bars_by_symbol[symbol]
        if frame is None or frame.empty:
            continue
        clean = frame.copy()
        clean.index = [normalize_bar_date(value) for value in clean.index]
        clean = clean[~pd.Index(clean.index).duplicated(keep='last')].sort_index()
        fields = {}
        for field in required:
            candidates = aliases.get(field, (field,))
            column = next((candidate for candidate in candidates if candidate in clean.columns), None)
            if column is not None:
                fields[field] = pd.to_numeric(clean[column], errors='coerce')
        if 'pre_close' not in fields:
            continue
        if any(field not in fields for field in ('open', 'high', 'low', 'close', 'amount')):
            continue
        normalized[symbol] = pd.DataFrame(fields, index=clean.index)
        all_dates.update(clean.index)
    symbols = sorted(normalized)
    dates = sorted(all_dates)
    if not symbols or len(dates) < HISTORY_COUNT - 1:
        raise ValueError('Insufficient completed daily history from QMT')

    data = {}
    for field in ('open', 'high', 'low', 'close', 'pre_close', 'amount'):
        data[field] = pd.DataFrame({
            symbol: normalized[symbol][field].reindex(dates) for symbol in symbols
        }, index=dates, dtype='float64')
    data['adj_close'] = data['close'].where(data['close'] > 0)
    data['adj_factor'] = pd.DataFrame(1.0, index=dates, columns=symbols).where(
        data['adj_close'].notna())
    data['ret'] = data['adj_close'].pct_change(fill_method=None)
    valid_bars = (
        data['open'].gt(0) & data['high'].gt(0) & data['low'].gt(0)
        & data['pre_close'].gt(0) & data['adj_close'].gt(0) & data['amount'].gt(0)
    )
    liquid = data['amount'].rolling(20, min_periods=20).mean().ge(
        float(min_average_turnover_cny))
    allowed = pd.Series({symbol: is_candidate_symbol(symbol, names.get(symbol, ''))
                         for symbol in symbols})
    data['pool'] = valid_bars & liquid & allowed.reindex(symbols)
    return data, dates[-1]


def score_latest(data: dict, names: Mapping[str, str]) -> tuple[dict[str, float], dict[str, float]]:
    raw = {factor: _CATALOG_MODULE.compute_raw(data, factor).iloc[-1]
           for factor in FACTORS}
    eligible = data['pool'].iloc[-1].copy()
    for factor in FACTORS:
        eligible &= raw[factor].notna()
    eligible &= pd.Series({symbol: is_candidate_symbol(symbol, names.get(symbol, ''))
                           for symbol in eligible.index})
    score = cross_sectional_score({factor: values.where(eligible)
                                   for factor, values in raw.items()})
    ranked = score.loc[eligible].sort_values(ascending=False, kind='stable')
    factor_values = {
        factor: {symbol: float(value) for symbol, value in values.items()
                 if math.isfinite(float(value))}
        for factor, values in raw.items()
    }
    return ({symbol: float(value) for symbol, value in ranked.items()}, factor_values)


def choose_targets(scores: Mapping[str, float], old: set[str], top_n: int = TOP_N) -> set[str]:
    if top_n < 1:
        raise ValueError('top_n must be positive')
    valid = {symbol: float(score) for symbol, score in scores.items()
             if math.isfinite(float(score))}
    ordered = sorted(valid, key=lambda symbol: (-valid[symbol], symbol))
    retained = {symbol for symbol in old if symbol in valid}
    if not ordered:
        return retained
    if not old:
        return set(ordered[:top_n])
    ranks = pd.Series(valid).rank(pct=True, method='average').to_dict()
    strong = [symbol for symbol in ordered if symbol not in old and ranks[symbol] >= 0.90]
    weak = sorted((symbol for symbol in old if symbol in valid and ranks[symbol] < 0.80),
                  key=lambda symbol: (valid[symbol], symbol))
    chosen = set(retained)
    while strong and len(chosen) < top_n:
        chosen.add(strong.pop(0))
    max_replacements = max(1, int(math.floor(top_n * 0.20)))
    replacements = 0
    for new_symbol in strong:
        if not weak or replacements >= max_replacements:
            break
        old_symbol = weak.pop(0)
        chosen.discard(old_symbol)
        chosen.add(new_symbol)
        replacements += 1
    return chosen


def per_name_budget(equity_cents: int, budget_bps: int, count: int,
                    maximum_position_bps: int = MAX_POSITION_BPS) -> int:
    return min(equity_cents * budget_bps // 10_000 // count,
               equity_cents * maximum_position_bps // 10_000)


def allocate_shares(
    selected: Sequence[str],
    prices_milli: Mapping[str, int],
    equity_cents: int,
    budget_bps: int = EXPOSURE_BPS,
    target_count: int | None = None,
    lot_size: int = LOT_SIZE,
    maximum_position_bps: int = MAX_POSITION_BPS,
    minimum_fee_cents: int = 500,
) -> dict[str, int]:
    if equity_cents < 0 or not 0 <= budget_bps <= 10_000 or lot_size < 1:
        raise ValueError('Invalid equity, exposure, or lot size')
    count = target_count if target_count is not None else len(selected)
    if count < 1:
        return {symbol: 0 for symbol in selected}
    budget_left = equity_cents * budget_bps // 10_000
    per_name = per_name_budget(equity_cents, budget_bps, count, maximum_position_bps)
    result = {}
    for symbol in selected:
        price = prices_milli.get(symbol, 0)
        if type(price) is not int or price <= 0:
            result[symbol] = 0
            continue
        usable = min(per_name, budget_left) - minimum_fee_cents
        unit_cost = price * lot_size // 10
        quantity = max(0, usable // max(1, unit_cost) * lot_size)
        while quantity and price * quantity // 10 + minimum_fee_cents > budget_left:
            quantity -= lot_size
        result[symbol] = quantity
        budget_left -= price * quantity // 10 + (minimum_fee_cents if quantity else 0)
    return result


def strategy_fingerprint() -> str:
    return STRATEGY_VERSION + '|factors=' + ','.join(FACTORS) + '|equal-z|event90-80'
