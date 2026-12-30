#!/usr/bin/env python3
"""组合实验独立执行引擎；源自冻结引擎，增加历史资格退出及执行日状态防护。"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

DEFAULT_PANEL = "/workspace/stock_panel/a_share_panel.parquet"
INITIAL_CASH = 1_000_000.0
COMMISSION_RATE = 0.00015
MIN_COMMISSION = 5.0
SLIPPAGE = 0.001
PARTICIPATION = 0.01
LOT_SIZE = 100
MAX_WEIGHT = 0.02
STRATEGIES = ("reversal_daily", "reversal_event", "composite_event", "neutral_event",
              "neutral_lowvol_entry", "neutral_innovation")


def normalize_dates(values: pd.Series) -> pd.Series:
    text = values.astype(str).str.replace(r"\.0$", "", regex=True)
    return pd.to_datetime(text, errors="raise").dt.strftime("%Y%m%d")


def robust_z(values: pd.Series) -> pd.Series:
    s = values.astype("float64").replace([np.inf, -np.inf], np.nan)
    finite = s.dropna()
    if finite.empty:
        return s
    med = finite.median()
    mad = (finite - med).abs().median()
    if mad > 0:
        # Normal-consistent scaled MAD, frozen before evaluation.
        s = s.clip(med - 3.0 * 1.4826 * mad, med + 3.0 * 1.4826 * mad)
    sd = s.std(ddof=0)
    if not np.isfinite(sd) or sd <= 1e-15:
        return (s * 0.0).astype("float64")
    return (s - s.mean()) / sd


def load_industries(path: str | None, dates: pd.Index, symbols: pd.Index) -> tuple[pd.DataFrame | None, str]:
    if not path:
        return None, "missing: 行业相关策略blocked"
    raw = pd.read_csv(path, dtype={"ts_code": str, "industry": str})
    if not {"ts_code", "industry"}.issubset(raw.columns):
        raise ValueError("industry CSV必须含ts_code,industry，可选effective_date")
    raw = raw.dropna(subset=["ts_code", "industry"])
    if "effective_date" not in raw:
        if raw.ts_code.duplicated().any():
            raise ValueError("静态行业CSV每只股票必须只有一行")
        row = raw.set_index("ts_code").industry.reindex(symbols).to_numpy()
        return pd.DataFrame(np.tile(row, (len(dates), 1)), index=dates, columns=symbols), "static non-PIT: 静态标签可能含前视偏差"
    raw["effective_date"] = normalize_dates(raw.effective_date)
    if raw.duplicated(["ts_code", "effective_date"]).any():
        raise ValueError("行业CSV中ts_code,effective_date必须唯一")
    changes = raw.pivot(index="effective_date", columns="ts_code", values="industry")
    all_dates = changes.index.union(dates).sort_values()
    # 对每只股票只使用截至当日已生效标签，不向前填入首次行业分类。
    industry = changes.reindex(all_dates).ffill().reindex(index=dates, columns=symbols)
    return industry, "effective_date as-of: 仅按提供的生效日匹配；无法验证源数据是否真实PIT"


def load_execution_tables(database: str | None, dates: pd.Index, symbols: pd.Index) -> dict[str, Any]:
    empty = {"up_limit": None, "down_limit": None, "suspended": None, "availability": "not_loaded"}
    if not database:
        return empty
    db_uri = f"file:{Path(database).as_posix()}?mode=ro"
    with sqlite3.connect(db_uri, uri=True) as conn:
        tables = set(pd.read_sql_query("SELECT name FROM sqlite_master WHERE type='table'", conn).name)
        pieces = []
        if "ts_stk_limit" in tables:
            limits = pd.read_sql_query(
                "SELECT ts_code, trade_date, up_limit, down_limit FROM ts_stk_limit WHERE trade_date BETWEEN ? AND ?",
                conn, params=(str(dates[0]), str(dates[-1])))
            if not limits.empty:
                limits["trade_date"] = normalize_dates(limits.trade_date)
                pieces.append(limits)
        if "ts_suspend_d" in tables:
            suspended = pd.read_sql_query(
                "SELECT DISTINCT ts_code, trade_date FROM ts_suspend_d WHERE trade_date BETWEEN ? AND ? AND suspend_type='S'",
                conn, params=(str(dates[0]), str(dates[-1])))
            if not suspended.empty:
                suspended["trade_date"] = normalize_dates(suspended.trade_date)
                suspended["suspended"] = True
        else:
            suspended = pd.DataFrame(columns=["ts_code", "trade_date", "suspended"])
    if pieces:
        limits = pd.concat(pieces, ignore_index=True).drop_duplicates(["trade_date", "ts_code"])
        up = limits.pivot(index="trade_date", columns="ts_code", values="up_limit").reindex(index=dates, columns=symbols)
        down = limits.pivot(index="trade_date", columns="ts_code", values="down_limit").reindex(index=dates, columns=symbols)
    else:
        up = down = None
    suspended_values = np.zeros((len(dates), len(symbols)), dtype=bool)
    if not suspended.empty:
        known = suspended[suspended.ts_code.isin(symbols) & suspended.trade_date.isin(dates)]
        row_idx = dates.get_indexer(known.trade_date)
        col_idx = symbols.get_indexer(known.ts_code)
        suspended_values[row_idx, col_idx] = True
    suspended_frame = pd.DataFrame(suspended_values, index=dates, columns=symbols)
    return {"up_limit": up, "down_limit": down, "suspended": suspended_frame,
            "availability": {"limit_rows": 0 if not pieces else len(limits), "suspend_rows": len(suspended),
                             "limits_loaded": up is not None, "suspensions_loaded": not suspended.empty}}


def prepare_panel(panel: pd.DataFrame, start: str | None = None, end: str | None = None,
                  industry_csv: str | None = None, database: str | None = None,
                  exclude_special_lots: bool = True) -> dict[str, Any]:
    required = {"ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
                "amount", "adj_factor", "adj_close", "pb"}
    missing = required - set(panel.columns)
    if missing:
        raise ValueError(f"面板缺少字段: {sorted(missing)}")
    p = panel[list(required)].copy()
    p["ts_code"] = p.ts_code.astype(str)
    p["trade_date"] = normalize_dates(p.trade_date)
    start = pd.Timestamp(start).strftime("%Y%m%d") if start else None
    end = pd.Timestamp(end).strftime("%Y%m%d") if end else None
    if end:
        p = p[p.trade_date <= end]
    if p.duplicated(["trade_date", "ts_code"]).any():
        raise ValueError("面板存在重复trade_date,ts_code；须先明确数据版本，不能静默去重")
    p = p.sort_values(["trade_date", "ts_code"])
    dates = pd.Index(sorted(p.trade_date.unique()), name="trade_date")
    if dates.empty:
        raise ValueError("面板没有所选结束日期之前的数据")
    all_symbols = pd.Index(sorted(p.ts_code.unique()), name="ts_code")
    special = all_symbols.to_series().str.match(r"^(688|689|8|92)")
    excluded_symbols = all_symbols[special] if exclude_special_lots else pd.Index([])
    symbols = all_symbols[~special] if exclude_special_lots else all_symbols
    p = p[p.ts_code.isin(symbols)]
    output_mask = np.asarray(dates >= start if start else np.ones(len(dates), dtype=bool))
    if not output_mask.any():
        raise ValueError("所选回测区间没有数据")
    data: dict[str, Any] = {"dates": dates, "symbols": symbols, "output_mask": output_mask}
    for field in sorted(required - {"ts_code", "trade_date"}):
        frame = p.pivot(index="trade_date", columns="ts_code", values=field).reindex(index=dates, columns=symbols)
        data[field] = frame.astype("float64").replace([np.inf, -np.inf], np.nan)
    data["amount"] *= 1000.0
    price = data["adj_close"].where(data["adj_close"] > 0)
    ret = price.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan)
    reversal = (price.shift(20) / price - 1.0).replace([np.inf, -np.inf], np.nan)
    bp = (1.0 / data["pb"]).where(data["pb"] > 0)
    amihud = (ret.abs() / data["amount"].where(data["amount"] > 0)).rolling(20, min_periods=20).mean()
    listing_age = price.notna().cumsum()
    amount20 = data["amount"].rolling(20, min_periods=20).mean()
    pool = ((listing_age >= 120) & (amount20 >= 20_000_000.0)
            & reversal.notna() & bp.notna() & amihud.notna())
    industry, industry_note = load_industries(industry_csv, dates, symbols)
    raw_eligible_pool = pool.copy()
    if industry is not None:
        pool &= industry.notna()
    data.update(pool=pool, raw_eligible_pool=raw_eligible_pool, industry=industry, industry_note=industry_note,
                excluded_special_symbols=excluded_symbols,
                special_lot_rule="排除688/689/8/92前缀；保留沪深主板及创业板，买入与部分卖出统一按100股整手近似，完整退出可卖残股")
    data.update(load_execution_tables(database, dates, symbols))
    vol20 = ret.rolling(20, min_periods=20).std(ddof=0)
    innovation_raw = reversal / vol20.where(vol20 > 1e-15)
    innovation_raw = innovation_raw.replace([np.inf, -np.inf], np.nan)
    raw_factors = {"reversal": reversal.where(pool), "bp": bp.where(pool),
                   "amihud": amihud.where(pool), "innovation_reversal": innovation_raw.where(pool)}
    z = {k: v.apply(robust_z, axis=1) for k, v in raw_factors.items()}
    data["reversal"] = z["reversal"]
    data["bp_z"], data["amihud_z"] = z["bp"], z["amihud"]
    data["adj_open"] = data["open"] * data["adj_factor"]
    data["industry_pool"] = pool.copy()
    # Amihud方向预先固定为正：较高非流动性溢价；不根据已见收益翻转方向。
    data["composite"] = ((z["reversal"] + z["bp"] + z["amihud"]) / 3.0).apply(robust_z, axis=1)
    data["innovation"] = ((z["innovation_reversal"] + z["bp"] + z["amihud"]) / 3.0).apply(robust_z, axis=1)
    if industry is not None:
        neutral_parts = {k: pd.DataFrame(np.nan, index=dates, columns=symbols) for k in raw_factors}
        for i in range(len(dates)):
            groups = industry.iloc[i]
            for k, frame in raw_factors.items():
                neutral_parts[k].iloc[i] = frame.iloc[i].groupby(groups).transform(robust_z)
        data["neutral"] = ((neutral_parts["reversal"] + neutral_parts["bp"] + neutral_parts["amihud"]) / 3.0).apply(robust_z, axis=1)
        data["neutral_innovation"] = ((neutral_parts["innovation_reversal"] + neutral_parts["bp"] + neutral_parts["amihud"]) / 3.0).apply(robust_z, axis=1)
    # 市场收益取截至昨日已合格共同池；当日缺价的收益按零处理，不据未来收益调整分母。
    previous_pool = pool.shift(1, fill_value=False)
    market_return = ret.fillna(0.0).where(previous_pool).sum(axis=1).div(previous_pool.sum(axis=1).replace(0, np.nan))
    market_vol = market_return.rolling(20, min_periods=20).std(ddof=0)
    threshold = market_vol.shift(1).rolling(252, min_periods=126).quantile(.60)
    data["lowvol"] = (market_vol <= threshold).fillna(False)
    data["market_vol"] = market_vol
    data["vol_threshold"] = threshold
    data["ret"] = ret
    data["raw_reversal"] = reversal
    return data


def target_weights(chosen: set[int], eligible: np.ndarray, industry: np.ndarray | None,
                   neutral: bool) -> dict[int, float]:
    if not chosen:
        return {}
    if not neutral:
        return {j: min(MAX_WEIGHT, 1.0 / len(chosen)) for j in chosen}
    valid_inds = pd.Series(industry[eligible]).dropna()
    budgets = valid_inds.value_counts(normalize=True)
    counts = pd.Series([industry[j] for j in chosen]).value_counts()
    return {j: min(MAX_WEIGHT, float(budgets.get(industry[j], 0.0)) / max(1, counts.get(industry[j], 0))) for j in chosen}


def choose_targets(scores: np.ndarray, eligible: np.ndarray, old: set[int], top_n: int,
                   event: bool) -> tuple[set[int], list[tuple[int, int]]]:
    valid = np.flatnonzero(eligible & np.isfinite(scores))
    retained = {j for j in old if eligible[j]}
    if not len(valid):
        return (retained, []) if event else (set(), [])
    # 稳定排序用股票代码列顺序打破平局；分位采用平均名次避免平局被虚构成强信号。
    ordered = valid[np.argsort(-scores[valid], kind="stable")]
    if not event:
        return set(ordered[:top_n].tolist()), []
    ranks = np.full(len(scores), np.nan)
    ranks[valid] = pd.Series(scores[valid]).rank(pct=True).to_numpy()
    strong = [int(j) for j in ordered if j not in old and ranks[j] >= .90]
    weak = sorted((j for j in old if np.isfinite(ranks[j]) and ranks[j] < .80), key=lambda j: (scores[j], j))
    chosen = retained
    pairs: list[tuple[int, int]] = []
    # 不足目标数时只以强信号补位；20%上限仅约束旧仓替换。
    while strong and len(chosen) < top_n:
        chosen.add(strong.pop(0))
    limit = max(1, int(np.floor(top_n * .20)))
    sd = float(np.std(scores[valid]))
    for new in strong:
        if not weak or len(pairs) >= limit:
            break
        old_j = weak[0]
        if scores[new] - scores[old_j] < .5 * sd:
            continue
        weak.pop(0)
        chosen.remove(old_j)
        chosen.add(new)
        pairs.append((old_j, new))
    return chosen, pairs


def commission(notional: float) -> float:
    return max(MIN_COMMISSION, notional * COMMISSION_RATE) if notional > 0 else 0.0


def metric_summary(nav: pd.Series, initial: float) -> dict[str, Any]:
    x = nav.to_numpy(dtype="float64")
    if not len(x):
        return {}
    preceding = np.r_[initial, x[:-1]]
    r = np.divide(x, preceding, out=np.ones_like(x), where=preceding > 0) - 1.0
    total = float(x[-1] / initial - 1.0)
    annual = float((x[-1] / initial) ** (252.0 / len(x)) - 1.0) if x[-1] > 0 else -1.0
    vol = float(np.std(r, ddof=1) * np.sqrt(252)) if len(x) > 1 else 0.0
    peak = np.maximum.accumulate(np.r_[initial, x])[1:]
    return {"observations": len(x), "total_return": total, "annual_return": annual,
            "annual_volatility": vol, "sharpe_zero_rf": float(np.mean(r) / np.std(r, ddof=1) * np.sqrt(252)) if vol > 0 else None,
            "max_drawdown": float(np.min(x / peak - 1.0)), "win_rate": float(np.mean(r > 0)),
            "final_nav": float(x[-1]), "final_unit_nav": float(x[-1] / initial)}


def period_diagnostics(frame: pd.DataFrame, initial: float) -> tuple[dict[str, Any], dict[str, Any]]:
    annual, periods = {}, {}
    for year in sorted(frame.date.str[:4].unique()):
        mask = frame.date.str[:4] == year
        locs = np.flatnonzero(mask.to_numpy())
        base = initial if locs[0] == 0 else float(frame.nav.iloc[locs[0] - 1])
        yearly = frame.loc[mask]
        annual[year] = metric_summary(yearly.nav, base)
        for field in ("commission", "sell_tax", "slippage_cost", "buy_notional", "sell_notional", "orders", "turnover"):
            if field in yearly:
                annual[year][field + "_sum"] = float(yearly[field].sum())
        for field in ("exposure", "holdings", "industry_active_l1", "industry_coverage"):
            if field in yearly:
                annual[year][field + "_mean"] = float(yearly[field].mean())
    for label, lo, hi in (("2016-2020", "20160101", "20201231"), ("2021-2023", "20210101", "20231231"), ("2024+", "20240101", "99991231")):
        mask = frame.date.between(lo, hi)
        locs = np.flatnonzero(mask.to_numpy())
        if len(locs):
            base = initial if locs[0] == 0 else float(frame.nav.iloc[locs[0] - 1])
            periods[label] = metric_summary(frame.loc[mask, "nav"], base)
        else:
            periods[label] = {"status": "no_observations"}
    return annual, periods


def benchmark(data: dict[str, Any], initial_cash: float) -> tuple[dict[str, Any], pd.DataFrame]:
    nav = float(initial_cash)
    rows = []
    # 理想化的收盘到收盘全池等权参考；仅用T-1池，缺行情按零收益，不变更分母。
    for i in np.flatnonzero(data["output_mask"]):
        prior = data["pool"].iloc[i - 1].to_numpy() if i else np.zeros(len(data["symbols"]), dtype=bool)
        n = int(prior.sum())
        returns = data["ret"].iloc[i].to_numpy()
        r = float(np.nan_to_num(returns[prior], nan=0.0).sum() / n) if n else 0.0
        nav *= 1.0 + r
        rows.append({"date": data["dates"][i], "nav": nav, "unit_nav": nav / initial_cash,
                     "cash": None, "holdings": n, "turnover": None, "commission": 0.0,
                     "sell_tax": 0.0, "slippage_cost": 0.0, "stale_holdings": int((~np.isfinite(returns[prior])).sum())})
    frame = pd.DataFrame(rows)
    annual, periods = period_diagnostics(frame, initial_cash)
    return {"status": "ok", "gross": True, "tradable": False,
            "description": "T-1完整共同池每日全池等权收盘到收盘参考，理想化gross，缺价零收益；不是可交易开盘执行策略",
            "metrics": metric_summary(frame.nav, initial_cash), "annual": annual, "period_diagnostics": periods,
            "costs": {"commission": 0.0, "sell_tax": 0.0, "slippage_cost": 0.0}, "turnover": None}, frame


def risk_budget(config: dict[str, Any], previous_nav: float, market_vol: float,
                trend_on: bool, state: dict[str, Any]) -> tuple[float, dict[str, Any]]:
    """仅接收前收盘信息；冷却满期允许回到0.4阶梯，回撤修复后重新武装。"""
    state = dict(state)
    state["high_water"] = max(float(state.get("high_water", previous_nav)), previous_nav)
    drawdown = max(0.0, 1.0 - previous_nav / state["high_water"])
    mode = config.get("mode", "dynamic")
    if mode == "fixed":
        budget = float(config.get("fixed_budget", .5))
        return budget, {**state, "drawdown": drawdown, "cooldown_remaining": 0,
                        "vol_multiplier": 1.0, "trend_multiplier": 1.0, "drawdown_multiplier": 1.0}
    if mode != "dynamic":
        raise ValueError("risk_config.mode必须为fixed或dynamic")
    remaining = int(state.get("cooldown_remaining", 0))
    armed = bool(state.get("deep_drawdown_armed", True))
    if drawdown < .16 - 1e-12:
        armed = True
    if drawdown >= .16 - 1e-12 and armed and remaining == 0:
        remaining = int(config.get("cooldown_days", 20))
        armed = False
    cooling = remaining > 0
    step = .1 if cooling else (.4 if drawdown >= .12 else (.7 if drawdown >= .08 else 1.0))
    # 缺足够波动/均线观测时不建立风险敞口；零波动对应波动乘数1。
    vol_multiplier = (min(1.0, float(config.get("target_vol", .10)) / (market_vol * np.sqrt(252)))
                      if np.isfinite(market_vol) and market_vol > 0 else
                      (1.0 if np.isfinite(market_vol) and market_vol == 0 else 0.0))
    trend_multiplier = 1.0 if trend_on else float(config.get("trend_floor", .35))
    budget = float(np.clip(vol_multiplier * trend_multiplier * step, 0.0, 1.0))
    return budget, {**state, "drawdown": drawdown, "cooldown_remaining": max(0, remaining - 1),
                    "cooling": cooling, "deep_drawdown_armed": armed,
                    "vol_multiplier": vol_multiplier, "trend_multiplier": trend_multiplier,
                    "drawdown_multiplier": step}


def run_strategy(data: dict[str, Any], name: str, top_n: int = 100, sell_tax: float = .001,
                 initial_cash: float = INITIAL_CASH, signal_key: str | None = None,
                 risk_config: dict[str, Any] | None = None) -> tuple[dict[str, Any], pd.DataFrame]:
    if name not in STRATEGIES:
        raise ValueError(f"未知策略: {name}")
    neutral = name.startswith("neutral")
    if neutral and data["industry"] is None:
        return {"status": "blocked", "reason": "未提供industry CSV，无法执行行业内标准化及行业资金配置"}, pd.DataFrame()
    if signal_key is None:
        signal_key = "reversal" if name.startswith("reversal") else "composite"
        if neutral:
            signal_key = "neutral_innovation" if name == "neutral_innovation" else "neutral"
    if risk_config is not None:
        risk_config = dict(risk_config)
        if not 0 <= float(risk_config.get("fixed_budget", .5)) <= 1:
            raise ValueError("fixed_budget必须在[0,1]")
        if not 0 < float(risk_config.get("rebalance_threshold", .10)) <= 1:
            raise ValueError("rebalance_threshold必须在(0,1]")
        if int(risk_config.get("cooldown_days", 20)) < 1:
            raise ValueError("cooldown_days必须大于0")
    event = name != "reversal_daily"
    lowvol_entry = name in ("neutral_lowvol_entry", "neutral_innovation")
    dates, symbols = data["dates"], data["symbols"]
    n = len(symbols)
    matrices = {k: data[k].to_numpy(dtype="float64") for k in ("open", "high", "low", "close", "pre_close", "amount", "adj_factor")}
    scores = data[signal_key].to_numpy(dtype="float64")
    base_pool = data["pool"].to_numpy(dtype=bool)
    raw_pool = data.get("raw_eligible_pool", data["pool"]).to_numpy(dtype=bool)
    pool = base_pool
    risk_excluded = data["risk_excluded"].to_numpy(dtype=bool) if data.get("risk_excluded") is not None else np.zeros_like(pool)
    name_known = data["name_known"].to_numpy(dtype=bool) if data.get("name_known") is not None else np.ones_like(pool)
    order_rows = []
    industry_matrix = data["industry"].to_numpy() if data["industry"] is not None else None
    limit_up = data["up_limit"].to_numpy(dtype="float64") if data.get("up_limit") is not None else None
    limit_down = data["down_limit"].to_numpy(dtype="float64") if data.get("down_limit") is not None else None
    suspensions = data["suspended"].to_numpy(dtype=bool) if data.get("suspended") is not None else None
    cash = float(initial_cash)
    shares = np.zeros(n, dtype="float64")
    last_price = np.full(n, np.nan, dtype="float64")
    last_adj = np.full(n, np.nan, dtype="float64")
    last_seen = np.full(n, -1, dtype=np.int64)
    totals = {"commission": 0.0, "sell_tax": 0.0, "slippage_cost": 0.0,
              "buy_notional": 0.0, "sell_notional": 0.0, "orders": 0}
    rows, industry_deviations = [], []
    risk_state = {"high_water": float(initial_cash)}
    previous_nav = float(initial_cash)
    last_rebalance_budget = None
    last_cooling = False
    risk_pending = False
    eligibility_exit_pending: set[int] = set()
    for i in range(len(dates)):
        close = matrices["close"][i]
        good_close = np.isfinite(close) & (close > 0)
        if not data["output_mask"][i]:
            last_price[good_close] = close[good_close]
            last_seen[good_close] = i
            continue
        af = matrices["adj_factor"][i]
        valid_af = np.isfinite(af) & (af > 0)
        adjust = (shares > 0) & valid_af & np.isfinite(last_adj) & (last_adj > 0)
        ratio = np.ones(n, dtype="float64")
        ratio[adjust] = af[adjust] / last_adj[adjust]
        shares *= ratio
        # 缺收盘且股数因复权变化时同步调整上次原始估价，避免凭空增加账面权益。
        last_price[adjust] /= ratio[adjust]
        last_adj[valid_af] = af[valid_af]
        op = matrices["open"][i]
        good_open = np.isfinite(op) & (op > 0)
        marks_open = np.where(good_open, op, last_price)
        held = shares > 1e-9
        if np.any(held & ~np.isfinite(marks_open)):
            raise RuntimeError("持仓缺少历史估价，不能静默剔除")
        nav_open = cash + float(np.sum(shares[held] * marks_open[held]))
        day = {"commission": 0.0, "sell_tax": 0.0, "slippage_cost": 0.0,
               "buy_notional": 0.0, "sell_notional": 0.0, "orders": 0}
        active_deviation: dict[str, float] = {}
        forced_exit = set()
        sell_tradable = np.zeros(n, dtype=bool)
        budget, risk_trigger, risk_rebalance = 1.0, False, False
        risk_open_exposure = float(np.sum(shares[held] * marks_open[held]) / nav_open)
        if risk_config is not None:
            vol = float(data["market_vol"].iloc[i - 1]) if i > 0 else np.nan
            trend_value = data["market_trend"].iloc[i - 1] if i > 0 and "market_trend" in data else False
            trend = bool(trend_value) if pd.notna(trend_value) else False
            budget, risk_state = risk_budget(risk_config, previous_nav, vol, trend, risk_state)
            cooling = bool(risk_state.get("cooling", False))
            risk_trigger = (last_rebalance_budget is None or
                            abs(budget - last_rebalance_budget) >= float(risk_config.get("rebalance_threshold", .10)) - 1e-12 or
                            cooling != last_cooling)
            if risk_trigger:
                last_rebalance_budget = budget
            last_cooling = cooling
            risk_rebalance = risk_trigger or risk_pending
        if i > 0:
            old = set(np.flatnonzero(held).tolist())
            eligible = pool[i - 1]
            desired, pairs = choose_targets(scores[i - 1], eligible, old, top_n, event)
            execution_status_ok = name_known[i] & ~risk_excluded[i]
            eligibility_exit_pending &= old
            eligibility_exit_pending |= {j for j in old if not eligible[j] or not execution_status_ok[j]}
            forced_exit = set(eligibility_exit_pending)
            desired -= forced_exit | {j for j in desired if not execution_status_ok[j]}
            weights = target_weights(desired, eligible, industry_matrix[i - 1] if neutral else None, neutral)
            buy_allowed = not lowvol_entry or bool(data["lowvol"].iloc[i - 1])
            # 所有一字日线保守不成交，避免混用10%/20%/ST等涨跌幅阈值。
            h, l = matrices["high"][i], matrices["low"][i]
            one_price = good_open & np.isfinite(h) & np.isfinite(l) & np.isclose(h, l, rtol=1e-10, atol=1e-10)
            amt = matrices["amount"][i]
            suspended_today = suspensions[i] if suspensions is not None else np.zeros(n, dtype=bool)
            has_limits = limit_up is not None and limit_down is not None
            if has_limits:
                up_today, down_today = limit_up[i], limit_down[i]
                buy_locked = one_price & (~np.isfinite(up_today) | (op >= up_today - 0.011))
                sell_locked = one_price & (~np.isfinite(down_today) | (op <= down_today + 0.011))
            else:
                buy_locked = one_price
                sell_locked = one_price
            tradable = good_open & np.isfinite(amt) & (amt > 0) & ~suspended_today
            buy_px, sell_px = op * (1 + SLIPPAGE), op * (1 - SLIPPAGE)
            # Reject a proposed fill outside either known exchange price bound.
            # Do not clip to the limit: clipping would silently reduce assumed costs.
            valid_buy_px = np.ones(n, dtype=bool)
            valid_sell_px = np.ones(n, dtype=bool)
            if has_limits:
                for bound, is_upper in ((up_today, True), (down_today, False)):
                    known = np.isfinite(bound)
                    valid_buy_px &= ~known | ((buy_px <= bound + 1e-9) if is_upper else (buy_px >= bound - 1e-9))
                    valid_sell_px &= ~known | ((sell_px <= bound + 1e-9) if is_upper else (sell_px >= bound - 1e-9))
            buy_tradable = tradable & ~buy_locked & valid_buy_px & execution_status_ok
            sell_tradable = tradable & ~sell_locked & valid_sell_px
            remaining_capacity = np.where(tradable, amt * PARTICIPATION, 0.0)
            daily_targets = {j: np.floor(nav_open * weights.get(j, 0.0) * budget / buy_px[j] / LOT_SIZE) * LOT_SIZE
                             for j in desired if good_open[j]}
            sold_today = set()
            for j in sorted(old):
                if not sell_tradable[j]:
                    continue
                if event and j in desired and not risk_rebalance:
                    continue
                target = 0.0 if j not in desired else daily_targets.get(j, shares[j])
                quantity = np.floor(max(0.0, shares[j] - target) / LOT_SIZE) * LOT_SIZE
                px = sell_px[j]
                if target == 0.0 and shares[j] * px <= remaining_capacity[j]:
                    quantity = shares[j]  # Full exits include the odd-lot total-return proxy.
                else:
                    quantity = min(quantity, np.floor(remaining_capacity[j] / px / LOT_SIZE) * LOT_SIZE)
                # Partial executions retain residual shares; full exits never silently write them off.
                if quantity <= 0:
                    continue
                gross = float(quantity * px)
                fee, tax = commission(gross), gross * sell_tax
                if cash + gross - fee - tax < -1e-8:
                    continue
                cash += gross - fee - tax
                shares[j] -= quantity
                sold_today.add(j)
                remaining_capacity[j] -= gross
                day["sell_notional"] += gross
                day["commission"] += fee
                day["sell_tax"] += tax
                day["slippage_cost"] += float(quantity * op[j] * SLIPPAGE)
                day["orders"] += 1
                order_rows.append({"date": str(dates[i]), "signal_date": str(dates[i - 1]),
                                   "ts_code": str(symbols[j]), "side": "sell", "quantity": float(quantity),
                                   "execution_price": float(px), "gross": gross, "commission": fee,
                                   "sell_tax": tax, "cash_after": float(cash), "shares_after": float(shares[j]),
                                   "forced_eligibility_exit": j in forced_exit})
            # 部分成交或停牌导致旧股尚未退出时，禁止相应替换买入造成持仓数超限。
            blocked_new = {new for old_j, new in pairs if shares[old_j] > 1e-9}
            buy_list = desired - old if event and not risk_rebalance else desired
            held_after_sales = shares > 1e-9
            budget_room = (max(0.0, nav_open * budget - float(np.sum(shares[held_after_sales] * marks_open[held_after_sales])))
                           if risk_config is not None else np.inf)
            industry_room = {}
            if neutral:
                inds_today = industry_matrix[i - 1]
                budgets = pd.Series(inds_today[eligible]).dropna().value_counts(normalize=True)
                for sector, weight in budgets.items():
                    members = (inds_today == sector) & (shares > 1e-9)
                    current_value = float(np.sum(shares[members] * marks_open[members]))
                    industry_room[sector] = max(0.0, nav_open * budget * float(weight) - current_value)
            for j in sorted(buy_list, key=lambda x: (-float(scores[i - 1, x]) if np.isfinite(scores[i - 1, x]) else np.inf, x)):
                if not buy_allowed or j in blocked_new or j in sold_today or not buy_tradable[j]:
                    continue
                if shares[j] <= 1e-9 and int(np.sum(shares > 1e-9)) >= top_n:
                    continue
                px = buy_px[j]
                target = daily_targets.get(j, 0.0)
                quantity = np.floor(max(0.0, target - shares[j]) / LOT_SIZE) * LOT_SIZE
                capacity_lots = np.floor(remaining_capacity[j] / px / LOT_SIZE) * LOT_SIZE
                affordable = np.floor(max(0.0, min(cash - MIN_COMMISSION, cash / (1 + COMMISSION_RATE))) / px / LOT_SIZE) * LOT_SIZE
                sector_lots = np.inf
                if neutral:
                    sector_lots = np.floor(industry_room.get(inds_today[j], 0.0) / px / LOT_SIZE) * LOT_SIZE
                budget_lots = np.inf
                if risk_config is not None:
                    budget_cash = max(0.0, min(budget_room - MIN_COMMISSION, budget_room / (1 + COMMISSION_RATE)))
                    budget_lots = np.floor(budget_cash / px / LOT_SIZE) * LOT_SIZE
                quantity = min(quantity, capacity_lots, affordable, sector_lots, budget_lots)
                if quantity <= 0:
                    continue
                gross = float(quantity * px)
                fee = commission(gross)
                if gross + fee > cash + 1e-8:
                    raise AssertionError("买单超出可用现金")
                cash -= gross + fee
                shares[j] += quantity
                if risk_config is not None:
                    budget_room = max(0.0, budget_room - gross - fee)
                if neutral:
                    industry_room[inds_today[j]] -= gross
                remaining_capacity[j] -= gross
                day["buy_notional"] += gross
                day["commission"] += fee
                day["slippage_cost"] += float(quantity * op[j] * SLIPPAGE)
                day["orders"] += 1
                order_rows.append({"date": str(dates[i]), "signal_date": str(dates[i - 1]),
                                   "ts_code": str(symbols[j]), "side": "buy", "quantity": float(quantity),
                                   "execution_price": float(px), "gross": gross, "commission": fee,
                                   "sell_tax": 0.0, "cash_after": float(cash), "shares_after": float(shares[j]),
                                   "execution_status_known": bool(name_known[i, j]),
                                   "execution_risk_excluded": bool(risk_excluded[i, j])})
                if not np.isfinite(last_price[j]):
                    last_price[j] = op[j]
                if valid_af[j]:
                    last_adj[j] = af[j]
            if risk_config is not None and risk_rebalance:
                risk_pending = False
                for j in old | desired:
                    mark = marks_open[j]
                    if not np.isfinite(mark) or mark <= 0:
                        risk_pending |= bool(shares[j] > 0)
                        continue
                    target = (np.floor(nav_open * weights.get(j, 0.0) * budget / (mark * (1 + SLIPPAGE)) / LOT_SIZE) * LOT_SIZE
                              if j in desired else 0.0)
                    if shares[j] - target >= LOT_SIZE - 1e-8 or (target == 0 and shares[j] > 1e-8):
                        risk_pending = True
                    elif (buy_allowed and target - shares[j] >= LOT_SIZE - 1e-8
                          and budget_room >= mark * LOT_SIZE * (1 + SLIPPAGE) + MIN_COMMISSION
                          and (not neutral or industry_room.get(industry_matrix[i - 1, j], 0.0) >= mark * LOT_SIZE * (1 + SLIPPAGE))):
                        # Retrying also covers participation-limited partial buys and
                        # a retained name sold during this rebalance, without round-tripping.
                        risk_pending = True
        last_price[good_close] = close[good_close]
        last_seen[good_close] = i
        held = shares > 1e-9
        values = np.zeros(n, dtype="float64")
        values[held] = shares[held] * last_price[held]
        nav = cash + float(values.sum())
        if cash < -1e-7 or np.any(shares < -1e-9) or not np.isfinite(nav):
            raise AssertionError("现金、股数或NAV不满足约束")
        if industry_matrix is not None and i > 0:
            inds = pd.Series(industry_matrix[i - 1]).fillna("UNKNOWN")
            actual = pd.Series(values / nav).groupby(inds).sum()
            industry_eligible = base_pool[i - 1] & pd.notna(industry_matrix[i - 1])
            raw_eligible = raw_pool[i - 1]
            target = inds[industry_eligible].value_counts(normalize=True)
            active = actual.subtract(target, fill_value=0.0)
            active_deviation = {str(k): float(v) for k, v in active.items()}
            industry_deviations.append(active_deviation)
            industry_coverage = float(industry_eligible.sum() / raw_eligible.sum()) if raw_eligible.sum() else 0.0
        else:
            industry_coverage = None
        turnover = (day["buy_notional"] + day["sell_notional"]) / 2.0 / nav if nav > 0 else 0.0
        for key in totals:
            totals[key] += day[key]
        previous_nav = nav
        risk_columns = ({"risk_budget": budget, "risk_rebalance_trigger": bool(risk_trigger),
                         "risk_rebalance_active": bool(risk_rebalance), "risk_pending": bool(risk_pending),
                         "risk_drawdown_previous_close": float(risk_state.get("drawdown", 0.0)),
                         "risk_cooling": bool(risk_state.get("cooling", False)),
                         "risk_open_exposure_before_trades": risk_open_exposure} if risk_config is not None else {})
        rows.append({"date": dates[i], "nav": nav, "unit_nav": nav / initial_cash,
                     **risk_columns,
                     "cash": cash, "holdings": int(held.sum()), "turnover": turnover,
                     "exposure": float(values.sum() / nav), "industry_coverage": industry_coverage,
                     **day, "forced_exit_requested": len(forced_exit),
                     "forced_exit_unfilled": sum(shares[j] > 1e-9 for j in forced_exit),
                     "blocked_sell_holdings": int(np.sum(held & ~sell_tradable)),
                     "stale_holdings": int(np.sum(held & ~good_close)),
                     "stale_market_value": float(values[held & ~good_close].sum()),
                     "industry_active_l1": float(sum(abs(x) for x in active_deviation.values())) if industry_matrix is not None else None,
                     "industry_active_max_abs": float(max((abs(x) for x in active_deviation.values()), default=0.0)) if industry_matrix is not None else None})
    frame = pd.DataFrame(rows)
    annual, periods = period_diagnostics(frame, initial_cash)
    final_i = int(np.flatnonzero(data["output_mask"])[-1])
    holdings = [{"ts_code": str(symbols[j]), "shares": float(shares[j]), "mark": float(last_price[j]),
                 "market_value": float(values[j]), "weight": float(values[j] / nav),
                 "last_close_date": str(dates[last_seen[j]]) if last_seen[j] >= 0 else None,
                 "stale": bool(not (np.isfinite(matrices["close"][final_i, j]) and matrices["close"][final_i, j] > 0)),
                 "stale_sessions": int(final_i - last_seen[j]),
                 "odd_lot_residual": float(shares[j] % LOT_SIZE)} for j in np.flatnonzero(held)]
    report = {"status": "ok", "metrics": metric_summary(frame.nav, initial_cash), "annual": annual,
              "period_diagnostics": periods, "costs": totals,
              "turnover": {"definition": "(买入成交额+卖出成交额)/2/当日收盘NAV",
                           "sum": float(frame.turnover.sum()), "daily_mean": float(frame.turnover.mean()),
                           "annualized_mean": float(frame.turnover.mean() * 252)},
              "final_cash": cash, "holdings": holdings, "order_ledger": order_rows,
              "execution_identity": "combo_execution_20261125:独立CPU现金股数账本",
              "eligibility_rule": "T-1资格失效或T日已知风险/名称未知要求退出；未成交继续持有估值并保留退出请求直到卖清；T日价格只约束执行，绝不按未来收益筛股",
              "stale_holdings": [x for x in holdings if x["stale"]],
              "industry_active_deviation_final": industry_deviations[-1] if industry_deviations else None,
              "industry_active_l1_mean": float(frame.industry_active_l1.mean()) if industry_matrix is not None else None,
              "industry_active_deviation_definition": "各行业实际持仓市值/NAV减T-1已知行业共同池行业股票数量权重，UNKNOWN持仓单列；含现金未投资偏差；不表示market beta=0" if industry_matrix is not None else None}
    if risk_config is not None:
        report["risk_config"] = risk_config
        report["risk_execution"] = {"budget_mean": float(frame.risk_budget.mean()),
                                    "rebalance_days": int(frame.risk_rebalance_active.sum()),
                                    "pending_days": int(frame.risk_pending.sum()),
                                    "cooldown_days": int(frame.risk_cooling.sum()),
                                    "budget_is_hard_exposure_cap": False}
    return report, frame


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (float, np.floating)):
        return float(value) if np.isfinite(value) else None
    return value


def synthetic_panel(days: int = 170, names: int = 20) -> pd.DataFrame:
    dates = pd.bdate_range("2019-01-01", periods=days).strftime("%Y%m%d")
    rows = []
    for i, d in enumerate(dates):
        for j in range(names):
            price = 10.0 + j * .1 + .01 * np.sin(i * .2 + j)
            rows.append({"trade_date": d, "ts_code": f"{j:06d}.SZ", "open": price,
                         "high": price * 1.02, "low": price * .98, "close": price,
                         "pre_close": price, "amount": 100_000.0, "adj_factor": 1.0,
                         "adj_close": price, "pb": 1.0 + j * .1})
    return pd.DataFrame(rows)


def run_self_test() -> dict[str, str]:
    panel = synthetic_panel()
    dates = sorted(panel.trade_date.unique())
    data = prepare_panel(panel, dates[125], dates[-1])
    # 固定强弱排序隔离价格收益；买入前后原始价格保持10元，验证零价格收益仍扣费。
    flat = panel.copy()
    for col in ("open", "close", "pre_close", "adj_close"):
        flat[col] = 10.0
    flat["high"], flat["low"] = 10.1, 9.9
    fixture = prepare_panel(flat, dates[125], dates[-1])
    score = np.tile(np.arange(20, dtype=float), (len(dates), 1))
    fixture["reversal"] = pd.DataFrame(score, index=fixture["dates"], columns=fixture["symbols"])
    base, frame = run_strategy(fixture, "reversal_event", top_n=2)
    assert base["costs"]["commission"] > 0 and frame.nav.iloc[0] < INITIAL_CASH
    assert np.isclose(INITIAL_CASH - frame.nav.iloc[-1], base["costs"]["commission"] + base["costs"]["slippage_cost"])
    assert frame.orders.iloc[1:].sum() == 0, "无事件时不应每日重置权重"
    changed = panel.copy()
    future = dates[-4]
    changed.loc[changed.trade_date >= future, "adj_close"] *= 7.0
    alt = prepare_panel(changed, dates[125], dates[-1])
    pd.testing.assert_frame_equal(data["reversal"].loc[:dates[-5]], alt["reversal"].loc[:dates[-5]])
    pd.testing.assert_frame_equal(data["composite"].loc[:dates[-5]], alt["composite"].loc[:dates[-5]])
    missing = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in fixture.items()}
    held_symbol = base["holdings"][0]["ts_code"]
    # 股份末次行情消失后仍保留估值和仓位；开盘缺失也不会假成交。
    for field in ("open", "close", "high", "low", "adj_factor"):
        missing[field].loc[dates[-3]:, held_symbol] = np.nan
    stale, sf = run_strategy(missing, "reversal_event", top_n=2)
    assert any(x["ts_code"] == held_symbol for x in stale["stale_holdings"])
    assert sf.holdings.iloc[-1] == frame.holdings.iloc[-1]
    assert (sf.cash >= -1e-8).all() and all(x["shares"] >= 0 for x in stale["holdings"])
    assert all(np.isclose(x["shares"] % LOT_SIZE, 0) for x in stale["holdings"])
    # 当前收盘价不应改变同一天开盘交易；价格缺失不会影响选择时的收益有效性。
    altered_close = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in fixture.items()}
    altered_close["close"].iloc[125] *= 2
    _, af = run_strategy(altered_close, "reversal_event", top_n=2)
    assert af.buy_notional.iloc[0] == frame.buy_notional.iloc[0]
    assert af.commission.iloc[0] == frame.commission.iloc[0]
    assert all(x["weight"] <= MAX_WEIGHT + 1e-8 for x in base["holdings"])
    # 一字日不成交。
    locked = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in fixture.items()}
    locked["high"][:] = 10.0; locked["low"][:] = 10.0
    no_fill, nf = run_strategy(locked, "reversal_event", top_n=2)
    assert nf.orders.sum() == 0 and not no_fill["holdings"]
    # 同日替换不得超过目标数20%，缺失信号的旧仓也不能被自动删除。
    desired, pairs = choose_targets(np.arange(100, dtype=float), np.ones(100, dtype=bool), set(range(10)), 10, True)
    assert len(pairs) <= 2 and len(desired) == 10
    eligible = np.zeros(100, dtype=bool)
    retained, pairs = choose_targets(np.full(100, np.nan), eligible, {3}, 10, True)
    assert retained == set() and not pairs
    retained, pairs = choose_targets(np.full(100, np.nan), np.ones(100, dtype=bool), {3}, 10, True)
    assert retained == {3} and not pairs
    # 直接注入合成行业CSV，验证静态/生效日匹配及行业策略的真实执行分支，不写测试文件。
    from unittest.mock import patch
    industries = pd.DataFrame({"ts_code": fixture["symbols"], "industry": ["I" if j < 10 else "II" for j in range(20)]})
    with patch.object(pd, "read_csv", return_value=industries):
        neutral_fixture = prepare_panel(flat, dates[125], dates[-1], "synthetic.csv")
    assert "non-PIT" in neutral_fixture["industry_note"]
    neutral_fixture["neutral"] = fixture["reversal"].copy()
    neutral_fixture["lowvol"][:] = False
    neutral_fixture["lowvol"].iloc[124] = True
    neutral_fixture["neutral"].iloc[126:] = np.roll(score[126:], 4, axis=1)
    nr, nframe = run_strategy(neutral_fixture, "neutral_lowvol_entry", top_n=2)
    assert nframe.buy_notional.iloc[0] > 0
    assert nframe.buy_notional.iloc[1:].sum() == 0
    assert nframe.sell_notional.iloc[2:].sum() > 0, "高波闸门不能阻止事件卖出"
    assert nr["industry_active_deviation_final"] is not None
    changes = pd.DataFrame({"ts_code": [str(fixture["symbols"][0])] * 2,
                            "industry": ["OLD", "NEW"], "effective_date": [dates[20], dates[100]]})
    with patch.object(pd, "read_csv", return_value=changes):
        asof, note = load_industries("synthetic.csv", fixture["dates"], fixture["symbols"])
    assert pd.isna(asof.iloc[19, 0]) and asof.iloc[99, 0] == "OLD" and asof.iloc[100, 0] == "NEW"
    split = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in fixture.items()}
    split["adj_factor"].loc[dates[130]:, held_symbol] = 2.0
    for field in ("open", "close", "high", "low"):
        split[field].loc[dates[130]:, held_symbol] /= 2.0
    sr, sframe = run_strategy(split, "reversal_event", top_n=2)
    before_shares = next(h["shares"] for h in base["holdings"] if h["ts_code"] == held_symbol)
    after_shares = next(h["shares"] for h in sr["holdings"] if h["ts_code"] == held_symbol)
    assert np.isclose(after_shares, 2 * before_shares) and np.isclose(sframe.nav.iloc[-1], frame.nav.iloc[-1])
    br, bf = benchmark(fixture, INITIAL_CASH)
    assert br["gross"] and not br["tradable"] and np.isclose(bf.nav.iloc[-1], INITIAL_CASH)
    # 已知涨跌停价下，非一字日的滑点拟成交价越界必须拒单。
    limit_buy = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in fixture.items()}
    limit_buy["up_limit"] = pd.DataFrame(np.nan, index=fixture["dates"], columns=fixture["symbols"])
    limit_buy["down_limit"] = limit_buy["up_limit"].copy()
    limit_buy["reversal"].iloc[125] = np.arange(20, dtype=float)
    limit_buy["up_limit"].iloc[126, 19] = 10.005
    limit_buy["output_mask"] = np.asarray(fixture["dates"] == dates[126])
    buy_report, lb_frame = run_strategy(limit_buy, "reversal_daily", top_n=1)
    assert lb_frame.buy_notional.sum() == 0 and lb_frame.orders.sum() == 0 and not buy_report["holdings"]
    # 持仓在跌停附近的滑点卖价越界时拒绝卖出。
    limit_sell = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in fixture.items()}
    limit_sell["up_limit"] = pd.DataFrame(np.nan, index=fixture["dates"], columns=fixture["symbols"])
    limit_sell["down_limit"] = limit_sell["up_limit"].copy()
    limit_sell["reversal"].iloc[125] = np.arange(20, dtype=float)
    limit_sell["reversal"].iloc[126] = -np.arange(20, dtype=float)
    limit_sell["down_limit"].iloc[127, 19] = 9.995
    sell_report, ls_frame = run_strategy(limit_sell, "reversal_daily", top_n=1)
    assert ls_frame.sell_notional.iloc[2] == 0 and any(h["ts_code"] == fixture["symbols"][19] for h in sell_report["holdings"])
    limit_sell["down_limit"].iloc[127, 19] = np.nan
    _, unlocked_frame = run_strategy(limit_sell, "reversal_daily", top_n=1)
    assert unlocked_frame.sell_notional.iloc[2] > 0, "对照场景应实际触发卖出"
    limit_buy["up_limit"].iloc[126, 19] = np.nan
    _, unlocked_buy = run_strategy(limit_buy, "reversal_daily", top_n=1)
    assert unlocked_buy.buy_notional.sum() > 0, "对照场景应实际触发买入"
    # 旧仓价格漂移至接近行业预算后，新买入只能使用扣减旧仓后的余额。
    budget_fixture = {k: v.copy() if isinstance(v, (pd.DataFrame, pd.Series)) else v for k, v in neutral_fixture.items()}
    budget_fixture["output_mask"] = np.asarray(fixture["dates"].isin(dates[125:127]))
    budget_fixture["neutral"] = fixture["reversal"].copy()
    budget_fixture["neutral"].iloc[125, 19] = -100.0
    budget_fixture["neutral"].iloc[125, 17] = 100.0
    budget_fixture["open"].iloc[126, 18] = 500.0
    budget_fixture["close"].iloc[126, 18] = 500.0
    budget_report, budget_frame = run_strategy(budget_fixture, "neutral_event", top_n=2)
    retained = next(h for h in budget_report["holdings"] if h["ts_code"] == fixture["symbols"][18])
    assert retained["weight"] > MAX_WEIGHT, "事件持仓漂移不能强制重置单票权重"
    opening_nav = budget_frame.cash.iloc[0] + retained["shares"] * (500.0 + 10.0)
    industry_room = opening_nav * .5 - retained["shares"] * 500.0
    bought = budget_frame.buy_notional.iloc[1]
    assert 0 < bought <= industry_room < opening_nav * MAX_WEIGHT
    assert bought + 100 * 10.0 * (1 + SLIPPAGE) > industry_room, "预算余额应真实约束成交整手数"
    assert len(budget_report["holdings"]) == 2 and budget_frame.sell_notional.iloc[1] > 0
    # 部分行业缺失时，共同池只含已知行业，覆盖率分母仍是原始合格池。
    partial_industry = pd.DataFrame({"ts_code": fixture["symbols"][:10], "industry": ["I"] * 10})
    with patch.object(pd, "read_csv", return_value=partial_industry):
        partial = prepare_panel(flat, dates[125], dates[-1], "synthetic.csv")
    assert np.array_equal(partial["pool"].to_numpy(), partial["industry_pool"].to_numpy())
    raw_count = partial["raw_eligible_pool"].sum(axis=1)
    industry_count = partial["industry_pool"].sum(axis=1)
    coverage = industry_count / raw_count.replace(0, np.nan)
    assert (coverage.dropna() < 1).all() and np.isclose(coverage.dropna().iloc[0], .5)
    assert np.all(industry_count <= raw_count)
    for key in ("reversal", "bp_z", "amihud_z", "composite", "neutral"):
        assert partial[key].iloc[:, 10:].isna().all().all(), "未知行业不得参与标准化"
    expected_bp = (1.0 / partial["pb"]).where(partial["pool"]).apply(robust_z, axis=1)
    pd.testing.assert_frame_equal(partial["bp_z"], expected_bp)
    partial["lowvol"][:] = True
    for strategy in STRATEGIES:
        partial_report, partial_frame = run_strategy(partial, strategy, top_n=2)
        assert np.allclose(partial_frame.industry_coverage, .5)
        assert all(h["ts_code"] in set(fixture["symbols"][:10]) for h in partial_report["holdings"])
    json.dumps(json_safe({"strategy": nr, "benchmark": br, "nav": nframe.tail().to_dict(orient="records")}), allow_nan=False)
    return {"commission_on_flat_returns": "PASS", "no_event_no_rebalance": "PASS",
            "future_price_signal_invariance": "PASS", "missing_price_and_terminal_stale_retention": "PASS",
            "cash_shares_lots_and_entry_cap": "PASS", "no_same_day_close_for_open_sizing": "PASS",
            "one_price_no_fill": "PASS", "event_replacement_limit": "PASS",
            "industry_asof_static_and_deviation": "PASS", "lowvol_blocks_buys_not_sells": "PASS",
            "adjustment_factor_share_approximation": "PASS", "gross_benchmark_and_strict_json": "PASS",
            "non_one_price_limit_slippage_buy_rejection": "PASS", "down_limit_slippage_sell_rejection": "PASS",
            "industry_budget_deducts_existing_holdings": "PASS", "partial_industry_coverage_and_common_standardization": "PASS"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--panel", default=DEFAULT_PANEL)
    ap.add_argument("--output", default="backtest_cross_section_results.json")
    ap.add_argument("--start", default="20160101")
    ap.add_argument("--end")
    ap.add_argument("--top-n", type=int, default=100)
    ap.add_argument("--sell-tax", type=float, default=.001, help="固定卖出压力假设，非历史税率")
    ap.add_argument("--industry-csv")
    ap.add_argument("--database", help="可选既有SQLite，读取ts_stk_limit和ts_suspend_d")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        print(json.dumps(run_self_test(), ensure_ascii=False, indent=2))
        return 0
    if args.top_n <= 0:
        ap.error("--top-n须大于0")
    if not 0 <= args.sell_tax < 1:
        ap.error("--sell-tax须在[0,1)之间")
    run_started_at_utc = datetime.now(timezone.utc).isoformat()
    source_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    output = Path(args.output)
    if not output.parent.is_dir():
        ap.error("--output父目录不存在")
    print(f"读取本地面板 {args.panel}", flush=True)
    panel = pd.read_parquet(args.panel)
    data = prepare_panel(panel, args.start, args.end, args.industry_csv, args.database)
    del panel
    results = {}
    for name in ("benchmark_equal_pool", *STRATEGIES):
        print(f"回测 {name}", flush=True)
        if name == "benchmark_equal_pool":
            result, frame = benchmark(data, INITIAL_CASH)
        else:
            result, frame = run_strategy(data, name, args.top_n, args.sell_tax)
        if not frame.empty:
            csv_path = output.with_name(output.stem + "_" + name + "_nav.csv")
            frame.to_csv(csv_path, index=False, encoding="utf-8")
            result["nav_csv"] = str(csv_path)
            result["nav_tail"] = frame.tail(10).to_dict(orient="records")
        results[name] = result
    output_mask = data["output_mask"]
    report = {"source": str(args.panel), "source_kind": "本地用户提供Parquet，未联网取数",
              "engine_sha256": source_sha256, "source_code_sha256": source_sha256,
              "run_started_at_utc": run_started_at_utc, "run_finished_utc": datetime.now(timezone.utc).isoformat(),
              "start": str(data["dates"][np.flatnonzero(output_mask)[0]]),
              "end": str(data["dates"][np.flatnonzero(output_mask)[-1]]),
              "research_status": "reused exploratory；所有已见历史均为重复使用的探索样本，不宣称独立OOS",
              "initial_cash": INITIAL_CASH, "top_n": args.top_n, "max_entry_weight": MAX_WEIGHT,
              "industry_source": args.industry_csv, "industry_note": data["industry_note"],
              "database": args.database, "execution_tables": data["availability"],
              "primary_evaluation": "预登记按年净超额、换手与最大回撤；固定三因子等权1/3，无自适应选参；基准口径不同须分别审视",
              "excluded_special_lot_count": len(data["excluded_special_symbols"]),
              "excluded_special_lot_symbols": data["excluded_special_symbols"].tolist(),
              "special_lot_rule": data["special_lot_rule"],
              "cost_model": {"commission_rate": COMMISSION_RATE, "minimum_commission_per_order": MIN_COMMISSION,
                             "slippage_each_side": SLIPPAGE, "sell_tax": args.sell_tax,
                             "sell_tax_note": "固定压力假设，非历史税率；不作税制历史重建",
                             "participation": PARTICIPATION, "amount_conversion": "原始amount千元乘1000",
                             "participation_note": "以当日全日成交额限制开盘成交量，是事后流动性约束近似，不是开盘可知成交额"},
              "universe": {"listing_observations_min": 120, "amount20_currency_min": 20_000_000,
                           "rule": "提供行业标签时，所有策略共同使用可识别行业的三因子合格池；未提供行业标签时使用原始三因子合格池；不按执行日收益有效性筛选",
                           "mean_eligible_names": float(data["pool"].loc[data["dates"][output_mask]].sum(axis=1).mean()),
                           "mean_raw_eligible_names": float(data["raw_eligible_pool"].loc[data["dates"][output_mask]].sum(axis=1).mean()),
                           "mean_industry_eligible_names": float(data["industry_pool"].loc[data["dates"][output_mask]].sum(axis=1).mean()),
                           "industry_coverage_mean": float((data["industry_pool"].sum(axis=1) / data["raw_eligible_pool"].sum(axis=1).replace(0, np.nan)).loc[data["dates"][output_mask]].mean()),
                           "industry_unknown_excluded_mean": float((data["raw_eligible_pool"].sum(axis=1) - data["industry_pool"].sum(axis=1)).loc[data["dates"][output_mask]].mean())},
              "execution_constraints": {
                  "limit_price_rule": "已知涨跌停价时，滑点后拟成交价越过任一边界则拒单，不将价格裁剪到边界；无限价数据时无法验证非一字日阈值",
                  "odd_lot_rule": "买入及部分卖出按100股整手；全量退出可卖全部残股，停牌/受限导致未成交份额继续持有",
                  "industry_budget_rule": "新增买入预算为T-1行业池数量占比对应的NAV预算减去T日开盘现有该行业持仓市值，余额下限为零；只限制新增买入，不强制卖出漂移持仓做再平衡"},
              "factor_definitions": {"reversal": "adj_close.shift(20)/adj_close-1",
                                     "BP": "1/pb，仅正PB", "amihud": "mean(abs(adj日收益)/(amount*1000),20)，固定正向非流动性溢价",
                                     "standardization": "共同池内median±3*1.4826*原始MAD截断，再截面z(ddof=0)，零方差置0",
                                     "composite": "三因子等权后再截面z；neutral各原始因子先行业内MAD3+z再等权及截面z",
                                     "innovation_unique_hypothesis": "仅将原始reversal除过去20日复权收益波动；BP、Amihud、行业内标准化、低波入场及执行均不变"},
              "event_rule": {"entry_percentile_min": .90, "exit_percentile_below": .80,
                             "score_gap_sd_min": .50, "daily_replacement_limit": max(1, int(np.floor(args.top_n * .20))),
                             "note": "不足目标只用强信号补位；既有仓位不每日重置权重；低波仅控制买入，卖出照常"},
              "lowvol_rule": "20日等权市场日收益波动<=过去252个市场波动观测的60%分位，至少126观测，阈值shift(1)，T-1决定T日买入",
              "strategies": results,
              "limitations": ["实际现金/原始股数long-only：T-1收盘信号、T日开盘加减滑点、收盘估值；研究范围排除688/689/8/92前缀以统一100股整手，非全A股覆盖。",
                              "提供--database时读取真实涨跌停价和ts_suspend_d停牌标记；无数据库时仅对无法分类的一字OHLC整日保守不成交；日线仍不能重建开盘排队和T+1可卖限制，未处理新股上市特殊申报单位。",
                              "数量按adj_factor比例调整仅为总回报近似，不是真实公司行动；未分离分红、送转、配股；近似产生残股继续估值，部分卖出按整手，完整退出在容量允许时可卖全部残股。", 
                              "缺开盘不交易；缺收盘用上次估值，末次行情后持仓不删除，stale单列；退市最终损失与真实清算未知。",
                              "有真实限价时，一字涨停禁买/跌停禁卖，非一字日也拒绝滑点后价格越过已知涨跌停边界的订单；未知限价的一字日双向保守不成交，非一字日无法核验未知边界；停牌记录只按S日标记且不推断未知持续区间；无法从日线重建开盘排队、分时成交与真实冲击。", 
                              "单票2%为新增/调仓时资金上限；事件持仓随行情漂移可超过2%，不以此触发每日重置。",
                              "行业新增买入受硬预算约束：按T-1共同池行业股票数量占比配置NAV，扣除T日开盘现有该行业持仓后仅用剩余额度；既有仓位随价格或行业池变化产生超配不强制卖出再平衡，单票上限、强信号、整手及未成交仍可产生主动偏离；不代表market beta=0。", 
                              "gross基准为每日全池等权收盘到收盘理想化参考，与可交易策略开盘成交口径不同；不可将差异全归因于alpha。",
                              "上市年龄为面板内累计有效价格观测，面板起点截断会保守延后入池；原始股票池可能含存续样本偏差。",
                              "PB及复权数据是否为历史时点版本无法验证；静态行业非PIT，effective_date也仅保证匹配不晚于信号日。提供行业标签时共同股票池限制为行业可识别股票，可能造成历史覆盖/存续选择偏差；主策略间使用此同池口径。", 
                              "所有年度和2016-2020/2021-2023/2024+仅为诊断分段；未进行独立OOS、显著性修正或容量验证。"]}
    output.write_text(json.dumps(json_safe(report), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(f"结果写入 {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
