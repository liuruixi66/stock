#!/usr/bin/env python3
"""年度组合预测的独立CPU现金股数审计；CUDA批量验算净值指标，支持逐策略续跑。"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import html
import json
import multiprocessing as mp
import os
from pathlib import Path
import pickle
import re
import tempfile

import numpy as np
import pandas as pd

import backtest_cross_section as frozen
import combo_execution_20261125 as engine

DATA = None
OPTIONS = None
IDENTITY = None
VARIANTS = {"raw": None, "fixed50": {"mode": "fixed", "fixed_budget": .5, "rebalance_threshold": .1}}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(engine.json_safe(value), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def atomic_csv(path, frame):
    path = Path(path)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    frame.to_csv(temporary, index=False)
    temporary.replace(path)


def inside(root, name):
    root = Path(root).resolve()
    candidate = (root / str(name).replace("\\", "/")).resolve()
    require(candidate.is_relative_to(root) and candidate.is_file(), "缺少目录内文件: " + str(name))
    return candidate


def load_universe(data, directory, prepared_hash, protocol_hash):
    directory = Path(directory)
    report_path = directory / "report.json"
    report = read_json(report_path)
    require(report.get("status") == "ready" and not report.get("blocking_reasons"), "历史名称资格未ready，禁止交易审计")
    require(report.get("minimum_listing_sessions") == 120, "资格报告必须按120市场交易日排除新股")
    expected_inputs = {"prepared_data": prepared_hash, "protocol": protocol_hash}
    for key, expected in expected_inputs.items():
        require(report["input_files"][key]["sha256"] == expected, "资格输入hash不匹配: " + key)
    require({"eligible.npy", "risk_excluded.npy", "name_known.npy", "dates.json", "symbols.json"} <= set(report["outputs"]), "资格报告缺必需输出hash登记")
    for name, details in report["outputs"].items():
        require(sha(inside(directory, name)) == details["sha256"], "资格产物hash不匹配: " + name)
    for details in report["input_files"].values():
        if details.get("path") and details.get("sha256"):
            source = Path(details["path"])
            if source.is_file():
                require(sha(source) == details["sha256"], "资格原始输入已变更: " + str(source))
    require(read_json(directory / "dates.json") == list(map(str, data["dates"])), "资格日期轴不匹配")
    require(read_json(directory / "symbols.json") == list(map(str, data["symbols"])), "资格股票轴不匹配")
    shape = (len(data["dates"]), len(data["symbols"]))
    for field in ("eligible", "risk_excluded", "name_known"):
        array = np.load(directory / (field + ".npy"), mmap_mode="r", allow_pickle=False)
        require(array.dtype == bool and array.shape == shape, "资格数组形状或类型错误: " + field)
        data[field] = pd.DataFrame(array, index=data["dates"], columns=data["symbols"])
    require(not (data["eligible"].to_numpy() & (data["risk_excluded"].to_numpy() | ~data["name_known"].to_numpy())).any(), "资格池包含风险/未知名称")
    if report.get("status_source") in ("baostock_daily", "local_prepared_complete_case"):
        require({"status_known.npy", "tradable.npy"} <= set(report["outputs"]), "逐日状态资格缺执行数组登记")
        for field in ("status_known", "tradable"):
            array = np.load(directory / (field + ".npy"), mmap_mode="r", allow_pickle=False)
            require(array.dtype == bool and array.shape == shape, "逐日状态执行数组轴错误: " + field)
            data[field] = pd.DataFrame(array, index=data["dates"], columns=data["symbols"])
        require(np.array_equal(data["status_known"].to_numpy(), data["name_known"].to_numpy()), "状态known兼容别名不一致")
        prior_suspended = data["suspended"] if data.get("suspended") is not None else False
        data["suspended"] = ~data["tradable"] | prior_suspended
    data["raw_eligible_pool"] = data["eligible"]
    data["pool"] = data["eligible"]
    return sha(report_path)


def prepare_data(options):
    global DATA, OPTIONS
    OPTIONS = options
    # 只允许用户已授权的本地可信prepared pickle，不接受外部下载pickle。
    with Path(options["prepared_data"]).open("rb") as stream:
        DATA = pickle.load(stream)
    DATA["dates"] = pd.Index(list(map(str, DATA["dates"])))
    DATA["symbols"] = pd.Index(list(map(str, DATA["symbols"])))
    for field in ("open", "high", "low", "close", "pre_close", "amount", "adj_factor", "adj_close", "pb", "raw_reversal", "ret", "industry", "pool"):
        frame = DATA.get(field)
        require(isinstance(frame, pd.DataFrame) and frame.shape == (len(DATA["dates"]), len(DATA["symbols"]))
                and list(map(str, frame.index)) == DATA["dates"].tolist()
                and list(map(str, frame.columns)) == DATA["symbols"].tolist(), "prepared字段不完整同轴: " + field)
    for field in ("suspended", "up_limit", "down_limit"):
        frame = DATA.get(field)
        if frame is not None:
            require(isinstance(frame, pd.DataFrame) and frame.shape == (len(DATA["dates"]), len(DATA["symbols"]))
                    and list(map(str, frame.index)) == DATA["dates"].tolist()
                    and list(map(str, frame.columns)) == DATA["symbols"].tolist(), "执行约束轴不符: " + field)
    require(DATA["dates"].is_unique and DATA["dates"].is_monotonic_increasing, "prepared日期轴必须唯一有序")
    require(DATA["symbols"].is_unique, "prepared股票轴必须唯一")
    require(DATA.get("industry") is not None, "neutral_event需要行业数据")
    load_universe(DATA, options["universe_dir"], options["prepared_hash"], options["protocol_hash"])
    DATA["output_mask"] = np.asarray((DATA["dates"] >= options["start"]) & (DATA["dates"] <= options["end"]))
    require(DATA["output_mask"].any(), "回测区间无交易日")
    if options.get("strict_historical_scope"):
        output_dates = DATA["dates"][DATA["output_mask"]]
        require(options["start"] == "20140101" and options["end"] == "20261104", "正式实验必须固定2014起至20261104")
        require(output_dates[0] == "20140102" and output_dates[-1] == "20261104", "缺少2014首交易日或20261104末日行情")
        require(set(output_dates.str[:4]) == {str(year) for year in range(2014, 2027)}, "正式实验年度不完整")
    first = int(np.flatnonzero(DATA["output_mask"])[0])
    require(first > 0, "首个执行日缺少T-1信号日")
    return DATA


def neutral3(data):
    """同新资格池重新计算基线，不能复用旧池标准化值。"""
    pool = data["pool"]
    ret = data["ret"]
    raws = [data["raw_reversal"], (1 / data["pb"]).where(data["pb"] > 0),
            (ret.abs() / data["amount"].where(data["amount"] > 0)).rolling(20, min_periods=20).mean()]
    first = max(0, int(np.flatnonzero(data["output_mask"])[0]) - 1)
    blend = np.zeros(pool.shape, dtype=np.float64)
    for raw in raws:
        raw = raw.replace([np.inf, -np.inf], np.nan).where(pool)
        normalized = pd.DataFrame(np.nan, index=data["dates"], columns=data["symbols"])
        for i in range(first, len(data["dates"])):
            normalized.iloc[i] = raw.iloc[i].groupby(data["industry"].iloc[i]).transform(engine.robust_z)
        blend += normalized.to_numpy() / 3.0
    return pd.DataFrame(blend, index=data["dates"], columns=data["symbols"]).apply(engine.robust_z, axis=1)


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def native_predictions(directory, data, options):
    """直接读取GPU builder原生年度audit，不要求额外复制预测矩阵。"""
    directory = Path(directory)
    root = directory.parents[2]
    run_path = root / "run_identity.json"
    run = read_json(run_path)
    payload = run["signature_payload"]
    require(signature(payload) == run["run_signature"], "训练run_identity签名不符")
    require(payload.get("source_sha256") == sha(Path(__file__).with_name("gpu_combo_search_20261125.py")), "年度训练源码与当前冻结搜索源码不符")
    inputs = payload["inputs"]
    require(inputs["protocol"] == options["protocol_hash"] and inputs["prepared_data"] == options["prepared_hash"], "训练输入协议/prepared身份不符")
    require(inputs["eligibility_report"] == sha(Path(options["universe_dir"]) / "report.json"), "训练与交易资格报告不一致")
    require(read_json(root / "dates.json") == list(map(str, data["dates"])), "训练日期轴不符")
    require(read_json(root / "symbols.json") == list(map(str, data["symbols"])), "训练股票轴不符")
    matrix = np.full((len(data["dates"]), len(data["symbols"])), np.nan, dtype=np.float32)
    file_hashes = {str(run_path.resolve()): sha(run_path)}
    for year in sorted(set(int(str(data["dates"][i])[:4]) for i in np.flatnonzero(data["output_mask"]))):
        audit_path = directory / str(year) / "audit.json"
        audit = read_json(audit_path)
        require(audit.get("completed_at_utc"), "年度模型未完成")
        require(audit["audit_signature"] == signature({key: value for key, value in audit.items() if key != "audit_signature"}), "年度audit签名不符")
        require(audit["run_signature"] == run["run_signature"] and audit["signature_payload"] == payload, "年度模型输入签名不符")
        indices = np.asarray(audit["test_positions"], dtype=np.int64)
        expected = [i - 1 for i in np.flatnonzero(data["output_mask"]) if int(str(data["dates"][i])[:4]) == year]
        require(indices.tolist() == expected, "年度test_positions必须完整覆盖每个T-1位置")
        require(audit["year"] == year and audit["combination_size"] == int(directory.parent.name[1:]) and audit["model"] == directory.name, "年度模型标识不符")
        require(audit["train_label_end_index"] < audit["first_test_signal_index"] - 20, "外层标签未严格隔离20交易日")
        require(audit["inner_train_label_end_index"] < audit["first_validation_signal_index"] - 20, "内层标签未严格隔离20交易日")
        require(audit.get("historical_test_returns_used_for_selection") is False, "缺少测试收益不参与选择声明")
        require(len(audit["selected_indices"]) == audit["combination_size"] and len(set(audit["selected_indices"])) == audit["combination_size"], "组合因子数量不符")
        require({"prediction.npy", audit["model_file"]} <= set(audit["artifacts_sha256"]), "年度模型/预测工件不全")
        for name, expected_hash in audit["artifacts_sha256"].items():
            artifact = inside(audit_path.parent, name)
            require(sha(artifact) == expected_hash, "年度工件hash不符: " + str(artifact))
            file_hashes[str(artifact.resolve())] = expected_hash
        prediction = np.load(audit_path.parent / "prediction.npy", mmap_mode="r", allow_pickle=False)
        require(prediction.dtype == np.float32 and prediction.shape == (len(indices), len(data["symbols"])), "年度预测dtype/shape不符")
        require(not np.isinf(prediction).any() and np.isfinite(prediction).any(axis=1).all(), "年度预测无效")
        matrix[indices] = prediction
        file_hashes[str(audit_path.resolve())] = sha(audit_path)
    return pd.DataFrame(matrix, index=data["dates"], columns=data["symbols"]), file_hashes


def manifest_predictions(path, data, options):
    """每个预测行明确指向信号日期位置；不按文件位置猜测，不前后填充。"""
    if Path(path).is_dir():
        return native_predictions(path, data, options)
    manifest = read_json(path)
    require(manifest.get("complete") is True or manifest.get("status") == "complete", "策略年度checkpoint未全部完成")
    strategy = manifest.get("strategy_id")
    match = re.fullmatch(r"size(\d+)_(ridge_best|xgb_depth3)", str(strategy))
    require(match is not None, "manifest策略名与规模/模型格式不符")
    strategy_size, strategy_model = int(match.group(1)), match.group(2)
    require(manifest.get("size") == strategy_size and manifest.get("model") == strategy_model,
            "manifest策略名、规模与模型标识不一致")
    root = Path(path).parent
    expected_years = sorted(set(int(str(data["dates"][i])[:4]) for i in np.flatnonzero(data["output_mask"])))
    records = manifest.get("predictions", [])
    require(records and sorted(int(row["year"]) for row in records) == expected_years, "年度预测记录覆盖不全/重复")
    for field, expected in (("prepared_data_sha256", options["prepared_hash"]), ("protocol_sha256", options["protocol_hash"])):
        actual = manifest.get(field, manifest.get("identity", {}).get(field))
        require(actual == expected, "预测manifest输入身份不匹配: " + field)
    matrix = np.full((len(data["dates"]), len(data["symbols"])), np.nan, dtype=np.float32)
    occupied = set()
    file_hashes = {}
    for record in records:
        prediction = inside(root, record["prediction_path"])
        index_path = inside(root, record["date_indices_path"])
        for label, target in (("prediction", prediction), ("date_indices", index_path)):
            expected = record.get(label + "_sha256", record.get("sha256") if label == "prediction" else None)
            require(expected and sha(target) == expected, "预测文件hash不匹配: " + str(target))
            file_hashes[str(target.resolve())] = expected
        values = np.load(prediction, mmap_mode="r", allow_pickle=False)
        indices = np.load(index_path, allow_pickle=False)
        require(indices.ndim == 1 and np.issubdtype(indices.dtype, np.integer), "信号位置必须为一维整数数组")
        require(values.shape == (len(indices), len(data["symbols"])), "预测矩阵形状不符")
        require(len(set(indices.tolist())) == len(indices) and np.all(indices >= 0) and np.all(indices + 1 < len(data["dates"])), "信号位置重复/越界")
        require(not occupied.intersection(indices.tolist()), "跨年信号位置重复")
        occupied.update(indices.tolist())
        require(all(int(str(data["dates"][i + 1])[:4]) == int(record["year"]) for i in indices), "预测归年必须采用下一执行日年份")
        require(values.dtype == np.float32 and not np.isinf(values).any() and np.isfinite(values).any(axis=1).all(), "预测精度或有效性错误")
        audit_path = inside(root, record["audit_path"])
        require(record.get("audit_sha256") == sha(audit_path), "年度模型audit hash不符")
        audit = read_json(audit_path)
        require(audit.get("completed_at_utc") and audit.get("test_positions") == indices.tolist(), "年度模型完成态/位置不符")
        checkpoint_model = "ridge" if strategy_model == "ridge_best" else strategy_model
        require(audit.get("year") == int(record["year"]) and audit.get("combination_size") == strategy_size
                and audit.get("model") == checkpoint_model, "manifest与年度模型年份/规模/模型不一致")
        selected = audit.get("selected_indices", [])
        require(len(selected) == strategy_size and len(set(selected)) == strategy_size
                and all(isinstance(value, int) and 0 <= value < 50 for value in selected),
                "manifest年度组合因子数量/唯一性/范围不符")
        require(audit.get("audit_signature") == signature({key: value for key, value in audit.items() if key != "audit_signature"}), "年度模型audit签名不符")
        payload = audit["signature_payload"]
        require(payload.get("source_sha256") == sha(Path(__file__).with_name("gpu_combo_search_20261125.py")), "manifest年度训练源码不符")
        require(audit["run_signature"] == signature(payload), "年度训练输入签名不符")
        require(payload["inputs"]["prepared_data"] == options["prepared_hash"] and payload["inputs"]["protocol"] == options["protocol_hash"], "年度训练prepared/protocol不符")
        require(payload["inputs"]["eligibility_report"] == sha(Path(options["universe_dir"]) / "report.json"), "年度训练资格报告不符")
        require(audit["train_label_end_index"] < audit["first_test_signal_index"] - 20 and audit["inner_train_label_end_index"] < audit["first_validation_signal_index"] - 20, "年度训练隔离边界不符")
        require(audit["historical_test_returns_used_for_selection"] is False, "年度训练未声明不使用测试收益")
        require({"prediction.npy", audit["model_file"]} <= set(audit["artifacts_sha256"]), "年度模型工件缺失")
        require(audit["artifacts_sha256"]["prediction.npy"] == sha(prediction), "年度模型预测与manifest不同")
        for name, expected_hash in audit["artifacts_sha256"].items():
            artifact = inside(audit_path.parent, name)
            require(sha(artifact) == expected_hash, "年度模型工件hash不符")
            file_hashes[str(artifact.resolve())] = expected_hash
        file_hashes[str(audit_path.resolve())] = sha(audit_path)
        matrix[indices] = values
    required_indices = set((np.flatnonzero(data["output_mask"]) - 1).tolist())
    require(required_indices <= occupied, "执行区间缺T-1预测位置，不允许隐式填充")
    return pd.DataFrame(matrix, index=data["dates"], columns=data["symbols"]), file_hashes


def independent_metrics(frame, initial):
    values = frame.nav.to_numpy(np.float64)
    require(len(values) > 0 and np.isfinite(values).all() and (values > 0).all(), "净值无效")
    returns = values / np.r_[initial, values[:-1]] - 1
    peak = np.maximum.accumulate(np.r_[initial, values])[1:]
    std = float(np.std(returns, ddof=1)) if len(values) > 1 else 0.0
    return {"observations": len(values), "total_return": float(values[-1] / initial - 1),
            "annual_return": float((values[-1] / initial) ** (252 / len(values)) - 1),
            "annual_volatility": std * np.sqrt(252),
            "sharpe_zero_rf": float(np.mean(returns) / std * np.sqrt(252)) if std else None,
            "max_drawdown": float(np.min(values / peak - 1)), "win_rate": float(np.mean(returns > 0)),
            "final_nav": float(values[-1]), "final_unit_nav": float(values[-1] / initial)}


def validate_ledger(result, frame, orders, initial, sell_tax):
    metrics = independent_metrics(frame, initial)
    for key, actual in metrics.items():
        expected = result["metrics"][key]
        if actual is None:
            require(expected is None, "指标空值不一致: " + key)
        else:
            np.testing.assert_allclose(actual, expected, rtol=1e-10, atol=1e-8, err_msg=key)
    require(frame.date.is_unique and frame.date.is_monotonic_increasing, "账本日期异常")
    require((frame.cash >= -1e-7).all() and (frame.holdings >= 0).all(), "现金/持仓为负")
    np.testing.assert_allclose(frame.cash / frame.nav + frame.exposure, 1, atol=1e-10)
    cost_fields = ("commission", "sell_tax", "slippage_cost", "buy_notional", "sell_notional", "orders")
    for field in cost_fields:
        np.testing.assert_allclose(frame[field].sum(), result["costs"][field], rtol=1e-10, atol=1e-6)
    require(len(orders) == int(frame.orders.sum()), "订单数量与日账本不符")
    cash = initial
    for order in orders:
        require(order["quantity"] > 0 and order["execution_price"] > 0, "非法订单数量/价格")
        require(order["signal_date"] < order["date"], "信号未滞后一日")
        np.testing.assert_allclose(order["quantity"] * order["execution_price"], order["gross"], rtol=1e-12)
        np.testing.assert_allclose(order["commission"], max(5., order["gross"] * .00015), rtol=1e-12)
        if order["side"] == "buy":
            require(order["execution_status_known"] and not order["execution_risk_excluded"], "买入ST/未知名称")
            np.testing.assert_allclose(order["quantity"] % 100, 0, atol=1e-8)
            cash -= order["gross"] + order["commission"]
        else:
            np.testing.assert_allclose(order["sell_tax"], order["gross"] * sell_tax, rtol=1e-12)
            cash += order["gross"] - order["commission"] - order["sell_tax"]
        np.testing.assert_allclose(cash, order["cash_after"], rtol=1e-11, atol=1e-6)
        require(order["shares_after"] >= -1e-8, "订单产生负股数")
    np.testing.assert_allclose(cash, result["final_cash"], rtol=1e-11, atol=1e-6)
    daily_cash = initial + np.cumsum(frame.sell_notional.to_numpy() - frame.buy_notional.to_numpy()
                                    - frame.commission.to_numpy() - frame.sell_tax.to_numpy())
    np.testing.assert_allclose(daily_cash, frame.cash, rtol=1e-11, atol=1e-6, err_msg="每日现金累计不守恒")
    if orders:
        order_frame = pd.DataFrame(orders)
        grouped = order_frame.groupby("date", sort=False)
        daily = frame.set_index("date")
        np.testing.assert_array_equal(grouped.size().to_numpy(), daily.loc[grouped.size().index, "orders"].to_numpy())
        for side, field in (("buy", "buy_notional"), ("sell", "sell_notional")):
            amounts = order_frame.loc[order_frame.side.eq(side)].groupby("date").gross.sum()
            np.testing.assert_allclose(amounts.reindex(daily.index, fill_value=0), daily[field], rtol=1e-11, atol=1e-6)
        for field in ("commission", "sell_tax"):
            np.testing.assert_allclose(grouped[field].sum().reindex(daily.index, fill_value=0), daily[field], rtol=1e-11, atol=1e-6)
    final_value = sum(item["market_value"] for item in result["holdings"])
    np.testing.assert_allclose(final_value + cash, frame.nav.iloc[-1], rtol=1e-11, atol=1e-6)
    recomputed_annual = {}
    for year in sorted(frame.date.str[:4].unique()):
        positions = np.flatnonzero(frame.date.str[:4].eq(year))
        base = initial if positions[0] == 0 else float(frame.nav.iloc[positions[0] - 1])
        recomputed_annual[year] = independent_metrics(frame.iloc[positions], base)
        for field in ("annual_return", "total_return", "max_drawdown"):
            np.testing.assert_allclose(recomputed_annual[year][field], result["annual"][year][field], rtol=1e-10, atol=1e-9)
    return {"passed": True, "independent_metrics": metrics, "independent_annual": recomputed_annual,
            "orders_replayed": len(orders), "cash_replay_final": cash}


def execute_case(task):
    key, manifest_path, variant, identity = task
    output = Path(OPTIONS["output_dir"])
    checkpoint = output / "cases" / (key + ".json")
    if checkpoint.exists():
        saved = read_json(checkpoint)
        require(saved["identity"] == identity, key + "续跑身份变化，禁止覆盖既有检查点")
        result = saved["result"]
        for field in ("nav_csv", "orders_csv"):
            require(sha(inside(output, result[field])) == result[field + "_sha256"], key + "续跑产物hash变化")
        frame = pd.read_csv(output / result["nav_csv"], dtype={"date": str})
        orders = pd.read_csv(output / result["orders_csv"], dtype={"date": str, "signal_date": str, "ts_code": str}).to_dict("records")
        validation = validate_ledger(result, frame, orders, OPTIONS["initial_cash"], OPTIONS["sell_tax"])
        require(validation["passed"], "续跑独立重算失败")
        return key, result
    local = dict(DATA)
    if manifest_path is None:
        baseline_path = output / "baseline_signal.npy"
        signal = np.load(baseline_path, mmap_mode="r", allow_pickle=False)
        local["combo_score"] = pd.DataFrame(signal, index=DATA["dates"], columns=DATA["symbols"])
        files = {str(baseline_path.resolve()): sha(baseline_path)}
    else:
        local["combo_score"], files = manifest_predictions(manifest_path, DATA, OPTIONS)
    result, frame = engine.run_strategy(local, "neutral_event", top_n=OPTIONS["top_n"], sell_tax=OPTIONS["sell_tax"],
                                        initial_cash=OPTIONS["initial_cash"], signal_key="combo_score", risk_config=VARIANTS[variant])
    require(result.get("status") == "ok", key + "交易执行失败: " + str(result))
    orders = result.pop("order_ledger")
    validation = validate_ledger(result, frame, orders, OPTIONS["initial_cash"], OPTIONS["sell_tax"])
    nav_name, orders_name = "nav/" + key + ".csv", "orders/" + key + ".csv"
    atomic_csv(output / nav_name, frame)
    columns = ["date", "signal_date", "ts_code", "side", "quantity", "execution_price", "gross", "commission", "sell_tax", "cash_after", "shares_after", "forced_eligibility_exit", "execution_status_known", "execution_risk_excluded"]
    atomic_csv(output / orders_name, pd.DataFrame(orders, columns=columns))
    result.update(strategy=key, variant=variant, prediction_manifest=str(manifest_path) if manifest_path else None,
                  prediction_files=files, nav_csv=nav_name, nav_csv_sha256=sha(output / nav_name),
                  orders_csv=orders_name, orders_csv_sha256=sha(output / orders_name),
                  start=str(frame.date.iloc[0]), end=str(frame.date.iloc[-1]), validation=validation)
    result["historical_initial_screen"] = bool(result["metrics"]["max_drawdown"] >= -.20 and result["metrics"]["annual_return"] > 0)
    atomic_json(checkpoint, {"identity": identity, "completed_utc": now(), "result": result})
    print(json.dumps({"审计完成": key, "订单": len(orders)}, ensure_ascii=False), flush=True)
    return key, result


def gpu_validate(results, output, initial, mode):
    if not results:
        return {"status": "no_cases", "passed": False}
    try:
        import torch
        require(torch.cuda.is_available(), "没有可用CUDA设备")
        keys = sorted(results)
        frames = [pd.read_csv(output / results[key]["nav_csv"], dtype={"date": str}) for key in keys]
        require(all(frame.date.tolist() == frames[0].date.tolist() for frame in frames), "GPU批量账本日期轴不一致")
        cpu = np.stack([frame.nav.to_numpy(np.float64) for frame in frames])
        with torch.inference_mode():
            nav = torch.as_tensor(cpu, dtype=torch.float64, device="cuda")
            preceding = torch.cat((torch.full((len(keys), 1), initial, dtype=torch.float64, device="cuda"), nav[:, :-1]), dim=1)
            returns = nav / preceding - 1
            peak = torch.cummax(torch.cat((preceding[:, :1], nav), dim=1), dim=1).values[:, 1:]
            standard = torch.std(returns, dim=1, correction=1) if nav.shape[1] > 1 else torch.zeros(len(keys), dtype=torch.float64, device="cuda")
            calculated = {"total_return": nav[:, -1] / initial - 1,
                          "annual_return": (nav[:, -1] / initial).pow(252 / nav.shape[1]) - 1,
                          "max_drawdown": torch.min(nav / peak - 1, dim=1).values,
                          "annual_volatility": standard * np.sqrt(252),
                          "win_rate": (returns > 0).to(torch.float64).mean(dim=1),
                          "final_nav": nav[:, -1], "final_unit_nav": nav[:, -1] / initial,
                          "sharpe_zero_rf": torch.where(standard > 0, returns.mean(dim=1) / standard * np.sqrt(252), float("nan"))}
            maximum = {}
            for field, tensor in calculated.items():
                actual = tensor.cpu().numpy()
                expected = np.array([results[key]["metrics"][field] for key in keys], dtype=float)
                np.testing.assert_allclose(actual, expected, rtol=1e-9, atol=1e-7, equal_nan=True, err_msg="CUDA指标: " + field)
                finite = np.isfinite(actual) & np.isfinite(expected)
                maximum[field] = float(np.max(np.abs(actual[finite] - expected[finite]))) if finite.any() else 0.0
        return {"status": "passed", "passed": True, "device": torch.cuda.get_device_name(0),
                "precision": "float64", "cases": keys, "max_absolute_difference": maximum,
                "scope": "CUDA批量收益/波动/回撤/胜率/终值验算；订单先后与现金股数账本为CPU透明执行"}
    except (ImportError, ValueError, RuntimeError) as error:
        if mode == "required":
            raise
        return {"status": "unavailable", "passed": False, "reason": str(error), "scope": "仅CPU审计完成，不宣称GPU验算通过"}


def write_report(output, summary):
    """无外部资源或脚本的自含报告；图形逐日取点，不平滑、不筛选赢家。"""
    escape = html.escape
    def percent(value):
        return "—" if value is None else f"{float(value):.2%}"
    def number(value):
        return "—" if value is None else f"{float(value):.3f}"
    def chart(frame, initial, drawdown=False):
        values = frame.nav.to_numpy(float)
        values = values / np.maximum.accumulate(np.r_[initial, values])[1:] - 1 if drawdown else values / initial
        low, high = float(values.min()), float(values.max())
        span = max(high - low, 1e-9)
        points = " ".join(f"{60 + 850 * i / max(1, len(values) - 1):.2f},{205 - 170 * (value - low) / span:.2f}" for i, value in enumerate(values))
        title = "逐日回撤（包含初始资金高水位）" if drawdown else "逐日单位净值（初始=1）"
        labels = (percent(high), percent(low)) if drawdown else (number(high), number(low))
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 940 250" role="img" aria-label="{title}">'
                f'<title>{title}</title><rect width="940" height="250" fill="#fff"/>'
                f'<text x="60" y="20">{title}</text><path d="M60 35V205H910" fill="none" stroke="#cbd5e1"/>'
                f'<text x="5" y="45">{labels[0]}</text><text x="5" y="205">{labels[1]}</text>'
                f'<polyline fill="none" stroke="{"#c2410c" if drawdown else "#2563eb"}" stroke-width="1.2" points="{points}"/>'
                f'<text x="60" y="232">{escape(str(frame.date.iloc[0]))}</text><text x="830" y="232">{escape(str(frame.date.iloc[-1]))}</text></svg>')
    rows, sections = [], []
    for key, result in sorted(summary["strategies"].items()):
        metric = result["metrics"]
        rows.append(f'<tr><td><a href="#{escape(key)}">{escape(key)}</a></td><td>{percent(metric["annual_return"])}</td>'
                    f'<td>{percent(metric["total_return"])}</td><td>{percent(metric["max_drawdown"])}</td>'
                    f'<td>{number(metric["sharpe_zero_rf"])}</td><td>{percent(metric["annual_volatility"])}</td>'
                    f'<td>{int(result["costs"]["orders"])}</td><td>{float(result["final_cash"]):,.2f}</td></tr>')
        annual = "".join(f'<tr><td>{escape(str(year))}</td><td>{percent(value["total_return"])}</td><td>{percent(value["annual_return"])}</td>'
                         f'<td>{percent(value["max_drawdown"])}</td><td>{number(value["sharpe_zero_rf"])}</td></tr>'
                         for year, value in sorted(result["annual"].items()))
        frame = pd.read_csv(output / result["nav_csv"], dtype={"date": str})
        sections.append(f'<details id="{escape(key)}"><summary>{escape(key)} · 年化 {percent(metric["annual_return"])} · 最大回撤 {percent(metric["max_drawdown"])}</summary>'
                        f'<p>来源：本次CPU现金/股数账本；{escape(result["start"])}—{escape(result["end"])}。2026数据截至2026-11-04。订单与日账本已独立重放。</p>'
                        + chart(frame, summary["identity"]["execution"]["initial_cash"])
                        + chart(frame, summary["identity"]["execution"]["initial_cash"], True)
                        + '<table><thead><tr><th>年度</th><th>净收益</th><th>按252日折算年化</th><th>年内回撤</th><th>零无风险夏普</th></tr></thead><tbody>' + annual + '</tbody></table></details>')
    warnings = "".join('<li>' + escape(str(value)) + '</li>' for value in summary["limitations"])
    missing = ", ".join(summary.get("missing_strategy_ids", [])) or "无"
    errors = json.dumps(summary.get("errors", []), ensure_ascii=False)
    document = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>年度因子组合审计报告</title><style>body{font:15px/1.6 system-ui,sans-serif;color:#172033;background:#f6f8fb;margin:0}main{max-width:1180px;margin:auto;padding:28px}h1{font-size:28px}p{max-width:1000px}.card,details{background:#fff;border:1px solid #dbe2eb;border-radius:9px;padding:18px;margin:18px 0}table{border-collapse:collapse;width:100%;font-size:13px}th,td{border-bottom:1px solid #e2e8f0;padding:9px;text-align:right}th:first-child,td:first-child{text-align:left}thead{background:#edf2f7}a{color:#1d4ed8}summary{cursor:pointer;font-weight:650}svg{width:100%;max-height:300px}svg text{font:12px system-ui;fill:#475569}.scroll{overflow:auto}.warning{border-left:4px solid #c2410c;word-break:break-word}code{word-break:break-all}</style><main>'
                '<h1>年度因子组合交易审计</h1>'
                f'<section class="card"><strong>状态：{escape(summary["status"])} · 已完成 {summary["completed_cases"]}/{summary["expected_cases"]} 个交易case</strong>'
                f'<p>GPU数值验算：{escape(str(summary.get("gpu_validation", {}).get("status")))}。CPU透明顺序执行真实现金、股数与订单限制；GPU批量核验收益、风险与终值。</p>'
                '<p>5—40因子、Ridge内验证赢家与固定深度XGBoost，各含raw/fixed50；另含同池重算三因子基线两仓位。全部结果按策略ID展示，未依据全区间收益筛选赢家。</p></section>'
                '<section class="card warning"><strong>历史探索限制</strong><p>2014—2026历史已被研究，年度因果训练不等于未触碰独立样本外。多组合、多超参数与相关因子增加多重检验和过拟合风险；本报告不证明全局最优，也不保证未来回撤上限。</p>'
                '<p>fixed50是目标预算，受冻结仓与成交限制影响，不保证实际风险敞口始终低于50%。年度收益首尾承接上一年净值；2026为截至11月4日的不完整年度。</p><ul>' + warnings + '</ul></section>'
                '<section class="card"><h2>全部策略指标</h2><div class="scroll"><table><thead><tr><th>策略</th><th>年化净收益</th><th>累计净收益</th><th>最大回撤</th><th>夏普</th><th>年化波动</th><th>订单数</th><th>末期现金</th></tr></thead><tbody>'
                + ''.join(rows) + '</tbody></table></div></section>' + ''.join(sections)
                + f'<section class="card warning"><h2>完整性与来源</h2><p>缺失策略：{escape(missing)}</p><p>错误：{escape(errors)}</p>'
                f'<p>协议SHA256：<code>{escape(summary["identity"]["protocol_sha256"])}</code></p><p>prepared SHA256：<code>{escape(summary["identity"]["prepared_data_sha256"])}</code></p>'
                '<p>相同目录summary.json、validation.json、cases、orders及nav提供机器可审计指标、SHA256与完整逐日数据。SVG使用每个交易日真实账本点，无收益标签筛选。</p></section></main></html>')
    require('<script' not in document.lower(), "报告必须自含无脚本")
    path = output / "report.html"
    temporary = output / ("report.html." + str(os.getpid()) + ".tmp")
    temporary.write_text(document, encoding="utf-8")
    temporary.replace(path)
    return path


def run(args):
    output = args.output_dir.resolve()
    require(output.parent.is_dir(), "输出父目录不存在")
    output.mkdir(exist_ok=True)
    for name in ("cases", "nav", "orders"):
        (output / name).mkdir(exist_ok=True)
    protocol = read_json(args.protocol)
    scope = protocol.get("historical_scope", {})
    execution = protocol.get("execution", {})
    if protocol.get("experiment_id") == "factor_combo_20261125_r1":
        require(scope.get("execution_start") == "20140101" and scope.get("end") == "20261104"
                and scope.get("training_start") == "20080101" and scope.get("years") == list(range(2014, 2027)), "正式协议训练/回测边界或年份不符")
        require(protocol.get("combination_sizes") == list(range(5, 41)) and protocol.get("models", {}).get("tasks") == ["ridge_best", "xgb_depth3"], "正式协议必须包含36规模和两个模型")
    options = {"prepared_data": str(args.prepared_data.resolve()), "universe_dir": str(args.universe_dir.resolve()),
               "output_dir": str(output), "prepared_hash": sha(args.prepared_data), "protocol_hash": sha(args.protocol),
               "start": str(scope.get("execution_start", scope.get("combination_start", "20140101"))),
               "end": str(scope.get("end", "20261231")), "top_n": int(execution.get("top_n", 100)),
               "initial_cash": float(execution.get("initial_cash_cny", 1_000_000)),
               "sell_tax": float(execution.get("sell_tax", execution.get("sell_tax_fixed_stress_assumption", .001))),
               "strict_historical_scope": protocol.get("experiment_id") == "factor_combo_20261125_r1"}
    require(options["top_n"] > 0 and options["initial_cash"] > 0 and 0 <= options["sell_tax"] < 1, "执行参数非法")
    constants = {"commission_rate": engine.COMMISSION_RATE, "minimum_commission_cny": engine.MIN_COMMISSION,
                 "slippage_each_side": engine.SLIPPAGE, "daily_amount_participation": engine.PARTICIPATION}
    for field, value in constants.items():
        require(float(execution.get(field, value)) == value, "协议费用与冻结规则不一致: " + field)
    require(scope.get("execution_start", options["start"]) == options["start"], "执行区间与协议不符")
    require(execution.get("base_engine_sha256", sha(frozen.__file__)) == sha(frozen.__file__), "旧冻结engine身份与新协议不符")
    require(protocol.get("data", {}).get("prepared_cache_sha256", options["prepared_hash"]) == options["prepared_hash"], "prepared缓存与新协议hash不符")
    require(execution.get("variants", list(VARIANTS)) == list(VARIANTS), "仓位变体必须为raw/fixed50")
    prepare_data(options)
    identity = {"driver_sha256": sha(__file__), "training_source_sha256": sha(Path(__file__).with_name("gpu_combo_search_20261125.py")), "frozen_engine_sha256": sha(frozen.__file__),
                "execution_engine_sha256": sha(engine.__file__), "protocol_sha256": options["protocol_hash"],
                "prepared_data_sha256": options["prepared_hash"], "universe_report_sha256": sha(args.universe_dir / "report.json"),
                "start": options["start"], "end": options["end"], "execution": {**constants, "top_n": options["top_n"],
                "initial_cash": options["initial_cash"], "sell_tax": options["sell_tax"]}}
    receipt = output / "identity.json"
    if receipt.exists():
        require(read_json(receipt) == identity, "输出目录实验身份变化，请使用新目录")
    else:
        atomic_json(receipt, identity)
    for source in (Path(__file__), Path(engine.__file__), Path(frozen.__file__), Path(__file__).with_name("gpu_combo_search_20261125.py"), args.protocol):
        name = "protocol.json" if source == args.protocol else source.name
        target = output / name
        if target.exists():
            require(sha(target) == sha(source), "快照与实际源不符: " + name)
        else:
            target.write_bytes(source.read_bytes())
    baseline_path = output / "baseline_signal.npy"
    baseline_identity = output / "baseline_signal.json"
    if baseline_path.exists():
        require(baseline_identity.exists() and read_json(baseline_identity)["identity"] == identity, "基线信号身份变化")
        require(read_json(baseline_identity)["sha256"] == sha(baseline_path), "基线信号hash变化")
    else:
        values = neutral3(DATA).to_numpy(np.float64)
        with baseline_path.with_suffix(".tmp").open("wb") as stream:
            np.save(stream, values, allow_pickle=False)
        baseline_path.with_suffix(".tmp").replace(baseline_path)
        atomic_json(baseline_identity, {"identity": identity, "sha256": sha(baseline_path), "definition": "同新资格池重算原反转/BP/Amihud行业内MAD+z及截面z"})
    tasks = [("baseline_neutral3_" + variant, None, variant, dict(identity, signal_sha256=sha(baseline_path))) for variant in VARIANTS]
    found, incomplete = {}, []
    for path in sorted(args.predictions_dir.rglob("*audit_manifest.json")):
        manifest = read_json(path)
        strategy = manifest.get("strategy_id")
        require(isinstance(strategy, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", strategy), "manifest策略标识无效")
        require(strategy not in found, "策略manifest重复: " + strategy)
        found[strategy] = path
        if not (manifest.get("complete") is True or manifest.get("status") == "complete"):
            incomplete.append(strategy)
            continue
        # 进入队列前验证全年度覆盖，任务内再次验证并载入。
        _, files = manifest_predictions(path, DATA, options)
        for variant in VARIANTS:
            tasks.append((strategy + "_" + variant, str(path.resolve()), variant,
                          dict(identity, prediction_manifest_sha256=sha(path), prediction_files=files)))
    native_root = args.predictions_dir / "checkpoints"
    if native_root.is_dir():
        required_years = sorted(set(int(str(DATA["dates"][i])[:4]) for i in np.flatnonzero(DATA["output_mask"])))
        for directory in sorted(native_root.glob("k*/*")):
            if not directory.is_dir() or not re.fullmatch(r"k\d{2}", directory.parent.name) or directory.name not in ("ridge", "xgb_depth3"):
                continue
            size = int(directory.parent.name[1:])
            strategy = "size" + str(size) + "_" + ("ridge_best" if directory.name == "ridge" else directory.name)
            if strategy in found:
                existing = Path(found[strategy])
                require(existing.is_file() and existing.name.endswith("audit_manifest.json")
                        and existing.parent.resolve() == directory.resolve(),
                        "不同来源策略重复: " + strategy)
                if strategy not in incomplete:
                    # 已校验的同目录manifest覆盖该原生产物，只加入一次交易队列。
                    continue
                require(False, "同目录manifest未完成，禁止改走原生路径: " + strategy)
            found[strategy] = directory
            if not all((directory / str(year) / "audit.json").is_file() for year in required_years):
                incomplete.append(strategy)
                continue
            _, files = native_predictions(directory, DATA, options)
            for variant in VARIANTS:
                tasks.append((strategy + "_" + variant, str(directory.resolve()), variant,
                              dict(identity, prediction_files_signature=signature(files), prediction_files=files)))
    model_section = protocol.get("models", {})
    sizes = protocol.get("combination_sizes", model_section.get("combination_sizes", list(range(5, 41))))
    models = model_section.get("tasks", ["ridge_best", "xgb_depth3"])
    expected = {"size" + str(size) + "_" + str(model) for size in sizes for model in models}
    errors, results = [], {}
    summary = {"identity": identity, "started_utc": now(), "research_status": "历史已被反复研究；年度时间顺序训练并非未触碰OOS；不保证未来回撤",
               "execution": "独立CPU顺序现金/股数账本；GPU只做批量数值验算", "expected_strategy_ids": sorted(expected),
               "discovered_strategy_ids": sorted(found), "incomplete_prediction_strategies": incomplete,
               "baseline": "新pool、新engine、2014起重新计算两仓位；禁止沿用旧性能数字", "strategies": results,
               "limitations": ["静态行业非PIT；PB披露时点和历史复权版本未审计", "日线开盘成交使用当日全日成交额作为事后容量近似，不能重建开盘排队", "复权股数调整为总回报近似；退市清算未知，停牌/缺行情旧仓保留估值", "股票池规则以协议data.universe为准；local_complete_case按用户要求仅检查本地行情完整性，不加载或补查ST；全区间完整性事后筛选存在样本选择/存续偏差；历史数据不等于独立样本外"]}
    atomic_json(output / "summary.json", summary)
    if args.workers == 1:
        for task in tasks:
            try:
                key, result = execute_case(task)
                results[key] = result
                atomic_json(output / "summary.json", summary)
            except Exception as error:
                errors.append({"case": task[0], "error": type(error).__name__ + ": " + str(error)})
    else:
        context = mp.get_context("spawn" if os.name == "nt" else "fork")
        initialization = {"initializer": prepare_data, "initargs": (options,)} if os.name == "nt" else {}
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=context, **initialization) as executor:
            futures = {executor.submit(execute_case, task): task[0] for task in tasks}
            for future in as_completed(futures):
                try:
                    key, result = future.result()
                    results[key] = result
                    atomic_json(output / "summary.json", summary)
                except Exception as error:
                    errors.append({"case": futures[future], "error": type(error).__name__ + ": " + str(error)})
    summary["errors"] = errors
    try:
        summary["gpu_validation"] = gpu_validate(results, output, options["initial_cash"], args.gpu_validation)
    except Exception as error:
        summary["gpu_validation"] = {"status": "failed", "passed": False, "error": str(error)}
        errors.append({"stage": "gpu_validation", "error": str(error)})
    available = {strategy for strategy in found if strategy not in incomplete}
    summary["missing_strategy_ids"] = sorted(expected - available)
    summary["unexpected_strategy_ids"] = sorted(available - expected)
    summary["completed_cases"] = len(results)
    summary["expected_cases"] = 2 + 2 * len(expected)
    complete = not errors and not summary["missing_strategy_ids"] and not summary["unexpected_strategy_ids"] and len(results) == summary["expected_cases"] and summary["gpu_validation"].get("passed")
    summary["status"] = "complete" if complete else "partial"
    summary["finished_utc"] = now()
    summary["case_checkpoint_sha256"] = {key: sha(output / "cases" / (key + ".json")) for key in results}
    report_path = write_report(output, summary)
    summary["report_html"] = report_path.name
    summary["report_html_sha256"] = sha(report_path)
    atomic_json(output / "summary.json", summary)
    atomic_json(output / "validation.json", {"identity": identity, "status": summary["status"], "errors": errors,
                "gpu": summary["gpu_validation"], "cases": {key: result["validation"] for key, result in results.items()}})
    print(json.dumps({"状态": summary["status"], "完成case": len(results), "错误": errors}, ensure_ascii=False), flush=True)
    return 0 if complete else 2


def self_test():
    checks = engine.run_self_test()
    panel = frozen.synthetic_panel(days=140, names=20)
    for field in ("open", "close", "pre_close", "adj_close"):
        panel[field] = 10.
    panel["high"], panel["low"] = 10.1, 9.9
    data = engine.prepare_panel(panel, sorted(panel.trade_date.unique())[125])
    dates, symbols = data["dates"], data["symbols"]
    data["pool"][:] = True
    data["name_known"] = pd.DataFrame(True, index=dates, columns=symbols)
    data["risk_excluded"] = pd.DataFrame(False, index=dates, columns=symbols)
    data["test_score"] = pd.DataFrame(np.tile(np.arange(20.), (140, 1)), index=dates, columns=symbols)
    data["risk_excluded"].iloc[126:, 19] = True
    data["name_known"].iloc[126:, 18] = False
    data["suspended"] = pd.DataFrame(False, index=dates, columns=symbols)
    data["suspended"].iloc[126:128, 19] = True
    result, frame = engine.run_strategy(data, "reversal_event", top_n=2, signal_key="test_score")
    orders = result["order_ledger"]
    assert any(order["ts_code"] == symbols[19] and order["side"] == "sell" and order["date"] == dates[128] for order in orders)
    assert not any(order["ts_code"] in (symbols[19], symbols[18]) and order["side"] == "buy" and order["date"] >= dates[126] for order in orders)
    assert frame.forced_exit_unfilled.iloc[1:3].min() >= 1
    validate_ledger(result, frame, orders, engine.INITIAL_CASH, .001)
    transient = {key: value.copy() if isinstance(value, (pd.DataFrame, pd.Series)) else value for key, value in data.items()}
    transient["risk_excluded"].iloc[127:, 19] = False
    transient_result, _ = engine.run_strategy(transient, "reversal_event", top_n=2, signal_key="test_score")
    assert any(order["ts_code"] == symbols[19] and order["side"] == "sell" and order["date"] == dates[128] for order in transient_result["order_ledger"])
    missing = {key: value.copy() if isinstance(value, (pd.DataFrame, pd.Series)) else value for key, value in data.items()}
    missing["test_score"].iloc[126:] = np.nan
    missing["pool"].iloc[126:, 17] = False
    _, missing_frame = engine.run_strategy(missing, "reversal_event", top_n=2, signal_key="test_score")
    assert missing_frame.cash.ge(-1e-8).all()
    blocked_entry = {key: value.copy() if isinstance(value, (pd.DataFrame, pd.Series)) else value for key, value in data.items()}
    blocked_entry["name_known"].iloc[125:, 19] = False
    blocked_result, _ = engine.run_strategy(blocked_entry, "reversal_event", top_n=2, signal_key="test_score")
    assert not any(order["side"] == "buy" and order["ts_code"] == symbols[19] for order in blocked_result["order_ledger"])
    with tempfile.TemporaryDirectory(prefix="combo_audit_") as temporary:
        root = Path(temporary)
        positions = np.arange(124, 139, dtype=np.int64)
        np.save(root / "positions.npy", positions)
        np.save(root / "prediction.npy", data["test_score"].to_numpy(np.float32)[positions])
        manifest = {"complete": True, "prepared_data_sha256": "fixture", "protocol_sha256": "fixture",
                    "predictions": [{"year": 2019, "prediction_path": "prediction.npy", "date_indices_path": "positions.npy",
                                     "prediction_sha256": sha(root / "prediction.npy"), "date_indices_sha256": sha(root / "positions.npy")} ]}
        universe = root / "universe"
        universe.mkdir()
        data["industry"] = pd.DataFrame("行业A", index=dates, columns=symbols)
        protocol = {"historical_scope": {"execution_start": str(dates[125]), "end": str(dates[-1])},
                    "combination_sizes": [5, 6], "models": {"tasks": ["ridge_best"]}}
        atomic_json(root / "protocol.json", protocol)
        with (root / "prepared.pkl").open("wb") as stream:
            pickle.dump(data, stream)
        prepared_hash, protocol_hash = sha(root / "prepared.pkl"), sha(root / "protocol.json")
        for field, value in (("eligible", data["pool"]), ("risk_excluded", data["risk_excluded"]), ("name_known", data["name_known"])):
            # fixture资格与ST/unknown状态保持相同边界。
            array = value.to_numpy(bool).copy()
            if field == "eligible":
                array &= data["name_known"].to_numpy() & ~data["risk_excluded"].to_numpy()
            np.save(universe / (field + ".npy"), array)
        atomic_json(universe / "dates.json", list(map(str, dates)))
        atomic_json(universe / "symbols.json", list(map(str, symbols)))
        np.save(universe / "status_known.npy", data["name_known"].to_numpy(bool))
        np.save(universe / "tradable.npy", ~data["suspended"].to_numpy(bool) & data["name_known"].to_numpy(bool))
        atomic_json(universe / "report.json", {"status": "ready", "status_source": "baostock_daily", "minimum_listing_sessions": 120, "blocking_reasons": [],
                    "input_files": {"prepared_data": {"sha256": prepared_hash}, "protocol": {"sha256": protocol_hash}},
                    "outputs": {name: {"sha256": sha(universe / name)} for name in ("eligible.npy", "risk_excluded.npy", "name_known.npy", "status_known.npy", "tradable.npy", "dates.json", "symbols.json")}})
        manifest.update(strategy_id="size5_ridge_best", size=5, model="ridge_best", prepared_data_sha256=prepared_hash, protocol_sha256=protocol_hash)
        manifest["predictions"][0]["year"] = 2019
        fixture_payload = {"source_sha256": sha(Path(__file__).with_name("gpu_combo_search_20261125.py")), "inputs": {"protocol": protocol_hash, "prepared_data": prepared_hash,
                                       "eligibility_report": sha(universe / "report.json")}}
        np.save(root / "coefficients.npy", np.ones(6))
        fixture_audit = {"completed_at_utc": now(), "test_positions": positions.tolist(), "signature_payload": fixture_payload,
                         "year": 2019, "combination_size": 5, "model": "ridge", "selected_indices": list(range(5)),
                         "run_signature": signature(fixture_payload), "train_label_end_index": 10, "first_test_signal_index": 124,
                         "inner_train_label_end_index": 1, "first_validation_signal_index": 50,
                         "historical_test_returns_used_for_selection": False, "model_file": "coefficients.npy",
                         "artifacts_sha256": {name: sha(root / name) for name in ("prediction.npy", "coefficients.npy")}}
        fixture_audit["audit_signature"] = signature(fixture_audit)
        atomic_json(root / "audit.json", fixture_audit)
        manifest["predictions"][0].update(audit_path="audit.json", audit_sha256=sha(root / "audit.json"))
        atomic_json(root / "audit_manifest.json", manifest)
        merged, _ = manifest_predictions(root / "audit_manifest.json", data,
                                         {"prepared_hash": prepared_hash, "protocol_hash": protocol_hash, "universe_dir": str(universe)})
        np.testing.assert_allclose(merged.iloc[positions], data["test_score"].iloc[positions])
        assert merged.iloc[:124].isna().all().all()
        manifest["predictions"][0]["year"] = 2020
        atomic_json(root / "wrong_manifest.json", manifest)
        try:
            manifest_predictions(root / "wrong_manifest.json", data, {"prepared_hash": prepared_hash, "protocol_hash": protocol_hash})
        except ValueError:
            pass
        else:
            raise AssertionError("错误年度必须被拒绝")
        manifest["predictions"][0]["year"] = 2019
        wrong_identity = dict(manifest, strategy_id="size6_ridge_best", size=6)
        atomic_json(root / "wrong_identity.json", wrong_identity)
        try:
            manifest_predictions(root / "wrong_identity.json", data,
                {"prepared_hash": prepared_hash, "protocol_hash": protocol_hash, "universe_dir": str(universe)})
        except ValueError:
            pass
        else:
            raise AssertionError("不同规模年度audit必须拒绝")
        options = argparse.Namespace(output_dir=root / "audit", prepared_data=root / "prepared.pkl", universe_dir=universe,
                                     predictions_dir=root, protocol=root / "protocol.json", workers=1, gpu_validation="optional")
        assert run(options) == 2
        summary_before = read_json(options.output_dir / "summary.json")
        assert summary_before["completed_cases"] == 4
        report = (options.output_dir / "report.html").read_text(encoding="utf-8")
        assert report.count('<details id=') == 4 and report.count('<svg ') == 8
        assert '<script' not in report.lower() and '未触碰独立样本外' in report
        assert sha(options.output_dir / "report.html") == summary_before["report_html_sha256"]
        assert run(options) == 2
        summary_after = read_json(options.output_dir / "summary.json")
        assert summary_before["case_checkpoint_sha256"] == summary_after["case_checkpoint_sha256"]
        native = root / "native"
        native.mkdir()
        atomic_json(native / "dates.json", list(map(str, dates)))
        atomic_json(native / "symbols.json", list(map(str, symbols)))
        payload = {"source_sha256": sha(Path(__file__).with_name("gpu_combo_search_20261125.py")), "inputs": {"protocol": protocol_hash, "prepared_data": prepared_hash,
                              "eligibility_report": sha(universe / "report.json")}}
        atomic_json(native / "run_identity.json", {"signature_payload": payload, "run_signature": signature(payload)})
        annual = native / "checkpoints" / "k05" / "ridge" / "2019"
        annual.mkdir(parents=True)
        np.save(annual / "prediction.npy", data["test_score"].to_numpy(np.float32)[positions])
        np.save(annual / "coefficients.npy", np.ones(6))
        audit = {"completed_at_utc": now(), "signature_payload": payload, "run_signature": signature(payload),
                 "test_positions": positions.tolist(), "year": 2019, "combination_size": 5, "model": "ridge",
                 "model_file": "coefficients.npy", "train_label_end_index": 10, "first_test_signal_index": 124,
                 "inner_train_label_end_index": 1, "first_validation_signal_index": 50,
                 "historical_test_returns_used_for_selection": False, "selected_indices": list(range(5)),
                 "artifacts_sha256": {name: sha(annual / name) for name in ("prediction.npy", "coefficients.npy")}}
        audit["audit_signature"] = signature(audit)
        atomic_json(annual / "audit.json", audit)
        native_options = {"protocol_hash": protocol_hash, "prepared_hash": prepared_hash, "universe_dir": str(universe)}
        native_matrix, _ = native_predictions(annual.parent, data, native_options)
        np.testing.assert_allclose(native_matrix.iloc[positions], data["test_score"].iloc[positions])
        options.predictions_dir, options.output_dir, options.workers = native, root / "audit_native", 2
        assert run(options) == 2
        assert read_json(options.output_dir / "summary.json")["completed_cases"] == 4
        native_manifest = dict(read_json(root / "audit_manifest.json"))
        native_manifest["predictions"] = [dict(native_manifest["predictions"][0],
            prediction_path="2019/prediction.npy", date_indices_path="2019/positions.npy",
            audit_path="2019/audit.json", audit_sha256=sha(annual / "audit.json"))]
        np.save(annual / "positions.npy", positions)
        native_manifest["predictions"][0]["date_indices_sha256"] = sha(annual / "positions.npy")
        atomic_json(annual.parent / "audit_manifest.json", native_manifest)
        options.output_dir = root / "audit_native_manifest"
        assert run(options) == 2
        assert read_json(options.output_dir / "summary.json")["completed_cases"] == 4
        bad_payload = {**payload, "source_sha256": "tampered"}
        atomic_json(native / "run_identity.json", {"signature_payload": bad_payload, "run_signature": signature(bad_payload)})
        try:
            native_predictions(annual.parent, data, native_options)
        except ValueError:
            pass
        else:
            raise AssertionError("旧训练源码必须拒绝")
    checks.update(dynamic_risk_exit="PASS", unknown_name_execution_block="PASS", suspended_exit_retry="PASS", independent_cash_order_replay="PASS",
                  execution_day_unknown_new_entry_rejected="PASS", annual_prediction_position_merge="PASS", wrong_execution_year_rejected="PASS",
                  native_annual_audit_discovery="PASS", full_cpu_pipeline="PASS", checkpoint_resume_hash_invariance="PASS",
                  partial_nonzero_exit="PASS", automatic_selfcontained_report="PASS")
    print(json.dumps(checks, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("prepared-data", "universe-dir", "predictions-dir", "output-dir", "protocol"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--gpu-validation", choices=("required", "optional"), default="required")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if not all((args.prepared_data, args.universe_dir, args.predictions_dir, args.output_dir, args.protocol)):
        parser.error("必须提供--prepared-data --universe-dir --predictions-dir --output-dir --protocol")
    require(args.workers > 0, "workers必须为正整数")
    require(args.predictions_dir.is_dir(), "predictions-dir不存在")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
