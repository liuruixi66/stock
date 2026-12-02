"""固定方向的50个候选因子；输入为prepare_panel的全历史数据字典。

compute_raw只返回原始公式值；主驱动负责direction、共同池过滤及截面标准化。
所有指标可用当日收盘信息，开盘执行必须由主驱动滞后一日。
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Any, Mapping

import numpy as np
import pandas as pd

EPS = 1e-15


def catalog() -> list[dict[str, Any]]:
    """返回独立、可JSON序列化、顺序及方向固定的候选清单。"""
    specs: list[dict[str, Any]] = []

    def add(family: str, name: str, window: int, formula: str,
            direction: int, fields: list[str], lookback: int | None = None,
            **params: Any) -> None:
        specs.append({
            "id": f"{family}_{window}" if window else family,
            "key": f"{family}_{window}" if window else family,
            "name": name, "family": family, "window": window,
            "formula": formula, "direction": direction,
            "direction_label": "原始值越大越优" if direction == 1 else "原始值越小越优",
            "lookback": window if lookback is None else lookback,
            "min_periods": window if window else 1,
            "fields": fields,
            "params": params,
            "timing": "T日收盘可得；交易由主驱动滞后到T+1",
        })

    for w in (1, 5, 10, 20, 60):
        add("reversal", f"{w}日价格反转", w, f"P.shift({w}) / P - 1", 1,
            ["adj_close"], lookback=w + 1)
    for w in (63, 126, 252):
        add("momentum_skip21", f"跳过21日的{w}日动量", w,
            f"P.shift(21) / P.shift({w}) - 1", 1,
            ["adj_close"], lookback=w + 1, skip=21)
    for w in (10, 20, 60, 120):
        add("volatility", f"{w}日低波动", w, f"std(R, {w}, ddof=0)", -1, ["ret"])
    for w in (20, 60):
        add("downside_volatility", f"{w}日低下行波动", w,
            f"sqrt(mean(min(R, 0)^2, {w}))", -1, ["ret"])
    for w in (20, 60):
        add("skewness", f"{w}日低收益偏度", w,
            f"pandas_unbiased_skew(R, {w})", -1, ["ret"])
    add("kurtosis", "60日低超额峰度", 60,
        "pandas_unbiased_excess_kurtosis(R, 60)", -1, ["ret"])
    for w in (5, 20, 60):
        add("amihud", f"{w}日Amihud非流动性", w,
            f"mean(abs(R) / A, {w})", 1, ["ret", "amount"])
    for short, long in ((5, 20), (20, 60), (20, 120)):
        add("amount_contraction", f"{short}/{long}日成交额收缩", long,
            f"mean(A, {short}) / mean(A, {long})", -1, ["amount"], short=short)
    for w in (20, 60):
        add("amount_volatility", f"{w}日低成交额变异系数", w,
            f"std(A, {w}, ddof=0) / mean(A, {w})", -1, ["amount"])
    for w in (20, 60):
        add("price_amount_correlation", f"{w}日低收益成交额相关", w,
            f"corr(R, log(A), {w})", -1, ["ret", "amount"])
    for w in (20, 60, 120):
        add("ma_distance", f"{w}日均线距离反转", w,
            f"P / mean(P, {w}) - 1", -1, ["adj_close"])
    add("distance_high", "距252日收盘高点", 252,
        "P / max(P, 252) - 1", 1, ["adj_close"])
    for w in (20, 60):
        add("range_position", f"{w}日低区间位置", w,
            f"(P - min(low * adj_factor, {w})) / "
            f"(max(high * adj_factor, {w}) - min(low * adj_factor, {w}))",
            -1, ["adj_close", "high", "low", "adj_factor"])
    for w in (5, 20):
        add("intraday_reversal", f"{w}日日内反转", w,
            f"mean(close / open - 1, {w})", -1, ["close", "open"])
    for w in (5, 20):
        add("overnight_reversal", f"{w}日隔夜反转", w,
            f"mean(open / pre_close - 1, {w})", -1, ["open", "pre_close"])
    for w in (20, 60):
        add("amplitude", f"{w}日低日内振幅", w,
            f"mean((high - low) / pre_close, {w})", -1,
            ["high", "low", "pre_close"])
    for w in (60, 120):
        add("beta", f"{w}日低市场Beta", w,
            f"cov(R, M, {w}, ddof=0) / var(M, {w}, ddof=0)", -1, ["ret", "pool"])
    for w in (60, 120):
        add("residual_volatility", f"{w}日低市场残差波动", w,
            f"sqrt(max(var(R, {w}) - cov(R, M, {w})^2 / var(M, {w}), 0))",
            -1, ["ret", "pool"])
    add("bp", "账面市值比BP", 0, "1 / pb, pb > 0", 1, ["pb"], lookback=1)
    for w in (20, 60):
        add("bp_change", f"{w}日BP变化", w, f"BP - BP.shift({w})", 1,
            ["pb"], lookback=w + 1)
    for w in (20, 60):
        add("volatility_adjusted_reversal", f"{w}日波动调整反转", w,
            f"(P.shift({w}) / P - 1) / std(R, {w}, ddof=0)", 1,
            ["adj_close", "ret"], lookback=w + 1)
    for w in (20, 60):
        add("amount_trend", f"{w}日成交额趋势", w,
            f"OLS_slope(A, x=0..{w - 1}) / mean(A, {w})", 1, ["amount"])
    assert len(specs) == 50 and len({s["id"] for s in specs}) == 50
    return specs


def _safe_div(numerator: Any, denominator: Any) -> Any:
    return numerator / denominator.where(denominator.abs() > EPS)


def _frame(data: Mapping[str, Any], field: str, *, positive: bool = False) -> pd.DataFrame:
    value = data[field].replace([np.inf, -np.inf], np.nan)
    return value.where(value > 0) if positive else value


def market_return(data: Mapping[str, Any]) -> pd.Series:
    """T日市场收益使用T-1共同池；池内缺失收益按零且保留其分母权重。"""
    returns = _frame(data, "ret")
    pool = data["pool"].reindex_like(returns).fillna(False).astype(bool)
    previous = pool.shift(1, fill_value=False)
    count = previous.sum(axis=1).astype(float)
    return _safe_div(returns.fillna(0.0).where(previous).sum(axis=1), count)


def compute_raw(data: Mapping[str, Any], spec: Mapping[str, Any] | str) -> pd.DataFrame:
    """按固定清单计算原始公式；方向只作元数据，调用者仅应用一次。"""
    spec_id = spec if isinstance(spec, str) else spec["id"]
    canonical = next((s for s in catalog() if s["id"] == spec_id), None)
    if canonical is None:
        raise ValueError(f"未知候选因子: {spec_id}")
    if not isinstance(spec, str) and dict(spec) != canonical:
        raise ValueError("因子元数据必须等于catalog固定定义，禁止动态翻转方向或改窗口")
    family, w = canonical["family"], canonical["window"]
    missing = set(canonical["fields"]) - set(data)
    if missing:
        raise ValueError(f"因子{spec_id}缺少字段: {sorted(missing)}")
    p = _frame(data, "adj_close", positive=True) if "adj_close" in canonical["fields"] else None
    r = _frame(data, "ret") if "ret" in canonical["fields"] else None
    a = _frame(data, "amount", positive=True) if "amount" in canonical["fields"] else None
    if family == "reversal":
        value = _safe_div(p.shift(w), p) - 1.0
    elif family == "momentum_skip21":
        value = _safe_div(p.shift(21), p.shift(w)) - 1.0
    elif family == "volatility":
        value = r.rolling(w, min_periods=w).std(ddof=0)
    elif family == "downside_volatility":
        value = r.clip(upper=0).pow(2).rolling(w, min_periods=w).mean().pow(.5)
    elif family in ("skewness", "kurtosis"):
        rolling = r.rolling(w, min_periods=w)
        value = rolling.skew() if family == "skewness" else rolling.kurt()
        value = value.where(rolling.std(ddof=0) > EPS)
    elif family == "amihud":
        value = _safe_div(r.abs(), a).rolling(w, min_periods=w).mean()
    elif family == "amount_contraction":
        short = canonical["params"]["short"]
        value = _safe_div(a.rolling(short, min_periods=short).mean(),
                          a.rolling(w, min_periods=w).mean())
    elif family == "amount_volatility":
        rolling = a.rolling(w, min_periods=w)
        value = _safe_div(rolling.std(ddof=0), rolling.mean())
    elif family == "price_amount_correlation":
        log_a = np.log(a)
        covariance = r.rolling(w, min_periods=w).cov(log_a, ddof=0)
        scale = r.rolling(w, min_periods=w).std(ddof=0) * log_a.rolling(w, min_periods=w).std(ddof=0)
        value = _safe_div(covariance, scale).clip(-1.0, 1.0)
    elif family == "ma_distance":
        value = _safe_div(p, p.rolling(w, min_periods=w).mean()) - 1.0
    elif family == "distance_high":
        value = _safe_div(p, p.rolling(w, min_periods=w).max()) - 1.0
    elif family == "range_position":
        adjustment = _frame(data, "adj_factor", positive=True)
        low = (_frame(data, "low", positive=True) * adjustment).rolling(w, min_periods=w).min()
        high = (_frame(data, "high", positive=True) * adjustment).rolling(w, min_periods=w).max()
        value = _safe_div(p - low, (high - low).where(high > low))
    elif family in ("intraday_reversal", "overnight_reversal"):
        numerator, denominator = (("close", "open") if family == "intraday_reversal"
                                  else ("open", "pre_close"))
        daily = _safe_div(_frame(data, numerator, positive=True),
                          _frame(data, denominator, positive=True)) - 1.0
        value = daily.rolling(w, min_periods=w).mean()
    elif family == "amplitude":
        high, low = _frame(data, "high", positive=True), _frame(data, "low", positive=True)
        daily = _safe_div((high - low).where(high >= low), _frame(data, "pre_close", positive=True))
        value = daily.rolling(w, min_periods=w).mean()
    elif family in ("beta", "residual_volatility"):
        market = market_return(data)
        variance = market.rolling(w, min_periods=w).var(ddof=0)
        covariance = r.rolling(w, min_periods=w).cov(market, ddof=0)
        beta = covariance.div(variance.where(variance > EPS), axis=0)
        if family == "beta":
            value = beta
        else:
            # 完整窗口、含截距OLS残差的总体标准差；消除舍入导致的微小负数。
            value = (r.rolling(w, min_periods=w).var(ddof=0) - beta * covariance).clip(lower=0).pow(.5)
    elif family in ("bp", "bp_change"):
        pb = _frame(data, "pb", positive=True)
        bp = _safe_div(pd.DataFrame(1.0, index=pb.index, columns=pb.columns), pb)
        value = bp if family == "bp" else bp - bp.shift(w)
    elif family == "volatility_adjusted_reversal":
        value = _safe_div(_safe_div(p.shift(w), p) - 1.0,
                          r.rolling(w, min_periods=w).std(ddof=0))
    elif family == "amount_trend":
        # 时间平移不改变OLS斜率，向量化协方差避免对每个窗口调用Python。
        time = pd.Series(np.arange(len(a), dtype=float), index=a.index)
        slope = a.rolling(w, min_periods=w).cov(time, ddof=0) / ((w * w - 1.0) / 12.0)
        value = _safe_div(slope, a.rolling(w, min_periods=w).mean())
    else:
        raise AssertionError(f"清单存在未实现family: {family}")
    return value.replace([np.inf, -np.inf], np.nan)


def test_synthetic() -> dict[str, Any]:
    """合成序列仅用于实现验证，不是行情数据或因子绩效。"""
    rng = np.random.default_rng(20261125)
    dates = pd.bdate_range("2020-01-01", periods=420)
    columns = pd.Index(["测试甲", "测试乙", "测试丙", "测试丁", "测试戊"])
    market = rng.normal(.0003, .012, (len(dates), 1))
    returns = market * np.array([.5, .8, 1.0, 1.3, 1.6]) + rng.normal(0, .008, (len(dates), len(columns)))
    prices = pd.DataFrame(20 * np.cumprod(1 + returns, axis=0), index=dates, columns=columns)
    adjustment = pd.DataFrame(1.0, index=dates, columns=columns)
    adjustment.iloc[170:, 0] = 2.0
    close = prices / adjustment
    pre_close = prices.shift(1) / adjustment
    opening = pre_close * (1 + rng.normal(0, .003, prices.shape))
    opening.iloc[0] = close.iloc[0]
    pre_close.iloc[0] = close.iloc[0]
    data = {
        "adj_close": prices, "adj_factor": adjustment, "close": close,
        "pre_close": pre_close, "open": opening,
        "high": np.maximum(close, opening) * 1.006,
        "low": np.minimum(close, opening) * .994,
        "ret": prices.pct_change(fill_method=None),
        "amount": pd.DataFrame(rng.lognormal(18, .4, prices.shape), index=dates, columns=columns),
        "pb": pd.DataFrame(rng.uniform(.5, 4, prices.shape), index=dates, columns=columns),
        "pool": pd.DataFrame(rng.random(prices.shape) > .15, index=dates, columns=columns),
    }
    # 多处缺失及非正分母覆盖，禁止由pct_change默认前填构造收益。
    for field in ("adj_close", "amount", "open", "pb"):
        data[field].iloc[210, 1] = np.nan
    data["amount"].iloc[250, 2] = 0.0
    data["pb"].iloc[260, 3] = -1.0
    data["open"].iloc[270, 4] = 0.0
    data["ret"] = data["adj_close"].pct_change(fill_method=None)
    definitions = catalog()
    json.dumps(definitions, ensure_ascii=False, allow_nan=False)
    baseline = {s["id"]: compute_raw(data, s) for s in definitions}
    for s in definitions:
        value = baseline[s["id"]]
        assert value.index.equals(dates) and value.columns.equals(columns)
        assert not np.isinf(value.to_numpy()).any(), s["id"]
        assert value.iloc[:s["lookback"] - 1].isna().all().all(), s["id"]
        assert value.iloc[300:].notna().any().any(), s["id"]
        pd.testing.assert_frame_equal(value, compute_raw(data, s["id"]))
    for cutoff in (140, 320):
        changed = {key: value.copy(deep=True) for key, value in data.items()}
        for key, value in changed.items():
            if key == "pool":
                value.iloc[cutoff:] = ~value.iloc[cutoff:]
            else:
                value.iloc[cutoff:] = value.iloc[cutoff:] * 7.0 + 3.0
        changed["ret"] = changed["adj_close"].pct_change(fill_method=None)
        prefix = {key: value.iloc[:cutoff].copy() for key, value in data.items()}
        for s in definitions:
            expected = baseline[s["id"]].iloc[:cutoff]
            pd.testing.assert_frame_equal(expected, compute_raw(changed, s).iloc[:cutoff])
            pd.testing.assert_frame_equal(expected, compute_raw(prefix, s))
        pd.testing.assert_series_equal(market_return(data).iloc[:cutoff], market_return(changed).iloc[:cutoff])
    tiny_index = pd.RangeIndex(4)
    tiny = {
        "ret": pd.DataFrame([[.01, .10], [.02, .20], [np.nan, .30], [.04, .40]], index=tiny_index),
        "pool": pd.DataFrame([[True, False], [True, True], [False, True], [True, False]], index=tiny_index),
    }
    expected_market = pd.Series([np.nan, .02, .15, .40], index=tiny_index)
    pd.testing.assert_series_equal(market_return(tiny), expected_market)
    today_changed = {k: v.copy() for k, v in tiny.items()}
    today_changed["pool"].iloc[2] = [True, False]
    assert market_return(today_changed).iloc[2] == market_return(tiny).iloc[2]
    assert market_return(today_changed).iloc[3] == .04
    # 市场单因子精确OLS：beta为已知载荷，含截距残差波动为零。
    m = pd.Series(rng.normal(0, .01, len(dates)), index=dates)
    exact_r = pd.DataFrame({"甲": .001 + .5 * m, "乙": -.001 + 1.5 * m})
    exact_data = {"ret": exact_r, "pool": pd.DataFrame(True, index=dates, columns=exact_r.columns)}
    for w in (60, 120):
        observed_beta = compute_raw(exact_data, f"beta_{w}")
        np.testing.assert_allclose(observed_beta.iloc[w:].to_numpy(), np.tile([.5, 1.5], (len(dates) - w, 1)), atol=1e-10)
        residual = compute_raw(exact_data, f"residual_volatility_{w}")
        assert residual.iloc[w:].max().max() < 1e-8
    for w in (20, 60):
        x = np.arange(w, dtype=float) - (w - 1.0) / 2.0
        sample = data["amount"].iloc[-w:, 0].to_numpy()
        expected_trend = np.dot(sample, x) / np.dot(x, x) / sample.mean()
        np.testing.assert_allclose(baseline[f"amount_trend_{w}"].iloc[-1, 0], expected_trend, atol=1e-12)
    original_reversal = data["adj_close"].shift(20) / data["adj_close"] - 1.0
    pd.testing.assert_frame_equal(baseline["reversal_20"], original_reversal)
    for family, numerator, denominator in (("intraday_reversal", "close", "open"),
                                             ("overnight_reversal", "open", "pre_close")):
        expected = (_safe_div(_frame(data, numerator, positive=True),
                               _frame(data, denominator, positive=True)) - 1.0).rolling(5, min_periods=5).mean()
        pd.testing.assert_frame_equal(baseline[f"{family}_5"], expected)
    assert baseline["amihud_5"].iloc[250, 2] != baseline["amihud_5"].iloc[250, 2]
    assert pd.isna(baseline["bp"].iloc[260, 3])
    try:
        compute_raw(data, {**definitions[0], "direction": -1})
    except ValueError:
        pass
    else:
        raise AssertionError("禁止接受事后翻转方向")
    return {"status": "passed", "factor_count": len(definitions),
            "families": dict(Counter(s["family"] for s in definitions)),
            "prefix_cutoffs": [140, 320], "market_previous_pool": "passed",
            "known_beta_and_residual": "passed", "raw_direction_applied": False}


if __name__ == "__main__":
    print(json.dumps(test_synthetic(), ensure_ascii=False, indent=2, allow_nan=False))
