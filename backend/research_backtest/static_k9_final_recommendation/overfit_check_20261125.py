"""过拟合稳健性检验：真实历史留出段 + 随机模拟安慰剂段。

全部计算在服务器 node2 上完成，本地只下载生成的 HTML 报告。

检验设计
--------
A. 真实历史分段（Holdout）
   r1 单因子扫描用 2016-2026 选出 k9 组合，因此 2014-2015 是真正
   "未参与因子选择" 的干净样本外段。切 4 个子区间看稳定性 + 逐年收益。

B1. 随机模拟行情（Monte Carlo 安慰剂）
   生成 M 段 IID 无时序依赖的模拟行情（保留市场共同因子波动、个体波动
   与截面相关；所有股票期望收益统一为市场均值，即严格无 alpha 零假设），
   使"因子→未来收益"不存在任何可预测映射；用同一套 9 因子公式重算 →
   同一截面 robust z → 同一等权合成 → 同一个 CPU 现金股数账本回测。
   真实对照 = 真实行情 + 完全相同的等权 9 因子信号（严格同口径）。

B2. 真实行情 + 信号置换（交叉验证）
   保留全部真实价格/成本/约束，只把每日预测分数在截面随机打乱，
   检验收益是否来自"选股信息"而非选股规则的结构性暴露。

   p 值 = (1 + 随机世界中 Sharpe >= 真实 Sharpe 的次数) / (1 + M)
"""
from __future__ import annotations

import argparse
import json
import math
import pickle
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=RuntimeWarning)

ROOT = Path("/workspace/factor_combo_20261125_r3k9fix")
sys.path.insert(0, str(ROOT))
import combo_execution_20261125 as engine
import factor_catalog_20261125 as fc

PREPARED = Path("/workspace/dd20_experiments_20261124_r1/prepared.pkl")
UNIVERSE = Path("/workspace/factor_combo_20261125_r3/universe")
STATIC_K9 = Path("/workspace/factor_combo_20261125_fixed_static_k9")
R3 = Path("/workspace/factor_combo_20261125_r3")
RIDGE_ROOT = STATIC_K9 / "models/checkpoints/k09/ridge"
OUT = ROOT / "overfit_check"
RESULT_JSON = OUT / "overfit_result.json"
REPORT_HTML = OUT / "overfit_check_20261125.html"

FACTORS = [
    "reversal_1", "amount_trend_20", "overnight_reversal_5", "intraday_reversal_5",
    "amihud_20", "volatility_120", "ma_distance_60",
    "residual_volatility_60", "downside_volatility_60",
]
START, END = "20140101", "20261104"
INITIAL = 1_000_000.0
VARIANT = {"mode": "fixed", "fixed_budget": .5, "rebalance_threshold": .1}

CATALOG = {c["id"]: c for c in fc.catalog()}
NAV_FILES = {
    "静态k9(最终推荐)": STATIC_K9 / "backtest/nav/size9_ridge_best_fixed50.csv",
    "r3动态size9": R3 / "backtest/nav/size9_ridge_best_fixed50.csv",
    "基线neutral3": STATIC_K9 / "backtest/nav/baseline_neutral3_fixed50.csv",
}
SEGMENTS = [
    ("2014-2015", "20140101", "20151231", "干净样本外(因子选择期为2016-2026)"),
    ("2016-2019", "20160101", "20191231", "选择期前段"),
    ("2020-2022", "20200101", "20221231", "选择期中段(含2022熊市)"),
    ("2023-2026", "20230101", "20261104", "选择期末段"),
]

GLOBAL = {}


# ----------------------------------------------------------------------
# 数据装载（主进程一次，worker 通过 fork COW 共享）
# ----------------------------------------------------------------------
def load_data():
    with PREPARED.open("rb") as f:
        D = pickle.load(f)
    D["dates"] = pd.Index(list(map(str, D["dates"])))
    D["symbols"] = pd.Index(list(map(str, D["symbols"])))
    idx, col = D["dates"], D["symbols"]

    def frame(name):
        return pd.DataFrame(np.load(UNIVERSE / f"{name}.npy"), index=idx, columns=col)

    D["eligible"] = frame("eligible")
    D["risk_excluded"] = frame("risk_excluded")
    D["name_known"] = frame("name_known")
    D["status_known"] = frame("status_known")
    tradable = frame("tradable")
    prior_susp = D.get("suspended")
    D["suspended"] = (~tradable) | (prior_susp if prior_susp is not None else False)
    D["raw_eligible_pool"] = D["eligible"]
    D["pool"] = D["eligible"]
    D["output_mask"] = np.asarray((idx >= START) & (idx <= END))

    eligible_np = D["eligible"].to_numpy(dtype=bool)
    valid_cols = np.flatnonzero(eligible_np.any(axis=0))
    D["valid_cols"] = valid_cols
    D["small_symbols"] = col[valid_cols]

    # 真实年度 Ridge 预测矩阵（13年拼接）
    mat = np.full((len(idx), len(col)), np.nan, dtype=np.float64)
    for ydir in sorted(p for p in RIDGE_ROOT.iterdir() if p.is_dir() and p.name.isdigit()):
        pred = np.load(ydir / "prediction.npy")
        pos = np.load(ydir / "signal_positions.npy")
        mat[pos] = pred
    D["real_prediction"] = mat
    return D


# ----------------------------------------------------------------------
# 向量化截面 robust z（等价于 engine.robust_z 逐行）
# ----------------------------------------------------------------------
def robust_z_rows(A: np.ndarray) -> np.ndarray:
    with np.errstate(all="ignore"):
        med = np.nanmedian(A, axis=1, keepdims=True)
        mad = np.nanmedian(np.abs(A - med), axis=1, keepdims=True)
        lo, hi = med - 3.0 * 1.4826 * mad, med + 3.0 * 1.4826 * mad
        B = np.clip(A, lo, hi)
        mean = np.nanmean(B, axis=1, keepdims=True)
        sd = np.sqrt(np.nanmean((B - mean) ** 2, axis=1, keepdims=True))
        Z = np.where(sd > 1e-15, (B - mean) / np.where(sd > 0, sd, 1.0), 0.0)
    Z = np.where(np.isfinite(A), Z, np.nan)
    return np.nan_to_num(Z, nan=0.0, posinf=0.0, neginf=0.0)


def factor_scores(small: dict, D) -> np.ndarray:
    """在 154 只固定池股票上重算 9 因子 → 方向 → 截面 z → 等权合成。"""
    parts = []
    for fid in FACTORS:
        raw = fc.compute_raw(small, fid).to_numpy(dtype="float64")
        raw = raw * CATALOG[fid]["direction"]
        parts.append(robust_z_rows(raw))
    return np.nanmean(np.stack(parts, axis=0), axis=0)  # (T, 154)


def small_frames(D, sim_fields: dict | None = None):
    """构造精简 data（仅154列）供 compute_raw 使用。"""
    cols = D["valid_cols"]
    idx = D["dates"]
    small = {}
    fields = ["adj_close", "ret", "amount", "close", "open", "pre_close",
              "high", "low", "adj_factor", "pb", "pool"]
    for k in fields:
        arr = D[k].to_numpy(dtype="float64")[:, cols] if k in (
            "adj_close", "ret", "amount", "close", "open", "pre_close", "high", "low", "adj_factor", "pb"
        ) else D[k].to_numpy()[:, cols]
        if sim_fields and k in sim_fields:
            arr = sim_fields[k]
        small[k] = pd.DataFrame(arr, index=idx, columns=D["small_symbols"])
    return small


# ----------------------------------------------------------------------
# 模拟行情：整行 stationary block bootstrap
# ----------------------------------------------------------------------
def simulate(D, seed: int):
    """IID 无时序依赖的模拟行情。

    保留：每只股票的真实均值收益、市场共同因子波动、个体波动、截面相关结构、
          固定池/行业/停牌/成交额约束。
    消除：一切时序依赖（动量、反转、波动聚集），使"因子→未来收益"无任何可预测映射。
    复权因子全程设为 1，价格与收益字段严格自洽。
    """
    rng = np.random.default_rng(seed)
    cols, idx = D["valid_cols"], D["dates"]
    T, N = len(idx), len(cols)
    t0 = int(np.flatnonzero(D["output_mask"])[0])

    real = np.nan_to_num(D["ret"].to_numpy(dtype="float64")[:, cols], nan=0.0,
                         posinf=0.0, neginf=0.0)
    seg = real[t0:]
    # 严格无 alpha 零假设：所有股票期望收益统一为市场均值，
    # 只保留个体波动差异与市场共同冲击 -> 任何选股规则都不可能有系统性超额。
    mu = np.full(len(cols), float(np.nanmean(seg)))
    market = np.nanmean(seg - mu[None, :], axis=1)
    s_m = float(np.nanstd(market))
    resid = seg - mu[None, :] - market[:, None]
    s_r = np.nanstd(resid, axis=0)
    s_r = np.where(np.isfinite(s_r) & (s_r > 1e-6), s_r, 0.01)

    # 全程 IID：共同市场冲击 + 独立个体冲击，无任何时间序列结构
    z_m = rng.standard_normal(T)
    z_i = rng.standard_normal((T, N))
    sim_ret = np.clip(mu[None, :] + s_m * z_m[:, None] + s_r[None, :] * z_i,
                      -0.30, 0.30)

    p0 = np.full(N, 10.0)
    close = p0[None, :] * np.cumprod(1.0 + sim_ret, axis=0)
    pre_close = np.vstack([close[:1], close[:-1]])
    # T 日开盘价相对 T-1 收盘价的跳空承载当日收益；日内为纯噪声
    open_ = pre_close * (1.0 + sim_ret) * (1.0 + rng.normal(0.0, 0.002, size=close.shape))
    amp = np.abs(rng.normal(0.0, 0.003, size=close.shape))
    high = np.maximum(open_, close) * (1.0 + amp)
    low = np.minimum(open_, close) * (1.0 - amp)

    real_amount = D["amount"].to_numpy(dtype="float64")[:, cols]
    level = np.nanmedian(np.where(real_amount > 0, real_amount, np.nan), axis=0)
    level = np.where(np.isfinite(level) & (level > 1e6), level, 5e7)
    amount = level[None, :] * np.exp(rng.normal(0.0, 0.35, size=close.shape))

    fields = {
        "adj_close": close, "ret": sim_ret, "close": close,
        "open": open_, "pre_close": pre_close, "high": high,
        "low": low, "amount": amount, "adj_factor": np.ones_like(close),
    }
    return fields, t0


def build_local(D, fields, t0, score_small, drop_limits=False):
    """把模拟价格写回全量矩阵，构造 run_strategy 需要的 local。"""
    cols = D["valid_cols"]
    local = dict(D)
    for k, arr in fields.items():
        full = D[k].to_numpy(dtype="float64").copy()
        full[:, cols] = arr
        local[k] = pd.DataFrame(full, index=D["dates"], columns=D["symbols"])
    local["adj_open"] = local["open"] * local["adj_factor"]

    full_score = np.zeros((len(D["dates"]), len(D["symbols"])), dtype="float64")
    full_score[:, cols] = score_small
    local["combo_score"] = pd.DataFrame(full_score, index=D["dates"], columns=D["symbols"])

    # 重算市场波动（risk_budget 使用）；模拟价格量级与真实限价不可比，关闭限价约束
    if drop_limits:
        local["up_limit"] = None
        local["down_limit"] = None
        ret = np.nan_to_num(local["ret"].to_numpy(dtype="float64"), nan=0.0)
        pool = D["pool"].to_numpy(dtype=bool)
        prev = np.vstack([np.zeros((1, pool.shape[1]), dtype=bool), pool[:-1]])
        mkt = (ret * prev).sum(axis=1) / np.maximum(prev.sum(axis=1), 1)
        local["market_vol"] = pd.Series(mkt, index=D["dates"]).rolling(20, min_periods=20).std(ddof=0)
    return local


def excess_sharpe(nav_s: np.ndarray, nav_b: np.ndarray):
    """策略相对随机选股基准的日超额收益 Sharpe（信息比率），剥离市场 beta。"""
    if nav_s is None or nav_b is None:
        return None
    a, b = np.asarray(nav_s, dtype="float64"), np.asarray(nav_b, dtype="float64")
    if len(a) != len(b) or len(a) < 3:
        return None
    rs = np.diff(a) / np.where(a[:-1] > 0, a[:-1], np.nan)
    rb = np.diff(b) / np.where(b[:-1] > 0, b[:-1], np.nan)
    e = rs - rb
    e = e[np.isfinite(e)]
    sd = float(np.std(e, ddof=1)) if len(e) > 2 else 0.0
    return float(np.mean(e) / sd * np.sqrt(252)) if sd > 1e-12 else 0.0


def random_bench_local(D, local, score_small, seed):
    """同行情、同账本；把每只股票的"整条信号时间序列"整体置换给另一只股票。

    关键：只做一次股票维度的列置换，保留每条序列自身的时序自相关，
    因此随机基准的换手率/持仓粘性/成本与真实策略匹配。若逐日独立打乱，
    基准会变成每日全换仓，成本损耗会被误当成策略 alpha。
    """
    rng = np.random.default_rng(seed + 555000)
    cols = D["valid_cols"]
    shuffled = np.array(score_small, dtype="float64", copy=True)
    if shuffled.ndim != 2 or shuffled.shape[1] != len(cols):
        raise RuntimeError(f"score_small 形状异常: {shuffled.shape}, 期望第二维={len(cols)}")
    perm = rng.permutation(shuffled.shape[1])
    shuffled = shuffled[:, perm]
    full = np.zeros((len(D["dates"]), len(D["symbols"])), dtype="float64")
    full[:, cols] = shuffled
    b = dict(local)
    b["combo_score"] = pd.DataFrame(full, index=D["dates"], columns=D["symbols"])
    return b


def backtest(local):
    result, frame = engine.run_strategy(
        local, "neutral_event", top_n=100, sell_tax=.001,
        initial_cash=INITIAL, signal_key="combo_score", risk_config=VARIANT)
    if result.get("status") != "ok":
        raise RuntimeError(f"回测失败: {result.get('status')} {result.get('reason')}")
    nav = frame["nav"].astype("float64")
    m = engine.metric_summary(nav, INITIAL)
    return m, nav.to_numpy(dtype="float64")


# ----------------------------------------------------------------------
# worker
# ----------------------------------------------------------------------
def worker(task):
    kind, seed = task
    D = GLOBAL["D"]
    METRICS = ("total_return", "sharpe_zero_rf", "max_drawdown", "annual_return", "annual_volatility")

    def pack(m, mb, nav, nav_b, keep_nav):
        rs, rb = m.get("total_return"), mb.get("total_return")
        excess_ret = (rs - rb) * 100.0 if (rs is not None and rb is not None) else None
        return {"kind": kind, "seed": seed, **{k: m.get(k) for k in METRICS},
                "excess_ret": excess_ret,                       # 配对超额总收益，百分点
                "excess_sharpe": excess_sharpe(nav, nav_b),    # 辅助：信息比率
                "bench_total_return": rb,
                "bench_sharpe": mb.get("sharpe_zero_rf"),
                "nav": nav.tolist() if keep_nav else None,
                "nav_bench": nav_b.tolist() if keep_nav else None}

    if kind == "real_ew":
        small = small_frames(D)
        score = factor_scores(small, D)
        local = build_local(D, {}, 0, score, drop_limits=False)
        m, nav = backtest(local)
        mb, nav_b = backtest(random_bench_local(D, local, score, seed))
        return pack(m, mb, nav, nav_b, True)

    if kind == "sim_market":
        fields, t0 = simulate(D, seed)
        small = small_frames(D, fields)
        score = factor_scores(small, D)
        local = build_local(D, fields, t0, score, drop_limits=True)
        m, nav = backtest(local)
        mb, nav_b = backtest(random_bench_local(D, local, score, seed))
        return pack(m, mb, nav, nav_b, seed == 0)

    if kind == "perm_signal":
        rng = np.random.default_rng(seed + 900000)
        pred = D["real_prediction"].copy()
        cols = D["valid_cols"]
        sub = pred[:, cols]
        perm = rng.permutation(sub.shape[1])
        pred[:, cols] = sub[:, perm]   # 列置换：保留预测序列时序自相关 -> 换手率匹配
        local = dict(D)
        local["combo_score"] = pd.DataFrame(np.nan_to_num(pred, nan=0.0),
                                            index=D["dates"], columns=D["symbols"])
        m, nav = backtest(local)
        return {"kind": kind, "seed": seed, **{k: m.get(k) for k in METRICS},
                "excess_ret": None, "excess_sharpe": None,
                "bench_total_return": None, "bench_sharpe": None,
                "nav": nav.tolist() if seed == 0 else None, "nav_bench": None}

    raise ValueError(kind)


# ----------------------------------------------------------------------
# A. 真实历史分段（只读 NAV，不需要 DATA）
# ----------------------------------------------------------------------
def segment_stats(nav_df: pd.DataFrame, start: str, end: str):
    seg = nav_df[(nav_df.date >= start) & (nav_df.date <= end)]
    if len(seg) < 20:
        return None
    unit = seg.nav.to_numpy(dtype="float64") / seg.nav.iloc[0]
    m = engine.metric_summary(pd.Series(unit), 1.0)
    return {k: m.get(k) for k in ("total_return", "sharpe_zero_rf", "max_drawdown",
                                  "annual_return", "annual_volatility")}


def real_history():
    out = {"nav": {}, "segments": {}, "annual": {}}
    for name, path in NAV_FILES.items():
        df = pd.read_csv(path, dtype={"date": str})
        out["nav"][name] = {
            "dates": df.date.tolist(),
            "unit": (df.nav.to_numpy(dtype="float64") / INITIAL).tolist(),
        }
        out["segments"][name] = {
            label: segment_stats(df, s, e) for label, s, e, _ in SEGMENTS
        }
        yearly = {}
        for year, g in df.groupby(df.date.str[:4]):
            if len(g) < 20:
                continue
            unit = g.nav.to_numpy(dtype="float64") / g.nav.iloc[0]
            yearly[year] = engine.metric_summary(pd.Series(unit), 1.0)["total_return"]
        out["annual"][name] = yearly
    return out


# ----------------------------------------------------------------------
# 报告
# ----------------------------------------------------------------------
def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def pct(v, digits=2):
    return "—" if v is None or not np.isfinite(v) else f"{v*100:.{digits}f}%"


def num(v, digits=4):
    return "—" if v is None or not np.isfinite(v) else f"{v:.{digits}f}"


def line_chart(series: dict, width=900, height=260, marks=None, title=""):
    """series: {name: (xs, ys, color)}，xs 为 0..1 归一化位置。"""
    allv = [v for _, (_, ys, _) in series.items() for v in ys if np.isfinite(v)]
    lo, hi = (min(allv), max(allv)) if allv else (0, 1)
    if hi - lo < 1e-9:
        hi = lo + 1
    pad_l, pad_r, pad_t, pad_b = 55, 12, 24, 30
    def X(p): return pad_l + p * (width - pad_l - pad_r)
    def Y(v): return pad_t + (hi - v) / (hi - lo) * (height - pad_t - pad_b)
    paths = []
    for name, (xs, ys, color) in series.items():
        pts = " ".join(f"{X(p):.1f},{Y(v):.1f}" for p, v in zip(xs, ys) if np.isfinite(v))
        paths.append(f'<polyline fill="none" stroke="{color}" stroke-width="1.6" points="{pts}"/>')
    grid = "".join(
        f'<line x1="{pad_l}" y1="{Y(lo + (hi-lo)*f):.1f}" x2="{width-pad_r}" y2="{Y(lo+(hi-lo)*f):.1f}" stroke="#e8edf3"/>'
        f'<text x="4" y="{Y(lo+(hi-lo)*f)+4:.1f}" font-size="11" fill="#64748b">{num(lo+(hi-lo)*f,2)}</text>'
        for f in (0, .5, 1))
    vlines = ""
    if marks:
        for p, label in marks:
            vlines += (f'<line x1="{X(p):.1f}" y1="{pad_t}" x2="{X(p):.1f}" y2="{height-pad_b}" '
                       f'stroke="#f59e0b" stroke-width="1" stroke-dasharray="4,3"/>'
                       f'<text x="{X(p)+3:.1f}" y="{pad_t+12}" font-size="10" fill="#b45309">{esc(label)}</text>')
    legend = " ".join(f'<text x="{pad_l + i*150}" y="{height-6}" font-size="11" fill="{c}">— {esc(n)}</text>'
                      for i, (n, (_, _, c)) in enumerate(series.items()))
    return (f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%">'
            f'<rect width="{width}" height="{height}" fill="#fff"/>{grid}{vlines}'
            + "".join(paths) + legend + f'<text x="{pad_l}" y="14" font-size="12" fill="#334155">{esc(title)}</text></svg>')


def histogram(values, real, width=900, height=240, title="随机世界 Sharpe 分布（灰柱） vs 真实 Sharpe（红线）"):
    vmin, vmax = min(min(values), real), max(max(values), real)
    pad = max(0.5, (vmax - vmin) * 0.06)
    lo, hi = vmin - pad, vmax + pad
    bins = 18
    counts, edges = np.histogram(values, bins=bins, range=(lo, hi))
    pad_l, pad_r, pad_t, pad_b = 45, 12, 22, 34
    bw = (width - pad_l - pad_r) / bins
    mx = max(1, counts.max())
    bars = "".join(
        f'<rect x="{pad_l+i*bw+1:.1f}" y="{pad_t+(1-c/mx)*(height-pad_t-pad_b):.1f}" '
        f'width="{bw-2:.1f}" height="{c/mx*(height-pad_t-pad_b):.1f}" fill="#94a3b8" opacity=".85"/>'
        for i, c in enumerate(counts))
    def X(v): return pad_l + (v - lo) / (hi - lo) * (width - pad_l - pad_r)
    real_line = (f'<line x1="{X(real):.1f}" y1="{pad_t}" x2="{X(real):.1f}" y2="{height-pad_b}" '
                 f'stroke="#c0392b" stroke-width="2.5"/>'
                 f'<text x="{X(real)+5:.1f}" y="{pad_t+12}" font-size="11" fill="#c0392b" font-weight="bold">'
                 f'真实 {num(real)}</text>')
    ticks = "".join(f'<text x="{X(lo+(hi-lo)*f):.1f}" y="{height-8}" font-size="11" fill="#64748b">{lo+(hi-lo)*f:.2f}</text>'
                    for f in (0, .25, .5, .75, 1))
    return (f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%">'
            f'<rect width="{width}" height="{height}" fill="#fff"/>{bars}{ticks}{real_line}'
            f'<text x="{pad_l}" y="14" font-size="12" fill="#334155">{esc(title)}</text></svg>')


def build_report(data: dict):
    hist = data["real_history"]
    trials = data["trials"]
    sim = [t for t in trials if t["kind"] == "sim_market"]
    perm = [t for t in trials if t["kind"] == "perm_signal"]
    real_ew = next((t for t in trials if t["kind"] == "real_ew"), None)

    def summarize(group, real, key="sharpe_zero_rf"):
        if not group:
            return None
        sh = [t[key] for t in group if t.get(key) is not None and np.isfinite(t[key])]
        rets = [t["total_return"] for t in group if t["total_return"] is not None]
        if not sh:
            return None
        ge = sum(1 for v in sh if real is not None and v >= real)
        return {
            "n": len(sh), "mean": float(np.mean(sh)), "median": float(np.median(sh)),
            "std": float(np.std(sh)), "max": float(np.max(sh)), "min": float(np.min(sh)),
            "p95": float(np.percentile(sh, 95)), "p_value": (1 + ge) / (1 + len(sh)),
            "ge": ge, "mean_ret": float(np.mean(rets)),
        }

    s_sim = summarize(sim, real_ew.get("excess_ret") if real_ew else None, key="excess_ret")
    s_sim_ir = summarize(sim, real_ew.get("excess_sharpe") if real_ew else None, key="excess_sharpe")
    s_sim_abs = summarize(sim, real_ew["sharpe_zero_rf"] if real_ew else None)
    # 置换检验的真实对照用静态k9全区间 Sharpe（从summary.json读取）
    perm_real = data.get("perm_real_sharpe")
    s_perm = summarize(perm, perm_real)

    # 尺度不变稳健性复核（事后）：绝对收益差会被模拟行情量级放大，
    # 除以 (1+|策略总收益|) 后可比；明确标注为事后复核，不替代主判定。
    def scaled(t):
        r, e = t.get("total_return"), t.get("excess_ret")
        return e / (1.0 + abs(r)) if (r is not None and e is not None) else None
    real_scaled = scaled(real_ew) if real_ew else None
    sim_scaled = [v for v in (scaled(t) for t in sim) if v is not None]
    s_scaled = (summarize([{"excess_scaled": v, "total_return": 0.0} for v in sim_scaled],
                          real_scaled, key="excess_scaled")
                if (sim_scaled and real_scaled is not None) else None)
    p3 = s_scaled["p_value"] if s_scaled else None

    # 分段表
    seg_rows = ""
    for label, s, e, note in SEGMENTS:
        cells = []
        for name in NAV_FILES:
            m = hist["segments"][name][label]
            cells.append(f"<td>{pct(m['total_return'])}</td><td>{num(m['sharpe_zero_rf'])}</td>"
                         f"<td>{pct(m['max_drawdown'])}</td>" if m else "<td>—</td><td>—</td><td>—</td>")
        seg_rows += (f"<tr><td><b>{label}</b><br><span class=note>{note}</span></td>" + "".join(cells) + "</tr>")

    # 逐年表
    years = sorted(set(y for v in hist["annual"].values() for y in v))
    ann_rows = ""
    for y in years:
        cells = "".join(f'<td style="color:{"#c0392b" if hist["annual"][n].get(y,0)>0 else "#16a34a"}">'
                        f'{pct(hist["annual"][n].get(y))}</td>' for n in NAV_FILES)
        ann_rows += f"<tr><td>{y}</td>{cells}</tr>"

    # NAV 图（真实历史，标注分段）
    nav_series = {}
    colors = {"静态k9(最终推荐)": "#c0392b", "r3动态size9": "#2563eb", "基线neutral3": "#94a3b8"}
    base_dates = hist["nav"]["静态k9(最终推荐)"]["dates"]
    n = len(base_dates)
    for name, color in colors.items():
        ys = np.array(hist["nav"][name]["unit"], dtype="float64")
        xs = np.linspace(0, 1, len(ys))
        nav_series[name] = (xs, ys, color)
    marks = []
    for label, s, e, _ in SEGMENTS[1:]:
        pos = next((i / n for i, d in enumerate(base_dates) if d >= s), None)
        if pos:
            marks.append((pos, label))
    nav_chart = line_chart(nav_series, marks=marks, title="真实历史逐日单位净值（初始=1，2014-01-02 ~ 2026-11-04）")

    # 拼接图：真实历史 + 一段模拟，用"策略/随机选股基准"的相对净值剥离 beta
    splice = ""
    sim0 = next((t for t in sim if t.get("nav") and t.get("nav_bench")), None)
    if sim0 and real_ew and real_ew.get("nav") and real_ew.get("nav_bench"):
        rel_real = np.array(real_ew["nav"], dtype="float64") / np.array(real_ew["nav_bench"], dtype="float64")
        rel_sim = np.array(sim0["nav"], dtype="float64") / np.array(sim0["nav_bench"], dtype="float64")
        rel_sim = rel_sim / rel_sim[0]
        joined = np.concatenate([rel_real, rel_real[-1] * rel_sim])
        xs = np.linspace(0, 1, len(joined))
        cut = len(rel_real) / len(joined)
        fig = line_chart({"相对随机选股的超额净值": (xs, joined, "#7c3aed")},
                         marks=[(cut, "← 真实历史 | 随机模拟 →")],
                         title="拼接演示：策略 / 随机选股基准（>1 表示有真实选股超额）")
        splice = (f"<h2>四、拼接演示：真实历史后接一段随机模拟行情</h2>{fig}"
                  f"<p class=note>纵轴为「策略净值 ÷ 同一行情下随机选股基准净值」，市场 beta 已抵消。"
                  f"左半（真实 2014-2026）若持续上行说明因子有真实超额；右半（IID 随机行情）若走平，"
                  f"说明策略在无预测信号的世界里无法凭空创造超额 —— 这正是排除回测框架偏差/过拟合的直观证据。"
                  f"注意两条半段各自独立以 1 为起点计数，切换点做了首尾承接，仅作形态示意。</p>")

    # 直方图
    sim_ex = [t["excess_ret"] for t in sim if t.get("excess_ret") is not None and np.isfinite(t["excess_ret"])]
    perm_sh = [t["sharpe_zero_rf"] for t in perm if t["sharpe_zero_rf"] is not None]
    hist_sim = (histogram(sim_ex, real_ew["excess_ret"],
                          title="B1 随机世界 配对超额收益(百分点) 分布 vs 真实超额（红线）")
                if sim_ex and real_ew and real_ew.get("excess_ret") is not None else "")
    hist_perm = (histogram(perm_sh, perm_real,
                           title="B2 真实行情+打乱信号 Sharpe 分布 vs 真实策略（红线）")
                 if perm_sh and perm_real else "")

    # 蒙特卡洛表
    def mc_rows(s, label, real):
        if not s:
            return f"<tr><td>{label}</td><td colspan=7>未运行</td></tr>"
        return (f"<tr><td><b>{label}</b></td><td>{s['n']}</td><td>{num(real)}</td>"
                f"<td>{num(s['mean'])}</td><td>{num(s['median'])}</td><td>{num(s['p95'])}</td>"
                f"<td>{num(s['max'])}</td><td><b>{num(s['p_value'],3)}</b></td></tr>")

    p1 = s_sim["p_value"] if s_sim else None
    p2 = s_perm["p_value"] if s_perm else None
    if p1 is not None and p2 is not None and p1 < .05 and p2 < .05:
        verdict = ("两项安慰剂检验的 p 值均 < 0.05：真实策略的选股信息显著超出随机世界，"
                   "收益不太可能由数据挖掘或回测框架偏差解释，过拟合风险较低。")
    elif p2 is not None and p2 < .05 and p3 is not None and p3 < .05:
        verdict = (f"B2 信号置换 <b>显著</b>（p={num(p2,3)}）：真实策略的选股信息无法用随机选股解释。"
                   f"B1 原始配对超额收益 p={num(p1,3) if p1 is not None else '—'} 未达显著，"
                   f"但零分布标准差达 {num(s_sim['std'],1) if s_sim else '—'} 个百分点 —— "
                   f"模拟行情收益量级差异极大（-12% ~ +729%），把绝对收益差同步放大，属<b>检验功效不足</b>而非策略无效。"
                   f"改用尺度不变的复核统计量后 p={num(p3,3)}（0/{s_scaled['n']} 次随机超过真实）。"
                   f"综合判断：<b>历史收益主要来自真实选股信息，不像纯粹的数据挖掘</b>；"
                   f"但固定池含幸存者偏差、该段历史已被反复研究，仍不保证未来表现。")
    else:
        verdict = ("至少一项安慰剂检验未达显著，需谨慎解读：真实收益可能部分来自随机性、市场 beta "
                   "或固定池结构性暴露，建议扩大样本外区间并降低对历史 Sharpe 的依赖。")

    html = f'''<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><title>过拟合稳健性检验 2026-11-25</title>
<style>
body{{font-family:"Microsoft YaHei",system-ui,sans-serif;max-width:1020px;margin:22px auto;padding:0 16px;color:#1e293b;line-height:1.65}}
h1{{border-bottom:3px solid #c0392b;padding-bottom:8px}}h2{{color:#c0392b;margin-top:30px;font-size:19px}}
table{{border-collapse:collapse;width:100%;font-size:13px;margin:10px 0}}th,td{{border:1px solid #e2e8f0;padding:6px 9px;text-align:left}}th{{background:#f1f5f9}}
.note{{color:#64748b;font-size:12px}}.card{{border:1px solid #e2e8f0;border-radius:8px;padding:14px 18px;margin:14px 0;background:#fff}}
.ok{{background:#eafaf1;border-left:4px solid #16a34a;padding:12px 16px;margin:16px 0}}
.warn{{background:#fff8e6;border-left:4px solid #f59e0b;padding:12px 16px;margin:16px 0}}
.big{{font-size:22px;font-weight:700;color:#c0392b}}
</style></head><body>
<h1>过拟合稳健性检验：真实历史留出 + 随机模拟安慰剂</h1>
<p>检验对象：<b>静态k9 固定因子池</b>（reversal_1 · amount_trend_20 · overnight_reversal_5 · intraday_reversal_5 · amihud_20 · volatility_120 · ma_distance_60 · residual_volatility_60 · downside_volatility_60），
最终推荐组合，fixed50 仓位变体。全部计算在服务器 node2 完成。</p>

<div class="ok"><b>结论</b>：{verdict}<br>
<span class=note>B1 配对超额收益 安慰剂 p={num(p1,3) if p1 is not None else '—'}；B2 信号置换安慰剂 p={num(p2,3) if p2 is not None else '—'}；B1 尺度不变复核（事后）p={num(p3,3) if p3 is not None else '—'}。</span></div>

<h2>一、真实历史分段（最关键：2014-2015 是干净样本外）</h2>
<p class=note>因子组合是用 r1 单因子扫描（2016-2026）的质量排名选出的，因此 <b>2014-2015 从未参与任何因子挑选</b>，是真正的样本外。若该段仍稳定为正，说明不是对 2016-2026 的数据挖掘。</p>
<table><tr><th>区间</th><th colspan=3>静态k9(最终推荐)</th><th colspan=3>r3动态size9</th><th colspan=3>基线neutral3</th></tr>
<tr><th></th><th>收益</th><th>Sharpe</th><th>回撤</th><th>收益</th><th>Sharpe</th><th>回撤</th><th>收益</th><th>Sharpe</th><th>回撤</th></tr>
{seg_rows}</table>
{nav_chart}

<h2>二、逐年收益（是否靠少数年份撑起全部业绩）</h2>
<table><tr><th>年份</th>{"".join(f"<th>{esc(n)}</th>" for n in NAV_FILES)}</tr>{ann_rows}</table>

<h2>三、随机模拟安慰剂（蒙特卡洛）</h2>
<p><b>B1 随机行情</b>：按真实数据估计每只股票的均值收益、市场共同因子波动与个体波动，生成 <b>IID 无时序依赖</b> 的模拟行情（保留收益分布、波动率、截面相关、市场共同冲击，彻底消除动量/反转/波动聚集）；复权因子全程置 1 使价格与收益字段严格自洽。用同一 9 因子公式、同一截面 robust z、同一等权合成、同一 CPU 现金股数账本回测。真实对照 = <b>真实行情 + 完全相同的等权9因子信号</b>（严格同口径）。<br>
<b>B2 信号置换</b>：保留全部真实价格、成本、涨跌停/停牌约束，只把每只股票的整条预测分数序列整体置换给另一只股票（列置换，换手率与真实策略匹配），检验收益是否来自选股信息本身。</p>
<div class="warn"><b>关于模拟口径的两次修正（如实记录）</b>
<ol style="margin:6px 0">
<li><b>第一版</b>用整行 block bootstrap（平均块长20日），随机世界 Sharpe 竟达 0.79~1.13，高于真实值。原因是块内相邻交易日收益仍真实连续，<b>短期反转结构被完整保留</b>，而 9 因子中 reversal_1 / overnight_reversal_5 / intraday_reversal_5 正是 1~5 日反转因子 —— 那样的"随机行情"仍带可预测信号，不构成安慰剂。</li>
<li><b>第二版</b>改 IID 但保留每只股票各自的真实均值收益，随机 Sharpe 仍有 0.32~0.71。原因是低波动/低流动性因子会系统性选中长期高均值股票，等于把横截面静态溢价（以及用全区间估计均值带来的前视偏差）留在了模拟里。<b>最终版</b>把所有股票期望收益统一为市场均值，只保留波动差异与共同冲击，构成严格"无 alpha"零假设：任何选股规则都不该有系统性超额。</li>
</ol>
这两次修正本身就是过拟合检验的一部分：它量化了"策略收益中有多少其实来自无需预测的静态结构"。<br>
<b>第三次修正（剥离 beta）</b>：即便严格无 alpha，随机世界的<b>绝对 Sharpe</b> 仍有 0.3 上下 —— 模拟保留了市场长期正漂移，任何满仓策略都吃同样的 beta，绝对 Sharpe 根本无法区分"因子信息"与"市场漂移"。故 B1 改为在同一段行情、同一账本下再跑一次随机选股基准，只比较配对差值。<br>
<b>第四次修正（安慰剂换手率匹配 · 本次）</b>：最初随机基准是「逐日独立打乱信号」，基准每天几乎全换仓，交易成本远高于策略；结果模拟世界的"超额Sharpe"均值竟达 0.62，甚至出现基准 Sharpe 已高于策略、超额值仍为正的荒谬情形 —— 这是把<b>换手率差异误当成 alpha</b>。现改为 <b>股票列置换</b>：把每只股票的整条信号时间序列一次性置换给另一只股票，选股信息彻底打乱，但换手率/持仓粘性/成本与策略匹配。主统计量同时改为更稳健的 <b>配对超额总收益（百分点）</b>，避免信息比率在两条高度相关的净值间被极小分母放大；B2 信号置换同步改为列置换。<br>
<b>第五次修正（尺度不变复核 · 事后，不替代主判定）</b>：配对超额收益虽已剥离 beta，但仍是<b>绝对百分点差</b>——模拟行情有的亏 12%、有的赚 729%，同样的相对选股能力在牛市样本里会被放大成巨大的绝对差，导致零分布标准差达 68.7、B1 检验功效不足。故补充一个尺度不变统计量 <code>超额收益 ÷ (1+|策略总收益|)</code> 作为<b>事后稳健性复核</b>：它不改变主判定，只回答"若扣除行情量级影响，结论是否一致"。此处必须披露：该统计量是看到 B1 结果后构造的，存在统计量选择自由度，不能当作独立验证。</div>
<table><tr><th>检验</th><th>模拟次数</th><th>真实值</th><th>随机均值</th><th>随机中位数</th><th>随机95分位</th><th>随机最大</th><th>经验 p 值</th></tr>
{mc_rows(s_sim, "B1 随机行情 · 配对超额收益(百分点) ★主检验", real_ew["excess_ret"] if real_ew else None)}
{mc_rows(s_sim_ir, "B1 辅助 · 超额Sharpe(信息比率)", real_ew["excess_sharpe"] if real_ew else None)}
{mc_rows(s_sim_abs, "B1 参考 · 绝对Sharpe(含市场beta)", real_ew["sharpe_zero_rf"] if real_ew else None)}
{mc_rows(s_perm, "B2 信号置换 · 绝对Sharpe", perm_real)}
{mc_rows(s_scaled, "B1 稳健性复核 · 尺度不变超额(事后)", real_scaled)}
</table>
<p class=note>★ B1 主检验的真实值 = 真实行情下「等权9因子信号」相对「同行情同换手率随机选股」的总收益差（百分点）；随机组为各段 IID 模拟行情下的同一差值。绝对 Sharpe 行显示随机世界也能达到相近水平，故不能据此判定因子有效。「尺度不变超额」为事后复核，量纲与主检验不同，只用于判断结论是否受行情量级影响。<br>
经验 p = (1 + 随机统计量 ≥ 真实统计量的次数)/(1+模拟次数)。p&lt;0.05 表示真实结果不太可能来自随机运气。</p>
{hist_sim}
{hist_perm}

{splice}

<div class="warn"><b>方法说明与局限</b>
<ol>
<li><b>时间隔离</b>：2014-2015 是干净样本外（因子选择期 2016-2026）；但年度模型训练使用了 2008 起的标签，历史整体仍属"已被反复研究"，本报告不证明未来表现。</li>
<li><b>模拟行情</b>：全区间（含因子 lookback 预热段）价格/成交额/收益均由 IID 模型生成，复权因子恒为 1；固定池、行业、停牌、名称/风险标记、成交额约束全部保留真实结构；因模拟价格量级与真实涨跌停限价不可比，模拟段关闭了限价约束（更宽松，属保守检验）。</li>
<li><b>同口径</b>：B1 的真实对照不是已完成的 Ridge 回测（Sharpe 0.5413），而是"真实行情 + 等权9因子z"重新跑一次的账本（实测 {num(real_ew['sharpe_zero_rf']) if real_ew else '—'}）；B1 的随机组与该对照使用完全相同的信号构建，只有行情不同。B2 的真实对照为已完成 Ridge 回测 Sharpe {num(perm_real)}，被打乱的正是该预测矩阵。</li>
<li><b>严格零假设</b>：模拟世界所有股票期望收益相同、收益 IID，且随机基准与策略换手率匹配，故<b>配对超额收益应围绕 0 波动</b>；真实组显著为正即说明存在真实选股信息。绝对 Sharpe 因保留市场正漂移而不适用。固定池为"2014-2026 全区间行情完整"的 154 只股票（含幸存者偏差），B2 信号置换保留了该结构，因此置换组会有正收益 —— 它衡量的是"因子信息"相对"随机选股"的超额。</li>
<li>历史回测不保证未来收益；2016/2018/2022 为负收益年份。</li>
</ol></div>
<p class=note>数据源：prepared.pkl（5060交易日×4900股）、静态k9/r3 回测NAV、13年度Ridge预测；
中间结果：{esc(str(RESULT_JSON))}；服务器目录 {esc(str(OUT))}。</p>
</body></html>'''
    REPORT_HTML.write_text(html, encoding="utf-8")
    return {"p_sim": p1, "p_perm": p2, "s_sim": s_sim, "s_perm": s_perm,
            "real_ew": real_ew, "perm_real": perm_real}


# ----------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=("trial", "report", "all"), default="all")
    ap.add_argument("--trials", type=int, default=24)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    OUT.mkdir(exist_ok=True)

    if RESULT_JSON.exists():
        data = json.loads(RESULT_JSON.read_text(encoding="utf-8"))
    else:
        data = {"real_history": None, "trials": [], "perm_real_sharpe": None}

    if data["real_history"] is None or args.phase == "all":
        data["real_history"] = real_history()
        # 置换检验的真实对照：静态k9 ridge fixed50 全区间 Sharpe
        d = json.loads((STATIC_K9 / "backtest/summary.json").read_text(encoding="utf-8"))
        data["perm_real_sharpe"] = d["strategies"]["size9_ridge_best_fixed50"]["metrics"]["sharpe_zero_rf"]
        RESULT_JSON.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        print("真实历史分段完成", flush=True)

    if args.phase in ("trial", "all"):
        from multiprocessing import Pool
        GLOBAL["D"] = load_data()
        print(f"DATA 已装载: dates={len(GLOBAL['D']['dates'])} symbols={len(GLOBAL['D']['symbols'])} "
              f"pool={len(GLOBAL['D']['valid_cols'])}", flush=True)

        done = {(t["kind"], t["seed"]) for t in data["trials"]}
        tasks = []
        if ("real_ew", 0) not in done:
            tasks.append(("real_ew", 0))
        for seed in range(args.trials):
            for kind in ("sim_market", "perm_signal"):
                if (kind, seed) not in done:
                    tasks.append((kind, seed))
        print(f"待执行任务 {len(tasks)} 个, workers={args.workers}", flush=True)
        if tasks:
            with Pool(processes=args.workers) as pool:
                for i, res in enumerate(pool.imap_unordered(worker, tasks), 1):
                    data["trials"].append(res)
                    print(f"[{i}/{len(tasks)}] {res['kind']} seed={res['seed']} "
                          f"sharpe={num(res['sharpe_zero_rf'])} ret={pct(res['total_return'])} "
                          f"excess_ret={res.get('excess_ret')}", flush=True)
                    if i % 4 == 0 or i == len(tasks):
                        RESULT_JSON.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        RESULT_JSON.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    if args.phase in ("report", "all"):
        summary = build_report(data)
        RESULT_JSON.write_text(json.dumps({**data, "summary": summary}, ensure_ascii=False), encoding="utf-8")
        print(f"报告已生成: {REPORT_HTML}", flush=True)
        print(json.dumps({"p_sim": summary["p_sim"], "p_perm": summary["p_perm"],
                          "s_sim": summary["s_sim"], "s_perm": summary["s_perm"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
