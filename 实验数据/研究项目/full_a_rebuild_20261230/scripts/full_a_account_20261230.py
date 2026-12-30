#!/usr/bin/env python3
"""基于既有50因子缓存的A股小资金组合搜索与逐笔现金账本。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import itertools
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import re
import tempfile

import numpy as np
import pandas as pd

import combo_execution_20261125 as engine
import factor_catalog_20261125 as catalog_module
from backtest_combo_20261125 import validate_ledger
from full_a_panel import prepare_full_a_panel
from scipy.stats import rankdata as _scipy_rankdata

CAPITALS = (10_000, 30_000, 50_000, 100_000, 200_000)
CAPITAL_PROFILES = {
    10_000: {"top_n": 5, "max_weight": 0.20},
    30_000: {"top_n": 8, "max_weight": 0.20},
    50_000: {"top_n": 10, "max_weight": 0.20},
    100_000: {"top_n": 12, "max_weight": 0.20},
    200_000: {"top_n": 20, "max_weight": 0.20},
}
TRAIN_YEARS = tuple(range(2014, 2022))
VALIDATION_YEARS = (2022, 2023)
EXECUTION_START = "20240101"
EXECUTION_END = "20261104"
SEARCH_SEED = 20261209

_SCREEN = {}
_BACKTEST = {}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def hash_panel(path: Path) -> str:
    path = Path(path)
    if path.is_file():
        return sha256(path)
    require(path.is_dir(), "行情面板路径不存在：" + str(path))
    digest = hashlib.sha256()
    for item in sorted((entry for entry in path.iterdir() if entry.is_file()), key=lambda entry: entry.name):
        digest.update(item.name.encode("utf-8"))
        digest.update(bytes([0]))
        digest.update(sha256(item).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_json(path: Path, value):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(engine.json_safe(value), stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_csv(path: Path, frame: pd.DataFrame):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    frame.to_csv(temporary, index=False, encoding="utf-8-sig")
    os.replace(temporary, path)


def rank_average(values: np.ndarray) -> np.ndarray:
    """1-based平均秩，NaN保持NaN（与旧实现逐位等价，scipy加速）。"""
    values = np.asarray(values, dtype=np.float64)
    result = np.full(values.shape, np.nan, dtype=np.float64)
    valid = np.flatnonzero(np.isfinite(values))
    if not len(valid):
        return result
    result[valid] = _scipy_rankdata(values[valid], method="average")
    return result


def rank_ic(scores: np.ndarray, returns: np.ndarray, eligible: np.ndarray) -> float | None:
    valid = np.asarray(eligible, dtype=bool) & np.isfinite(scores) & np.isfinite(returns)
    if int(valid.sum()) < 5:
        return None
    x = rank_average(scores[valid])
    y = rank_average(returns[valid])
    x -= x.mean()
    y -= y.mean()
    denom = float(np.sqrt(np.dot(x, x) * np.dot(y, y)))
    if denom <= 0 or not np.isfinite(denom):
        return None
    return float(np.dot(x, y) / denom)


def candidate_key(indices: tuple[int, ...], names: list[str]) -> str:
    return "+".join(names[index] for index in indices)


def make_candidates(catalog: list[dict], max_candidates: int, seed: int,
                    excluded: set[str] | None = None) -> list[dict]:
    """固定随机种子抽样1-3因子组合；跳过此前批次已试的组合。"""
    names = [item["id"] for item in catalog]
    families = [item["family"] for item in catalog]
    excluded = excluded or set()
    all_singles = [(index,) for index in range(len(catalog)) if names[index] not in excluded]
    all_pairs = [item for item in itertools.combinations(range(len(catalog)), 2)
                 if families[item[0]] != families[item[1]] and candidate_key(item, names) not in excluded]
    all_triples = [item for item in itertools.combinations(range(len(catalog)), 3)
                   if len({families[index] for index in item}) == 3 and candidate_key(item, names) not in excluded]
    require(max_candidates >= len(all_singles), "max-candidates至少要覆盖此前未试过的单因子")
    rng = np.random.default_rng(seed)
    remaining = max_candidates - len(all_singles)
    selected: list[tuple[int, ...]] = list(all_singles)
    # 组合规模均衡：先保留全部单因子，再尽量覆盖跨族双因子，余量给三因子。
    pair_budget = min(len(all_pairs), max(0, int(remaining * 0.35)))
    if pair_budget:
        chosen = rng.choice(len(all_pairs), size=pair_budget, replace=False)
        selected.extend(all_pairs[int(index)] for index in sorted(chosen))
    remaining = max_candidates - len(selected)
    if remaining:
        triple_budget = min(len(all_triples), remaining)
        if triple_budget == len(all_triples):
            selected.extend(all_triples)
        elif triple_budget:
            chosen = rng.choice(len(all_triples), size=triple_budget, replace=False)
            selected.extend(all_triples[int(index)] for index in sorted(chosen))
    # 若三因子候选不足，回填未抽到的跨族双因子。
    if len(selected) < max_candidates:
        already = set(selected)
        for item in all_pairs:
            if item not in already:
                selected.append(item)
                if len(selected) == max_candidates:
                    break
    if len(selected) < max_candidates:
        already = set(selected)
        for item in all_triples:
            if item not in already:
                selected.append(item)
                if len(selected) == max_candidates:
                    break
    require(len(selected) == max_candidates,
            f"排除既有候选后剩余组合不足：请求{max_candidates}，仅{len(selected)}")
    result = [{"indices": list(indices), "id": candidate_key(indices, names),
               "factor_ids": [names[index] for index in indices],
               "families": [families[index] for index in indices]} for indices in selected]
    require(len(result) == len({tuple(row["indices"]) for row in result}), "因子候选存在重复")
    return result


@contextmanager
def exclusive_lock(path: Path):
    """同一输出目录只允许一个主进程，异常退出后由操作系统释放锁。"""
    import msvcrt

    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise ValueError(f"该实验目录正在运行：{path.parent}") from error
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def save_npy(path: Path, array: np.ndarray):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as stream:
        np.save(stream, array, allow_pickle=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _screen_init(score_cube_path: str, eligible_path: str, forward_path: str,
                 dates: list[str], train_positions: list[int], validation_positions: list[int],
                 stride: int):
    global _SCREEN
    _SCREEN = {
        "scores": np.load(score_cube_path, mmap_mode="r", allow_pickle=False),
        "eligible": np.load(eligible_path, mmap_mode="r", allow_pickle=False),
        "forward": np.load(forward_path, mmap_mode="r", allow_pickle=False),
        "dates": dates,
        "train": np.asarray(train_positions, dtype=np.int64),
        "validation": np.asarray(validation_positions, dtype=np.int64),
    }


def _score_signal(indices: list[int], position: int) -> np.ndarray:
    cube = _SCREEN["scores"]
    factors = np.asarray(cube[indices, position, :], dtype=np.float64)
    finite = np.isfinite(factors)
    count = finite.sum(axis=0)
    threshold = int(math.ceil(0.8 * len(indices)))
    totals = np.where(finite, factors, 0.0).sum(axis=0)
    score = np.divide(totals, float(len(indices)), out=np.full(totals.shape, np.nan), where=count >= threshold)
    score[~_SCREEN["eligible"][position]] = np.nan
    return score


def _candidate_stats(candidate: dict) -> dict:
    rows = {"train": [], "validation": []}
    for name, positions in (("train", _SCREEN["train"]), ("validation", _SCREEN["validation"])):
        for position in positions:
            score = _score_signal(candidate["indices"], int(position))
            value = rank_ic(score, _SCREEN["forward"][position], _SCREEN["eligible"][position])
            if value is not None:
                rows[name].append(value)
    result = dict(candidate)
    for name, values in rows.items():
        result[name + "_ic_observations"] = len(values)
        result[name + "_mean_rank_ic"] = float(np.mean(values)) if values else None
        result[name + "_std_rank_ic"] = float(np.std(values, ddof=1)) if len(values) > 1 else None
        result[name + "_positive_ic_fraction"] = float(np.mean(np.asarray(values) > 0)) if values else None
        result[name + "_rank_ic_ir"] = (float(np.mean(values) / np.std(values, ddof=1))
                                         if len(values) > 1 and np.std(values, ddof=1) > 0 else None)
    train_ic = result["train_mean_rank_ic"]
    validation_ic = result["validation_mean_rank_ic"]
    result["selection_score"] = (min(train_ic, validation_ic) - 0.25 * abs(train_ic - validation_ic)
                                 if train_ic is not None and validation_ic is not None else None)
    return result


def _screen_chunk(candidates: list[dict]) -> list[dict]:
    return [_candidate_stats(candidate) for candidate in candidates]


def prepare_inputs(args):
    scores_dir = args.scores_dir
    universe_dir = args.universe_dir
    manifest = read_json(scores_dir / "scores_manifest.json")
    identity = read_json(scores_dir / "identity.json")
    catalog = catalog_module.catalog()
    names = [item["id"] for item in catalog]
    require(manifest.get("identity") == identity, "评分manifest与identity文件不一致")
    require(manifest.get("dtype") == "float32" and manifest.get("full_prepared_axis") is True,
            "评分manifest精度或full_prepared_axis标记不符")
    require([item.get("id") for item in manifest.get("factors", [])] == names,
            "评分manifest与固定50因子catalog顺序不一致")
    require(identity.get("catalog_source_sha256") == sha256(Path(catalog_module.__file__)),
            "本地catalog源码与评分锁定哈希不一致")
    require(identity.get("catalog") == catalog, "评分identity中因子定义/方向与本地冻结catalog不符")
    require(identity.get("universe_report_sha256") == sha256(universe_dir / "report.json"),
            "评分与当前资格报告来源不一致")
    for filename in ("dates.json", "symbols.json"):
        require(sha256(scores_dir / filename) == manifest["axes"][filename[:-5] + "_sha256"],
                "评分完整轴SHA不符：" + filename)
    dates = read_json(scores_dir / "dates.json")
    symbols = read_json(scores_dir / "symbols.json")
    require(dates[0] == "20060104" and dates[-1] == "20261104" and len(dates) == 5060,
            "评分日期轴未覆盖协议历史范围")
    require(len(symbols) > 0 and len(set(symbols)) == len(symbols), "评分证券轴不符")
    require(manifest.get("shape") == [len(dates), len(symbols)], "评分manifest形状与日期/证券轴长度不符")

    report = read_json(universe_dir / "report.json")
    require(report.get("status") == "ready" and not report.get("blocking_reasons"), "证券资格报告未ready")
    require(report.get("status_source") == "local_rebuilt_full_a_20261230" and report.get("st_filter_applied") is True,
            "资格报告来源或ST口径发生变化")
    require(identity.get("eligible_sha256") == report.get("outputs", {}).get("eligible.npy", {}).get("sha256"),
            "评分与资格eligible矩阵来源不一致")
    for filename, details in report.get("outputs", {}).items():
        require(sha256(universe_dir / filename) == details["sha256"], "资格文件SHA不符：" + filename)
    universe_dates = read_json(universe_dir / "dates.json")
    universe_symbols = read_json(universe_dir / "symbols.json")
    require(universe_dates == dates and universe_symbols == symbols, "资格日期/证券轴与评分缓存不一致")
    keep = np.load(universe_dir / "keep.npy", mmap_mode="r", allow_pickle=False)
    require(keep.dtype == np.bool_ and keep.shape == (len(symbols),), "资格keep数组轴或类型不符")
    selected_columns = np.flatnonzero(keep)
    selected_symbols = [symbols[index] for index in selected_columns]
    require(len(selected_symbols) == len(symbols),
            "全A重建的keep应包含全部证券，以供从共享宽矩阵加载")
    data = prepare_full_a_panel(args.panel, dates, symbols, universe_dir / "eligible.npy",
                                universe_dir / "risk_excluded.npy", universe_dir / "name_known.npy",
                                start=EXECUTION_START)
    require(list(map(str, data["dates"])) == dates, "行情面板日期轴与评分缓存不一致")
    require(list(map(str, data["symbols"])) == selected_symbols, "行情证券轴与资格keep顺序不一致")

    score_cube_path = args.output_dir / "scores_selected_full_a.npy"
    score_cube = np.lib.format.open_memmap(score_cube_path, mode="w+", dtype=np.float32,
                                           shape=(len(names), len(dates), len(selected_columns)))
    factor_lookup = {entry["id"]: entry for entry in manifest["factors"]}
    for factor_index, name in enumerate(names):
        entry = factor_lookup[name]
        score_path = scores_dir / entry["score_file"]
        audit_path = scores_dir / entry["audit_file"]
        audit = read_json(audit_path)
        require(audit.get("identity") == dict(identity, axes=manifest["axes"])
                and audit.get("spec") == catalog[factor_index]
                and audit.get("score_file") == entry.get("score_file")
                and audit.get("direction_application_count") == 1,
                "因子评分审计定义、来源或方向不一致：" + name)
        require(sha256(score_path) == audit["score_sha256"], "因子评分矩阵SHA不符：" + name)
        values = np.load(score_path, mmap_mode="r", allow_pickle=False)
        require(values.dtype == np.float32 and values.shape == (len(dates), len(symbols)),
                "因子矩阵轴/类型错误：" + name)
        score_cube[factor_index] = values[:, selected_columns]
        values._mmap.close()
    score_cube.flush()

    selected_adj_open = data["adj_open"].to_numpy(dtype=np.float64, copy=False)
    forward = np.full(selected_adj_open.shape, np.nan, dtype=np.float32)
    with np.errstate(divide="ignore", invalid="ignore"):
        forward[:-21] = (selected_adj_open[21:] / selected_adj_open[1:-20] - 1.0).astype(np.float32)
    forward[~np.isfinite(forward)] = np.nan
    forward_path = args.output_dir / "forward20_selected_full_a.npy"
    save_npy(forward_path, forward)
    eligibility_path = args.output_dir / "eligible_selected_full_a.npy"
    save_npy(eligibility_path, data["pool"].to_numpy(dtype=bool))
    return {"data": data, "dates": dates, "symbols": symbols, "selected_columns": selected_columns,
            "selected_symbols": selected_symbols, "catalog": catalog, "score_cube_path": score_cube_path,
            "forward_path": forward_path, "eligibility_path": eligibility_path,
            "score_cube": score_cube, "forward": forward, "eligible": data["pool"].to_numpy(dtype=bool),
            "manifest": manifest, "universe_report": report}


def sample_positions(dates: list[str], years: tuple[int, ...], stride: int) -> list[int]:
    first_year, last_year = years[0], years[-1]
    lower = f"{first_year}0101"
    upper = f"{last_year}1231"
    # 20-session label runs from the first executable open (t+1) to t+21;
    # keep the entire label inside its assigned train/validation window.
    positions = [index for index in range(len(dates) - 21)
                 if dates[index + 1] >= lower and dates[index + 21] <= upper]
    return positions[::stride]


def diverse_shortlist(rows: list[dict], count: int) -> list[dict]:
    valid = [row for row in rows if row.get("train_mean_rank_ic") is not None
             and row.get("validation_mean_rank_ic") is not None
             and row["train_mean_rank_ic"] > 0 and row["validation_mean_rank_ic"] > 0]
    valid.sort(key=lambda row: (row["selection_score"], row["validation_mean_rank_ic"],
                                row["train_mean_rank_ic"]), reverse=True)
    result = []
    for row in valid:
        factors = set(row["factor_ids"])
        if all(len(factors & set(item["factor_ids"])) / len(factors | set(item["factor_ids"])) < 0.8
               for item in result):
            result.append(row)
        if len(result) >= count:
            break
    return result


def combination_signal(cube: np.ndarray, indices: list[int], eligible: np.ndarray) -> np.ndarray:
    values = np.asarray(cube[indices], dtype=np.float32)
    finite = np.isfinite(values)
    count = finite.sum(axis=0)
    threshold = int(math.ceil(0.8 * len(indices)))
    total = np.where(finite, values, 0.0).sum(axis=0, dtype=np.float32)
    score = np.divide(total, float(len(indices)), out=np.full(total.shape, np.nan, dtype=np.float32), where=count >= threshold)
    score[~eligible] = np.nan
    return score


def rebalance_positions(dates: list[str], start: str, cadence: int) -> np.ndarray:
    first_execution = next((i for i, date in enumerate(dates) if date >= start), None)
    require(first_execution is not None and first_execution > 0, "调仓起始日缺少前一交易日信号")
    positions = [position for position in range(first_execution - 1, len(dates) - 1)
                 if dates[position + 1] <= EXECUTION_END and (position + 1 - first_execution) % cadence == 0]
    return np.asarray(positions, dtype=np.int64)


def _run_backtest_case(task: dict) -> dict:
    state = _BACKTEST
    data = state["data"]
    candidate = task["candidate"]
    capital = task["capital"]
    profile = CAPITAL_PROFILES[capital]
    local = dict(data)
    signal = np.full((len(state["dates"]), len(state["symbols"])), np.nan, dtype=np.float32)
    rebalance = state["rebalance_positions"]
    for position in rebalance:
        signal[position] = combination_signal(state["score_cube"][:, position, :],
                                              candidate["indices"], state["eligible"][position])
    local["combo_score"] = pd.DataFrame(signal, index=data["dates"], columns=data["symbols"])
    engine.MAX_WEIGHT = profile["max_weight"]
    engine.COMMISSION_RATE = state["commission_rate"]
    engine.MIN_COMMISSION = state["minimum_commission"]
    engine.SLIPPAGE = state["slippage"]
    engine.PARTICIPATION = state["participation"]
    result, frame = engine.run_strategy(local, "composite_event", top_n=profile["top_n"],
                                        sell_tax=state["sell_tax"], initial_cash=float(capital),
                                        signal_key="combo_score")
    require(result.get("status") == "ok", "现金账本执行失败：" + str(result))
    orders = result.pop("order_ledger")
    validation = validate_ledger(result, frame, orders, float(capital), state["sell_tax"])
    key = task["case_id"]
    nav_path = state["output_dir"] / "nav" / (key + ".csv")
    orders_path = state["output_dir"] / "orders" / (key + ".csv")
    atomic_csv(nav_path, frame)
    order_columns = ["date", "signal_date", "ts_code", "side", "quantity", "execution_price", "gross",
                     "commission", "sell_tax", "cash_after", "shares_after", "forced_eligibility_exit",
                     "execution_status_known", "execution_risk_excluded"]
    atomic_csv(orders_path, pd.DataFrame(orders, columns=order_columns))
    result.update(case_id=key, candidate_id=candidate["id"], factor_ids=candidate["factor_ids"],
                  families=candidate["families"], capital_cny=capital, top_n=profile["top_n"],
                  per_stock_cap=profile["max_weight"], rebalance_every_sessions=state["rebalance_every"],
                  start=str(frame.date.iloc[0]), end=str(frame.date.iloc[-1]),
                  nav_csv=nav_path.name, nav_sha256=sha256(nav_path),
                  orders_csv=orders_path.name, orders_sha256=sha256(orders_path),
                  ledger_validation=validation)
    return result


def _backtest_init(state):
    global _BACKTEST
    _BACKTEST = state
    engine.MAX_WEIGHT = 0.20
    engine.COMMISSION_RATE = state["commission_rate"]
    engine.MIN_COMMISSION = state["minimum_commission"]
    engine.SLIPPAGE = state["slippage"]
    engine.PARTICIPATION = state["participation"]


def add_daily_screen(records: list[dict], output_dir: Path):
    atomic_csv(output_dir / "candidate_screen.csv", pd.DataFrame(records))


def write_html(output_dir: Path, summary: dict):
    esc = lambda value: (str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                         .replace('"', "&quot;"))
    pct = lambda value: "—" if value is None else f"{float(value):.2%}"
    rows = []
    for item in summary["cases"]:
        metric = item["metrics"]
        rows.append(f"<tr><td>{esc(item['candidate_id'])}</td><td>{item['capital_cny']:,}</td>"
                    f"<td>{pct(metric['total_return'])}</td><td>{pct(metric['annual_return'])}</td>"
                    f"<td>{pct(metric['max_drawdown'])}</td><td>{metric['sharpe_zero_rf'] if metric['sharpe_zero_rf'] is not None else '—'}</td>"
                    f"<td>{item['costs']['orders']}</td><td>{item['costs']['commission']:,.2f}</td>"
                    f"<td>{item['final_cash']:,.2f}</td></tr>")
    screen_rows = []
    for item in summary["shortlist"]:
        screen_rows.append(f"<tr><td>{esc(item['id'])}</td><td>{len(item['factor_ids'])}</td>"
                           f"<td>{pct(item['train_mean_rank_ic'])}</td><td>{pct(item['validation_mean_rank_ic'])}</td>"
                           f"<td>{pct(item['selection_score'])}</td><td>{esc(', '.join(item['families']))}</td></tr>")
    document = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>A股小资金组合搜索审计报告</title>
<style>body{{margin:0;background:#f3f6f8;color:#18212b;font:15px/1.65 "Microsoft YaHei",Arial,sans-serif}}main{{max-width:1200px;margin:auto;padding:28px}}h1{{font-size:28px}}h2{{margin-top:32px}}.card{{background:#fff;border:1px solid #d8dee5;border-radius:8px;padding:18px;margin:16px 0}}.warn{{border-left:4px solid #a66a00;background:#fff7e3;padding:14px}}.scroll{{overflow:auto}}table{{border-collapse:collapse;width:100%;min-width:860px;font-size:13px;background:white}}th,td{{text-align:left;padding:9px;border-bottom:1px solid #d8dee5}}th{{background:#e9eef1}}code{{overflow-wrap:anywhere}}</style><main>
<h1>¥1万—¥20万 A股因子组合搜索与账本审计</h1>
<section class="card"><b>状态：{esc(summary['status'])}</b><p>组合候选 {summary['candidate_count']:,} 个；训练段 {summary['train_period']}，验证段 {summary['validation_period']}；入围 {len(summary['shortlist'])} 个；资金账本案例 {len(summary['cases'])} 个。执行窗口：{summary['execution_period']}。</p><p>候选使用缓存中已应用固定方向并标准化的因子评分；1—3个不同因子族成员等权合成。现金账本按T收盘信号、T+1开盘执行，按每20个交易日调仓，计入整手、最低佣金、滑点和卖出税费。</p></section>
<section class="card warn"><b>研究限制</b><ul>{''.join('<li>'+esc(x)+'</li>' for x in summary['limitations'])}</ul></section>
<h2>候选筛选</h2><div class="card scroll"><table><thead><tr><th>候选因子</th><th>因子数</th><th>训练Rank IC</th><th>验证Rank IC</th><th>稳健排序分</th><th>因子族</th></tr></thead><tbody>{''.join(screen_rows)}</tbody></table></div>
<h2>资金分档现金账本</h2><div class="card scroll"><table><thead><tr><th>策略</th><th>本金(¥)</th><th>累计净收益</th><th>按252日折算年化</th><th>最大回撤</th><th>零无风险夏普</th><th>订单数</th><th>佣金(¥)</th><th>期末现金(¥)</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<section class="card"><h2>数据与复现身份</h2><p>来源：本地股票数据库只读导出的全A股日线矩阵（Tushare ts_daily/ts_adj_factor/ts_daily_basic/ts_stk_limit/ts_suspend_d），50因子float32全市场评分矩阵及全A资格缓存；不再使用154只完整性筛选。评分日期轴：2006-01-04—2026-11-04；执行区间：{summary['execution_period']}。</p><p>行情SHA-256：<code>{summary['identity']['panel_sha256']}</code></p><p>评分manifest SHA-256：<code>{summary['identity']['score_manifest_sha256']}</code></p><p>资格报告SHA-256：<code>{summary['identity']['universe_report_sha256']}</code></p><p>完整试验记录、逐日净值和逐笔订单位于同目录；每个账本均执行独立现金、持仓、指标重放验证。</p></section>
<footer>仅为历史研究实验，不是收益承诺或实盘买卖清单。免责声明：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。</footer>
</main></html>'''
    path = output_dir / "report.html"
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(document, encoding="utf-8")
    os.replace(temporary, path)
    return path


def _candidate_file_ids(path: Path) -> set[str]:
    with Path(path).open("r", encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        require("id" in (rows.fieldnames or []), "去重候选文件缺少id列：" + str(path))
        return {row["id"] for row in rows if row.get("id")}


def _save_case_result(result: dict, output_dir: Path):
    case_dir = output_dir / "cases"
    case_dir.mkdir(exist_ok=True)
    path = case_dir / (result["case_id"] + ".json")
    if path.exists():
        prior = read_json(path)
        require(prior.get("nav_sha256") == result.get("nav_sha256")
                and prior.get("orders_sha256") == result.get("orders_sha256"),
                "续跑case结果身份变化，拒绝覆盖：" + result["case_id"])
        return
    atomic_json(path, result)


def _load_case_results(output_dir: Path, expected_ids: set[str], sell_tax: float) -> list[dict]:
    result = []
    case_dir = output_dir / "cases"
    for case_id in sorted(expected_ids):
        path = case_dir / (case_id + ".json")
        if not path.is_file():
            continue
        item = read_json(path)
        require(item.get("case_id") == case_id, "case checkpoint标识错位：" + str(path))
        for kind, folder in (("nav", "nav"), ("orders", "orders")):
            artifact = output_dir / folder / item[kind + "_csv"]
            require(artifact.is_file() and sha256(artifact) == item[kind + "_sha256"],
                    "case checkpoint产物缺失或SHA不符：" + str(artifact))
        frame = pd.read_csv(output_dir / "nav" / item["nav_csv"], dtype={"date": str})
        orders = pd.read_csv(output_dir / "orders" / item["orders_csv"],
                             dtype={"date": str, "signal_date": str, "ts_code": str}).to_dict("records")
        replay = validate_ledger(item, frame, orders, float(item["capital_cny"]), sell_tax)
        require(replay["passed"], "已完成账本续跑复核失败：" + case_id)
        item["ledger_validation"] = replay
        result.append(item)
    return result


def run(args):
    require(args.output_dir.parent.is_dir(), "输出目录的父目录必须已存在：" + str(args.output_dir.parent))
    args.output_dir.mkdir(exist_ok=True)
    with exclusive_lock(args.output_dir / ".run.lock"):
        return _run_locked(args)


def _run_locked(args):
    require(args.workers >= 1 and args.max_candidates >= 1 and args.shortlist >= 1,
            "workers/max-candidates/shortlist参数非法")
    excluded_ids = set()
    exclusion_files = []
    for source in args.exclude_candidate_file:
        require(source.is_file(), "去重候选文件不存在：" + str(source))
        excluded_ids.update(_candidate_file_ids(source))
        exclusion_files.append({"path": str(source.resolve()), "sha256": sha256(source)})
    run_identity_path = args.output_dir / "run_identity.json"
    panel_hash = hash_panel(args.panel)
    identity = {
        "script_sha256": sha256(Path(__file__)),
        "engine_sha256": sha256(Path(engine.__file__)),
        "validator_sha256": sha256(Path(validate_ledger.__code__.co_filename)),
        "runtime": {"numpy": np.__version__, "pandas": pd.__version__},
        "panel_sha256": panel_hash,
        "scores_manifest_sha256": sha256(args.scores_dir / "scores_manifest.json"),
        "universe_report_sha256": sha256(args.universe_dir / "report.json"),
        "exclusion_files": exclusion_files,
        "seed": args.seed, "max_candidates": args.max_candidates,
        "shortlist": args.shortlist, "sample_stride": args.sample_stride,
        "rebalance_every": args.rebalance_every,
        "commission_rate": args.commission_rate, "minimum_commission": args.minimum_commission,
        "slippage": args.slippage, "sell_tax": args.sell_tax, "participation": args.participation,
    }
    if run_identity_path.exists():
        receipt = read_json(run_identity_path)
        require(receipt["identity"] == identity, "续跑参数或输入身份与原实验不同，拒绝混合结果")
        started = receipt["started_utc"]
    else:
        require({p.name for p in args.output_dir.iterdir()} <= {".run.lock"},
                "输出目录已有未登记产物，不能将其当作新实验目录")
        started = datetime.now(timezone.utc).isoformat()
        atomic_json(run_identity_path, {"identity": identity, "started_utc": started})
    for folder in ("nav", "orders", "cases", "screen_cases"):
        (args.output_dir / folder).mkdir(exist_ok=True)
    prepared = prepare_inputs(args)
    catalog = prepared["catalog"]
    candidates = make_candidates(catalog, args.max_candidates, args.seed, excluded=excluded_ids)
    dates = prepared["dates"]
    train_positions = sample_positions(dates, TRAIN_YEARS, args.sample_stride)
    validation_positions = sample_positions(dates, VALIDATION_YEARS, args.sample_stride)
    require(len(train_positions) >= 100 and len(validation_positions) >= 30, "训练或验证有效截面不足")

    context = mp.get_context("spawn")
    # Fixed shard boundaries permit resuming with a different worker count.
    chunks = [candidates[index:index + 32] for index in range(0, len(candidates), 32)]
    screen_args = (str(prepared["score_cube_path"]), str(prepared["eligibility_path"]),
                   str(prepared["forward_path"]), dates, train_positions, validation_positions, args.sample_stride)
    screen_results, pending = [], {}
    for index, chunk in enumerate(chunks):
        path = args.output_dir / "screen_cases" / f"{index:05d}.json"
        if path.is_file():
            rows = read_json(path)
            for row, candidate in zip(rows, chunk, strict=True):
                require(all(row.get(key) == value for key, value in candidate.items()),
                        f"筛选检查点候选不匹配：{path.name}")
            screen_results.extend(rows)
        else:
            pending[path] = chunk
    reused_candidates = len(screen_results)
    if pending:
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=context,
                                 initializer=_screen_init, initargs=screen_args) as executor:
            futures = {executor.submit(_screen_chunk, chunk): path for path, chunk in pending.items()}
            for future in as_completed(futures):
                rows = future.result()
                atomic_json(futures[future], rows)
                screen_results.extend(rows)
    require(len(screen_results) == len(candidates), "组合筛选结果数量与试验数不符")
    screen_results.sort(key=lambda row: row["id"])
    add_daily_screen(screen_results, args.output_dir)
    shortlist = diverse_shortlist(screen_results, args.shortlist)
    require(shortlist, "没有候选在训练与验证窗口同时取得正Rank IC；不应强行生成策略榜单")

    baseline_names = ("reversal_20", "bp", "amihud_20")
    name_to_index = {item["id"]: index for index, item in enumerate(catalog)}
    baseline = {"id": "baseline_reversal20_bp_amihud20",
                "indices": [name_to_index[name] for name in baseline_names],
                "factor_ids": list(baseline_names),
                "families": [catalog[name_to_index[name]]["family"] for name in baseline_names]}
    cases_to_run = []
    evaluated_candidates = [baseline] + shortlist
    for index, candidate in enumerate(evaluated_candidates):
        for capital in CAPITALS:
            case_id = f"c{index:02d}_cap{capital}"
            cases_to_run.append({"case_id": case_id, "candidate": candidate, "capital": capital})
    ledger_identity = {
        "run_identity": identity,
        "candidate_ids": [item["id"] for item in candidates],
        "shortlist": [item["id"] for item in shortlist],
        "cases": cases_to_run,
    }
    ledger_identity_path = args.output_dir / "ledger_identity.json"
    if ledger_identity_path.exists():
        require(read_json(ledger_identity_path) == ledger_identity,
                "续跑候选或账本任务与既有实验不同，拒绝混合结果")
    else:
        atomic_json(ledger_identity_path, ledger_identity)
    rebalance = rebalance_positions(dates, EXECUTION_START, args.rebalance_every)
    backtest_state = {"data": prepared["data"], "dates": dates, "symbols": prepared["selected_symbols"],
                      "score_cube": prepared["score_cube"], "eligible": prepared["eligible"],
                      "rebalance_positions": rebalance, "output_dir": args.output_dir,
                      "commission_rate": args.commission_rate, "minimum_commission": args.minimum_commission,
                      "slippage": args.slippage, "participation": args.participation,
                      "sell_tax": args.sell_tax, "rebalance_every": args.rebalance_every}
    expected_case_ids = {task["case_id"] for task in cases_to_run}
    ledger_results = _load_case_results(args.output_dir, expected_case_ids, args.sell_tax)
    finished_ids = {item["case_id"] for item in ledger_results}
    pending_cases = [task for task in cases_to_run if task["case_id"] not in finished_ids]
    atomic_json(args.output_dir / "progress.json", {"status": "running", "finished_cases": len(ledger_results),
                "expected_cases": len(cases_to_run), "screened_candidates": len(candidates),
                "screen_checkpoints_reused": reused_candidates})
    _backtest_init(backtest_state)
    for task in pending_cases:
        result = _run_backtest_case(task)
        _save_case_result(result, args.output_dir)
        ledger_results.append(result)
        finished_ids.add(result["case_id"])
        atomic_json(args.output_dir / "progress.json", {"status": "running", "finished_cases": len(ledger_results),
                    "expected_cases": len(cases_to_run), "last_case": task["case_id"],
                    "screened_candidates": len(candidates), "screen_checkpoints_reused": reused_candidates})
    ledger_results.sort(key=lambda row: row["case_id"])
    panel_hash = hash_panel(args.panel)
    summary = {
        "status": "complete", "started_utc": started, "finished_utc": datetime.now(timezone.utc).isoformat(),
        "candidate_count": len(candidates), "excluded_candidate_count": len(excluded_ids),
        "exclusion_files": exclusion_files, "shortlist": shortlist,
        "train_period": f"{TRAIN_YEARS[0]}—{TRAIN_YEARS[-1]}",
        "validation_period": f"{VALIDATION_YEARS[0]}—{VALIDATION_YEARS[-1]}",
        "execution_period": f"{EXECUTION_START}—{EXECUTION_END}", "cases": ledger_results,
        "rebalance_every": args.rebalance_every, "capital_profiles": CAPITAL_PROFILES,
        "cost_assumptions": {"commission_rate": args.commission_rate, "minimum_commission_cny": args.minimum_commission,
                             "slippage_each_side": args.slippage, "sell_tax": args.sell_tax,
                             "participation": args.participation},
        "experiment_identity": identity,
        "reused_screen_candidate_count": reused_candidates,
        "identity": {"panel_path": str(args.panel), "panel_sha256": panel_hash,
                     "score_manifest_sha256": sha256(args.scores_dir / "scores_manifest.json"),
                     "universe_report_sha256": sha256(args.universe_dir / "report.json"),
                     "score_axis_sha256": {"dates": sha256(args.scores_dir / "dates.json"),
                                           "symbols": sha256(args.scores_dir / "symbols.json")}},
        "limitations": [
            "本轮从本地数据库只读导出全A宽矩阵（2006—2026，5880只曾出现证券）重算50因子并重跑，不再限定原154只；旧154只结果保留作对照。",
            "历史2014—2026已被反复研究；本轮2024—2026账本仍为时间顺序延后评估，不是未触碰的独立样本外，也不证明未来可持续收益。",
            "ST过滤使用日涨跌停价相对昨收约5%的代理，只能识别实行5%涨跌幅的主板风险警示股；创业板/科创板注册制后20%及北交所30%的ST无法由价限识别（退市整理期除外），且2006-01-04至2007-01-03无涨跌停数据完全未识别。",
            "ts_namechange下载接口403、无历史名称；未获取点时ST状态与退市整理标记，退市前证券保留至无行情。涨跌停与停牌来自本地ts_stk_limit/ts_suspend_d，较旧版更真实但仍非逐笔排队/成交队列。",
            "行业标签来自cn_info静态sector快照与旧industry_static静态CSV（北交所及缺失映射记Unknown），仅用于因子打分时行业内标准化，不是时点行业；引擎行业中性路径未启用。",
            "全A含科创板、创业板与北交所；回测统一按100股整手近似，未单独建模科创板200股起、北交所申报数量规则、不同涨跌幅制度下的流动性差异及退市清算。",
            "PB披露可得时点、复权版本、公司行动与退市整理期仍未完成点时审计；静态行业与无历史名称可能带来分类和可交易性偏差。",
            "费率沿用项目假设：万1.5、每笔最低¥5、双边各10bp滑点、卖出税费固定10bp、成交参与率1%；不是用户券商确认值或历史税制重建。",
            "每个资金档分别使用5/8/10/12/20只目标持仓及20%新增持仓单票上限；这是可执行性实验参数，不代表适合用户的实盘仓位。",
            "组合搜索为固定随机种子的非穷举1—3因子跨族候选；多重检验会造成赢家诅咒，未把最高历史收益宣称为最佳策略。",
        ],
        "independent_ledger_validation": "每个case均用既有独立验证器重算每日净值指标、订单费用、现金余额、持仓数量及整手规则。",
    }
    atomic_json(args.output_dir / "summary.json", summary)
    summary["screened_candidates_file"] = "candidate_screen.csv"
    summary["screened_candidates_sha256"] = sha256(args.output_dir / "candidate_screen.csv")
    summary["nav_files_sha256"] = {item["case_id"]: item["nav_sha256"] for item in ledger_results}
    summary["orders_files_sha256"] = {item["case_id"]: item["orders_sha256"] for item in ledger_results}
    report_path = write_html(args.output_dir, summary)
    summary["report_html"] = report_path.name
    summary["report_html_sha256"] = sha256(report_path)
    atomic_json(args.output_dir / "summary.json", summary)
    atomic_json(args.output_dir / "progress.json", {"status": "complete", "finished_cases": len(ledger_results),
                "expected_cases": len(cases_to_run), "finished_utc": summary["finished_utc"]})
    print(json.dumps({"status": summary["status"], "candidates": len(candidates),
                      "shortlist": len(shortlist), "ledger_cases": len(ledger_results),
                      "report": str(report_path), "summary": str(args.output_dir / "summary.json")},
                     ensure_ascii=False))


def self_test():
    catalog = catalog_module.catalog()
    candidates_a = make_candidates(catalog, 300, 2026)
    candidates_b = make_candidates(catalog, 300, 2026)
    assert [row["indices"] for row in candidates_a] == [row["indices"] for row in candidates_b]
    assert len(candidates_a) == 300
    assert all(len(row["families"]) == len(set(row["families"])) for row in candidates_a)
    blocked = {row["id"] for row in candidates_a[:60]}
    fresh = make_candidates(catalog, 300, 2027, excluded=blocked)
    assert len(fresh) == 300 and not ({row["id"] for row in fresh} & blocked)
    assert rank_ic(np.array([1., 2., 3., 4., 5.]), np.array([5., 4., 3., 2., 1.]), np.ones(5, bool)) == -1.0
    old_ranks = np.array([2.5, 1.0, 2.5, np.nan])
    assert np.array_equal(rank_average(np.array([3., 1., 3., np.nan])), old_ranks, equal_nan=True)
    toy = np.array([[1., 2., np.nan], [3., 4., 5.]], dtype=np.float32)
    eligible = np.array([True, True, True])
    combined = combination_signal(toy, [0, 1], eligible)
    assert np.isfinite(combined[:2]).all() and np.isnan(combined[2])
    cube_fixture = np.arange(12, dtype=np.float32).reshape(2, 2, 3)
    date_slice_signal = combination_signal(cube_fixture[:, 0, :], [0, 1], eligible)
    assert date_slice_signal.shape == (3,) and np.isfinite(date_slice_signal).all()
    with tempfile.TemporaryDirectory() as directory:
        receipt = Path(directory) / "summary.json"
        atomic_json(receipt, {"metrics": [np.float32(1.0), float("nan"), np.float64(np.inf)]})
        assert read_json(receipt) == {"metrics": [1.0, None, None]}
    boundary_dates = pd.bdate_range("2021-11-25", "2022-02-01").strftime("%Y%m%d").tolist()
    positions = sample_positions(boundary_dates, (2021,), 1)
    assert positions and boundary_dates[positions[-1] + 21] == "20211231"
    assert boundary_dates[positions[-1] + 22] == "20220103"
    original_cap = engine.MAX_WEIGHT
    try:
        engine.MAX_WEIGHT = 0.20
        panel = engine.synthetic_panel(days=170, names=20)
        dates = sorted(panel.trade_date.unique())
        data = engine.prepare_panel(panel, dates[125], dates[-1])
        data["combo_score"] = pd.DataFrame(np.tile(np.arange(20, dtype=float), (len(data["dates"]), 1)),
                                           index=data["dates"], columns=data["symbols"])
        result, frame = engine.run_strategy(data, "composite_event", top_n=5,
                                            initial_cash=10_000, signal_key="combo_score")
        orders = result.pop("order_ledger")
        validation = validate_ledger(result, frame, orders, 10_000, .001)
        assert validation["passed"] and (frame.cash >= 0).all()
        assert all(order["quantity"] % 100 == 0 for order in orders if order["side"] == "buy")
    finally:
        engine.MAX_WEIGHT = original_cap
    print(json.dumps({"self_test": "passed", "candidate_count": len(candidates_a),
                      "checks": ["family-diverse candidate sampling", "reproducible seed", "rank IC tie handling",
                                 "missing-feature coverage", "small-account cash/lot execution",
                                 "independent cash-ledger replay"]}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", type=Path, default=Path("/workspace/stock_panel/a_share_panel.parquet"))
    parser.add_argument("--scores-dir", type=Path, default=Path("/workspace/factor_combo_20261125_r3/scores"))
    parser.add_argument("--universe-dir", type=Path, default=Path("/workspace/factor_combo_20261125_r3/universe"))
    parser.add_argument("--output-dir", type=Path, default=Path("/workspace/factor_combo_20261209_small"))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-candidates", type=int, default=2000)
    parser.add_argument("--shortlist", type=int, default=8)
    parser.add_argument("--sample-stride", type=int, default=5)
    parser.add_argument("--rebalance-every", type=int, default=20)
    parser.add_argument("--commission-rate", type=float, default=.00015)
    parser.add_argument("--minimum-commission", type=float, default=5.0)
    parser.add_argument("--slippage", type=float, default=.001)
    parser.add_argument("--sell-tax", type=float, default=.001)
    parser.add_argument("--participation", type=float, default=.01)
    parser.add_argument("--seed", type=int, default=SEARCH_SEED)
    parser.add_argument("--exclude-candidate-file", action="append", type=Path, default=[])
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    for value in (args.commission_rate, args.minimum_commission, args.slippage, args.sell_tax, args.participation):
        require(np.isfinite(value) and value >= 0, "费用/参与率参数必须为有限非负数")
    require(args.rebalance_every > 0 and args.sample_stride > 0, "调仓周期和筛选采样间隔必须为正数")
    run(args)


if __name__ == "__main__":
    main()
