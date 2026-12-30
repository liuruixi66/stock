#!/usr/bin/env python3
"""组合实验全日期轴因子评分；原始公式用冻结catalog，归一化强制CUDA。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pickle
import tempfile
import time
import warnings

import numpy as np
import pandas as pd

import factor_catalog_20261125 as fc

NORMALIZATION = {
    "version": 1,
    "direction": "catalog direction applied exactly once before normalization",
    "stage1": "per-date industry robust z; missing industry excluded",
    "stage2": "per-date cross-section robust z",
    "median": "linear 0.5 quantile; even-count middle values averaged",
    "clip": "median +/- 3 * 1.4826 * MAD only when MAD > 0",
    "std": "population ddof=0; <=1e-15 yields zero for valid cells",
    "missing": "nonfinite, ineligible and missing industry remain NaN; no filling",
    "compute_dtype": "float64",
    "storage_dtype": "float32",
    "market_return": "factor_catalog.market_return with pool replaced by full-axis eligible",
    "timing": "T close features; downstream execution must lag to T+1",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def atomic_json(path, value):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_array(path, values):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            np.save(stream, values, allow_pickle=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def file_lock(path, *, blocking=False):
    # 操作系统持有锁，异常退出自动释放；锁文件本身保留以避免inode竞争。
    stream = Path(path).open("a+b")
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise RuntimeError("输出目录正由其他进程持锁: " + str(path)) from error
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError as error:
                raise RuntimeError("输出目录正由其他进程持锁: " + str(path)) from error
        acquired = True
        yield
    finally:
        if acquired:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def ensure_json(path, value):
    if Path(path).exists():
        require(read_json(path) == value, "已有元数据不一致，请使用新目录: " + str(path))
    else:
        atomic_json(path, value)


def cuda_device(local_gpu):
    try:
        import torch
    except ImportError as error:
        raise RuntimeError("正式评分强制CUDA；必须安装CUDA版PyTorch，禁止CPU fallback") from error
    require(torch.cuda.is_available(), "CUDA不可用；正式评分禁止CPU fallback")
    require(local_gpu < torch.cuda.device_count(), "local-gpu超出当前CUDA可见设备范围")
    torch.cuda.set_device(local_gpu)
    device = torch.device("cuda", local_gpu)
    probe = torch.tensor([1.0, 2.0, 3.0, 4.0], dtype=torch.float64, device=device)
    require(float(torch.quantile(probe, 0.5).item()) == 2.5, "CUDA偶数中位数语义不符")
    return torch, device


def robust_z_cuda(values, torch):
    """按行做robust z；nanquantile使用与pandas相同的线性0.5分位数。"""
    values = torch.where(torch.isfinite(values), values, torch.nan)
    median = torch.nanquantile(values, 0.5, dim=1, keepdim=True, interpolation="linear")
    mad = torch.nanquantile((values - median).abs(), 0.5, dim=1,
                            keepdim=True, interpolation="linear")
    width = 3.0 * 1.4826 * mad
    clipped = torch.maximum(torch.minimum(values, median + width), median - width)
    clipped = torch.where(mad > 0, clipped, values)
    valid = torch.isfinite(clipped)
    count = valid.sum(dim=1, keepdim=True)
    safe_count = count.clamp_min(1)
    mean = torch.where(valid, clipped, 0.0).sum(dim=1, keepdim=True) / safe_count
    centered = clipped - mean
    variance = torch.where(valid, centered.square(), 0.0).sum(dim=1, keepdim=True) / safe_count
    std = variance.sqrt()
    normalized = torch.where(std > 1e-15, centered / std.clamp_min(1e-15), clipped * 0.0)
    return torch.where(valid, normalized, torch.nan)


def industry_codes(industry):
    """静态行业保留一维轴，逐日行业保留二维轴；缺失编码为-1。"""
    static = bool((industry.nunique(axis=0, dropna=False) <= 1).all())
    if static:
        codes, labels = pd.factorize(industry.iloc[0], sort=False)
    else:
        codes, labels = pd.factorize(industry.to_numpy().ravel(), sort=False)
        codes = codes.reshape(industry.shape)
    return np.asarray(codes, dtype=np.int32), len(labels), static


def normalize_cuda(raw, eligible, codes, direction, torch, device, block_days=1024):
    require(raw.shape == eligible.shape, "归一化输入与eligible形状不一致")
    require(direction in (-1, 1), "因子方向必须为固定+1/-1")
    static = codes.ndim == 1
    require(codes.shape == ((raw.shape[1],) if static else raw.shape), "行业编码形状不一致")
    output = np.full(raw.shape, np.nan, dtype=np.float32)
    static_groups = None
    if static:
        static_groups = [(int(group), torch.as_tensor(np.flatnonzero(codes == group),
                          dtype=torch.long, device=device)) for group in np.unique(codes) if group >= 0]
    with torch.inference_mode():
        for start in range(0, len(raw), block_days):
            end = min(start + block_days, len(raw))
            values = torch.as_tensor(np.array(raw[start:end], dtype=np.float64, copy=True), device=device)
            mask = torch.as_tensor(np.asarray(eligible[start:end]), dtype=torch.bool, device=device)
            values = torch.where(mask & torch.isfinite(values), values * direction, torch.nan)
            within = torch.full_like(values, torch.nan)
            if static:
                for _, columns in static_groups:
                    within[:, columns] = robust_z_cuda(values.index_select(1, columns), torch)
            else:
                block_codes = codes[start:end]
                for group in np.unique(block_codes):
                    if group < 0:
                        continue
                    columns_np = np.flatnonzero((block_codes == group).any(axis=0))
                    columns = torch.as_tensor(columns_np, dtype=torch.long, device=device)
                    membership = torch.as_tensor(block_codes[:, columns_np] == group, device=device)
                    subset = torch.where(membership, values.index_select(1, columns), torch.nan)
                    normalized = robust_z_cuda(subset, torch)
                    within[:, columns] = torch.where(membership, normalized, within.index_select(1, columns))
            output[start:end] = robust_z_cuda(within, torch).to(dtype=torch.float32).cpu().numpy()
    torch.cuda.synchronize(device)
    return output


def robust_z_numpy(values):
    """独立CPU参考实现，仅供自测，不作为正式路径。"""
    values = np.array(values, dtype=np.float64, copy=True)
    values[~np.isfinite(values)] = np.nan
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        median = np.nanmedian(values, axis=1, keepdims=True)
        mad = np.nanmedian(np.abs(values - median), axis=1, keepdims=True)
        clipped = np.clip(values, median - 3 * 1.4826 * mad, median + 3 * 1.4826 * mad)
        clipped = np.where(mad > 0, clipped, values)
        mean = np.nanmean(clipped, axis=1, keepdims=True)
        std = np.nanstd(clipped, axis=1, keepdims=True, ddof=0)
        out = np.divide(clipped - mean, std, out=np.zeros_like(clipped), where=std > 1e-15)
    out[~np.isfinite(clipped)] = np.nan
    return out


def robust_z_pandas(values):
    series = pd.Series(values, dtype=np.float64).replace([np.inf, -np.inf], np.nan)
    finite = series.dropna()
    if finite.empty:
        return series
    median = finite.median()
    mad = (finite - median).abs().median()
    if mad > 0:
        series = series.clip(median - 3 * 1.4826 * mad, median + 3 * 1.4826 * mad)
    std = series.std(ddof=0)
    if not np.isfinite(std) or std <= 1e-15:
        return series * 0.0
    return (series - series.mean()) / std


def normalize_reference(raw, eligible, codes, direction, *, pandas_reference=False):
    result = np.full(raw.shape, np.nan, dtype=np.float64)
    oriented = np.where(eligible & np.isfinite(raw), raw * direction, np.nan)
    for row in range(len(raw)):
        groups = codes if codes.ndim == 1 else codes[row]
        for group in np.unique(groups):
            if group < 0:
                continue
            columns = groups == group
            vector = oriented[row, columns]
            result[row, columns] = (robust_z_pandas(vector).to_numpy() if pandas_reference else
                                    robust_z_numpy(vector[None, :])[0])
        result[row] = (robust_z_pandas(result[row]).to_numpy() if pandas_reference else
                       robust_z_numpy(result[row:row + 1])[0])
    return result.astype(np.float32)


def validate_data(data, eligible, protocol):
    dates, symbols = data.get("dates"), data.get("symbols")
    require(isinstance(dates, pd.Index) and dates.is_unique and dates.is_monotonic_increasing,
            "prepared日期必须为有序唯一pandas Index")
    require(isinstance(symbols, pd.Index) and symbols.is_unique, "prepared证券轴必须为唯一pandas Index")
    require(len(dates) > 0 and len(symbols) > 0, "prepared轴不能为空")
    require(all(isinstance(day, str) and len(day) == 8 and day.isdigit() for day in dates),
            "prepared日期必须为YYYYMMDD")
    shape = (len(dates), len(symbols))
    require(eligible.dtype == np.dtype(bool) and eligible.shape == shape,
            "eligible-file必须为bool npy且保留完整prepared形状")
    fields = {field for spec in fc.catalog() for field in spec["fields"]} | {"industry"}
    for field in sorted(fields):
        frame = data.get(field)
        require(isinstance(frame, pd.DataFrame) and frame.index.equals(dates) and
                frame.columns.equals(symbols), "prepared字段缺失或轴不一致: " + field)
    scope = protocol["historical_scope"]
    require(dates[0] == scope["factor_warmup_start"], "全日期轴起点与协议不符")
    require(dates[-1] == scope["end"], "全日期轴终点与协议不符")
    require(list(shape) == protocol["data"]["shape"], "prepared形状与协议不符")
    return shape


def validate_protocol(protocol, protocol_path, identity):
    require(isinstance(protocol, dict), "协议必须为JSON对象")
    require(protocol["factors"]["source_sha256"] == identity["catalog_source_sha256"], "catalog源码SHA与协议不符")
    require(protocol["data"]["prepared_cache_sha256"] == identity["prepared_sha256"], "prepared缓存SHA与协议不符")
    require(protocol["factors"]["count"] == 50 and protocol["factors"]["direction_applied_once"] is True,
            "协议因子数量/单次方向约束不符")
    require(protocol["factors"]["score_dtype"] == "float32", "协议评分精度不符")
    require(protocol["models"]["gpu_required"] is True and protocol["models"]["cpu_fallback"] is False,
            "协议必须强制CUDA且禁止CPU fallback")
    require(protocol["historical_scope"]["factor_warmup_start"] == "20060104" and
            protocol["historical_scope"]["end"] == "20261104", "协议全轴范围不符")
    location = Path(protocol["catalog_json"])
    catalog_path = location if location.is_absolute() else protocol_path.parent / location
    require(read_json(catalog_path) == fc.catalog(), "catalog_json必须与冻结50因子完整spec一致")
    return catalog_path.resolve()


def validate_universe(report_path, eligible_path, data, identity):
    require(report_path.parent.resolve() == eligible_path.parent.resolve(), "资格报告必须与eligible同目录")
    report_hash = sha256(report_path)
    report = read_json(report_path)
    require(report["status"] == "ready", "资格报告未ready，禁止正式评分")
    require(report["minimum_listing_sessions"] == 120, "资格报告上市年龄规则必须为120市场交易日")
    require(not report.get("blocking_reasons"), "资格报告仍有阻断原因")
    require(report["input_files"]["prepared_data"]["sha256"] == identity["prepared_sha256"],
            "资格报告prepared绑定不符")
    require(report["input_files"]["protocol"]["sha256"] == identity["protocol_sha256"],
            "资格报告protocol绑定不符")
    outputs = report["outputs"]
    require({eligible_path.name, "dates.json", "symbols.json"} <= set(outputs), "资格报告缺少必要输出SHA")
    for filename, details in outputs.items():
        require(Path(filename).name == filename and "/" not in filename and "\\" not in filename,
                "资格报告输出路径非法")
        require(sha256(report_path.parent / filename) == details["sha256"], "资格输出SHA不一致: " + filename)
    require(outputs[eligible_path.name]["sha256"] == identity["eligible_sha256"], "eligible SHA与资格报告不符")
    require(read_json(report_path.parent / "dates.json") == list(map(str, data["dates"])) and
            read_json(report_path.parent / "symbols.json") == list(map(str, data["symbols"])), "资格报告日期/证券轴不符")
    for item in report["input_files"].values():
        if item.get("path") and item.get("sha256"):
            input_path = Path(item["path"])
            require(input_path.is_file() and sha256(input_path) == item["sha256"],
                    "资格原始输入缺失或SHA发生变化: " + str(input_path))
    require(sha256(report_path) == report_hash, "校验过程中资格报告发生变化")
    return report_hash


def validated_checkpoint(root, spec, identity, shape):
    path = root / "audits" / (spec["id"] + ".json")
    if not path.exists():
        return None
    record = read_json(path)
    require(record.get("identity") == identity, "因子检查点身份不一致: " + spec["id"])
    require(record.get("spec") == spec, "因子检查点固定定义不一致: " + spec["id"])
    relative = "scores/" + spec["id"] + ".npy"
    require(record.get("score_file") == relative, "因子检查点文件路径不一致")
    score_file = root / relative
    require(score_file.is_file() and record.get("score_sha256") == sha256(score_file),
            "因子检查点评分文件缺失或SHA不一致: " + spec["id"])
    values = np.load(score_file, mmap_mode="r", allow_pickle=False)
    require(values.shape == shape and values.dtype == np.dtype(np.float32), "检查点评分形状/类型不一致")
    require(record.get("shape") == list(shape), "检查点审计形状不一致")
    return record


def prepare(args):
    torch, device = cuda_device(args.local_gpu)
    prepared_path = Path(args.prepared_data).resolve()
    eligible_path = Path(args.eligible_file).resolve()
    protocol_path = Path(args.protocol).resolve()
    protocol_digest = sha256(protocol_path)
    protocol = read_json(protocol_path)
    require(sha256(protocol_path) == protocol_digest, "读取时协议发生变化")
    input_stats = {str(path): (path.stat().st_size, path.stat().st_mtime_ns)
                   for path in (prepared_path, eligible_path)}
    identity = {
        "prepared_sha256": sha256(prepared_path),
        "eligible_sha256": sha256(eligible_path),
        "protocol_sha256": protocol_digest,
        "catalog_source_sha256": sha256(fc.__file__),
        "score_source_sha256": sha256(__file__),
        "normalization": NORMALIZATION,
        "catalog": fc.catalog(),
    }
    catalog_path = validate_protocol(protocol, protocol_path, identity)
    identity["catalog_json_sha256"] = sha256(catalog_path)
    eligible = np.load(eligible_path, mmap_mode="r", allow_pickle=False)
    # prepared是用户显式指定的可信内部缓存，不接受外部下载的pickle。
    with prepared_path.open("rb") as stream:
        data = pickle.load(stream)
    shape = validate_data(data, eligible, protocol)
    report_path = (Path(args.universe_report).resolve() if args.universe_report else
                   eligible_path.parent / "report.json")
    identity["universe_report_sha256"] = validate_universe(report_path, eligible_path, data, identity)
    data["pool"] = pd.DataFrame(eligible, index=data["dates"], columns=data["symbols"], copy=False)
    codes, group_count, static = industry_codes(data["industry"])
    root = Path(args.output_dir).resolve()
    require(root.parent.is_dir(), "输出目录父目录不存在: " + str(root.parent))
    root.mkdir(exist_ok=True)
    (root / "scores").mkdir(exist_ok=True)
    (root / "audits").mkdir(exist_ok=True)
    with file_lock(root / f".scores_shard{args.shard}.lock"):
        with file_lock(root / ".scores_axes.lock", blocking=True):
            ensure_json(root / "identity.json", identity)
            ensure_json(root / "dates.json", list(map(str, data["dates"])))
            ensure_json(root / "symbols.json", list(map(str, data["symbols"])))
            axes_hashes = {name + "_sha256": sha256(root / (name + ".json")) for name in ("dates", "symbols")}
            manifest = {
                "identity": identity,
                "shape": list(shape),
                "dtype": "float32",
                "full_prepared_axis": True,
                "axes": axes_hashes,
                "factors": [{"id": spec["id"], "score_file": "scores/" + spec["id"] + ".npy",
                             "audit_file": "audits/" + spec["id"] + ".json", "shard": index % 2}
                            for index, spec in enumerate(fc.catalog())],
                "completion": "Only factors with verified per-factor audit and score SHA are complete",
            }
            ensure_json(root / "scores_manifest.json", manifest)
        identity["axes"] = axes_hashes
        gpu = {"local_gpu": args.local_gpu, "name": torch.cuda.get_device_name(device),
               "torch_version": torch.__version__, "cuda_version": torch.version.cuda,
               "normalization_device": str(device), "cpu_fallback": False}
        artifacts = []
        for index, spec in enumerate(fc.catalog()):
            if index % 2 != args.shard:
                continue
            record = validated_checkpoint(root, spec, identity, shape)
            if record is not None:
                print(json.dumps({"status": "verified_checkpoint", "factor": spec["id"], "utc": utc_now()}), flush=True)
                artifacts.append({"id": spec["id"], "audit_sha256": sha256(root / "audits" / (spec["id"] + ".json"))})
                continue
            started = time.monotonic()
            print(json.dumps({"status": "computing_raw", "factor": spec["id"], "shard": args.shard,
                              "device": str(device), "utc": utc_now()}), flush=True)
            raw = fc.compute_raw(data, spec)
            require(raw.index.equals(data["dates"]) and raw.columns.equals(data["symbols"]), "原始公式轴发生变化")
            values = normalize_cuda(raw.to_numpy(copy=False), eligible, codes, spec["direction"],
                                    torch, device, args.block_days)
            del raw
            require(not np.isinf(values).any() and not np.isfinite(values[~eligible]).any(),
                    "评分包含inf或eligible外有效值")
            require(sha256(fc.__file__) == identity["catalog_source_sha256"] and
                    sha256(__file__) == identity["score_source_sha256"] and
                    sha256(protocol_path) == identity["protocol_sha256"] and
                    sha256(catalog_path) == identity["catalog_json_sha256"] and
                    sha256(report_path) == identity["universe_report_sha256"], "执行期间源码/协议/资格报告发生变化")
            for input_path in (prepared_path, eligible_path):
                stat = input_path.stat()
                require((stat.st_size, stat.st_mtime_ns) == input_stats[str(input_path)],
                        "执行期间输入缓存发生变化: " + str(input_path))
            score_file = "scores/" + spec["id"] + ".npy"
            atomic_array(root / score_file, values)
            record = {
                "identity": identity, "spec": spec, "score_file": score_file,
                "score_sha256": sha256(root / score_file), "shape": list(shape), "dtype": "float32",
                "direction_application_count": 1, "industry_static": static, "industry_group_count": group_count,
                "finite_count": int(np.isfinite(values).sum()),
                "all_missing_dates": int((~np.isfinite(values).any(axis=1)).sum()),
                "gpu": gpu, "shard": args.shard, "elapsed_seconds": time.monotonic() - started,
                "completed_at_utc": utc_now(),
            }
            del values
            audit_path = root / "audits" / (spec["id"] + ".json")
            atomic_json(audit_path, record)
            artifacts.append({"id": spec["id"], "audit_sha256": sha256(audit_path)})
            print(json.dumps({"status": "factor_complete", "factor": spec["id"],
                              "elapsed_seconds": record["elapsed_seconds"], "utc": utc_now()}), flush=True)
        receipt = {"identity": identity, "shard": args.shard, "factor_count": len(artifacts),
                   "artifacts": artifacts, "gpu": gpu, "completed_at_utc": utc_now()}
        atomic_json(root / f"scores_shard{args.shard}.json", receipt)
        return {"status": "completed", "shard": args.shard, "factor_count": len(artifacts),
                "output_dir": str(root), "shape": list(shape), "gpu": gpu}


def self_test(*, gpu=False, local_gpu=0):
    rng = np.random.default_rng(20261125)
    raw = rng.normal(size=(19, 48))
    raw[0] = np.nan
    raw[1] = 7.0
    raw[2, :8] = [1, 1, 1, 1, 1, 1, 1, 100]
    raw[3, :8] = [1, 2, 3, 4, 20, 30, 40, 10000]
    raw[4, :8] = [np.inf, -np.inf, np.nan, 2, 2, 2, 2, 2]
    raw[5, :8] = np.arange(8) * 1e-17
    raw[6, :8] = [0, 0, 0, 0, 0, 0, 0, 1e-16]
    eligible = rng.random(raw.shape) > 0.15
    eligible[0] = False
    eligible[7] = False
    static = np.repeat(np.arange(6, dtype=np.int32), 8)
    static[-3:] = -1
    dynamic = np.broadcast_to(static, raw.shape).copy()
    dynamic[8:, :12] = 6
    dynamic[12, :] = -1
    dynamic[13:, 20:25] = 7
    checked = []
    torch = device = None
    if gpu:
        torch, device = cuda_device(local_gpu)
    for mode, codes in (("static", static), ("daily", dynamic)):
        for direction in (-1, 1):
            expected = normalize_reference(raw, eligible, codes, direction, pandas_reference=True)
            observed = normalize_reference(raw, eligible, codes, direction)
            np.testing.assert_allclose(observed, expected, rtol=2e-6, atol=2e-6, equal_nan=True)
            require(not np.isfinite(expected[~eligible]).any(), "参考实现泄漏eligible外值")
            require(not np.isfinite(expected[0]).any() and not np.isfinite(expected[7]).any(), "空池没有保持NaN")
            if gpu:
                for block_days in (1, 7, 128):
                    actual = normalize_cuda(raw, eligible, codes, direction, torch, device, block_days)
                    np.testing.assert_allclose(actual, expected, rtol=3e-6, atol=3e-6, equal_nan=True)
                prefix_codes = codes if codes.ndim == 1 else codes[:10]
                prefix = normalize_cuda(raw[:10], eligible[:10], prefix_codes, direction, torch, device, 4)
                np.testing.assert_allclose(prefix, expected[:10], rtol=3e-6, atol=3e-6, equal_nan=True)
            checked.append({"industry": mode, "direction": direction})
    for codes in (static, dynamic):
        frame_codes = np.broadcast_to(codes, raw.shape)
        industry = pd.DataFrame(np.where(frame_codes < 0, None, frame_codes.astype(object)))
        encoded, _, is_static = industry_codes(industry)
        require(is_static == (codes.ndim == 1), "静态/逐日行业识别错误")
        missing = np.broadcast_to(encoded, raw.shape) < 0
        np.testing.assert_array_equal(missing, frame_codes < 0)
    # 对检查点完整性、篡改拒绝和文件锁使用真实文件，全部位于自动回收的临时目录。
    with tempfile.TemporaryDirectory(prefix="combo_scores_test_") as temporary:
        root = Path(temporary)
        (root / "audits").mkdir()
        (root / "scores").mkdir()
        spec = fc.catalog()[0]
        identity = {"synthetic": True}
        values = np.array([[np.nan, 0.0], [1.0, -1.0]], dtype=np.float32)
        relative = "scores/" + spec["id"] + ".npy"
        atomic_array(root / relative, values)
        record = {"identity": identity, "spec": spec, "score_file": relative,
                  "score_sha256": sha256(root / relative), "shape": [2, 2]}
        atomic_json(root / "audits" / (spec["id"] + ".json"), record)
        require(validated_checkpoint(root, spec, identity, (2, 2)) == record, "完整检查点无法恢复")
        atomic_array(root / relative, values + 1)
        try:
            validated_checkpoint(root, spec, identity, (2, 2))
        except ValueError:
            pass
        else:
            raise AssertionError("被篡改的评分检查点未拒绝")
        with file_lock(root / ".test.lock"):
            try:
                with file_lock(root / ".test.lock"):
                    raise AssertionError("重复进程锁未拒绝")
            except RuntimeError:
                pass
        with file_lock(root / ".test.lock"):
            pass
        eligible_path = root / "eligible.npy"
        atomic_array(eligible_path, np.ones((2, 2), dtype=bool))
        atomic_json(root / "dates.json", ["20060104", "20261104"])
        atomic_json(root / "symbols.json", ["合成甲", "合成乙"])
        catalog_path = root / "catalog.json"
        atomic_json(catalog_path, fc.catalog())
        protocol_path = root / "protocol.json"
        protocol = {"catalog_json": "catalog.json", "factors": {"source_sha256": sha256(fc.__file__),
                    "count": 50, "direction_applied_once": True, "score_dtype": "float32"},
                    "data": {"prepared_cache_sha256": "synthetic_prepared", "shape": [2, 2]},
                    "models": {"gpu_required": True, "cpu_fallback": False},
                    "historical_scope": {"factor_warmup_start": "20060104", "end": "20261104"}}
        atomic_json(protocol_path, protocol)
        identity = {"catalog_source_sha256": sha256(fc.__file__), "prepared_sha256": "synthetic_prepared",
                    "protocol_sha256": sha256(protocol_path), "eligible_sha256": sha256(eligible_path)}
        require(validate_protocol(protocol, protocol_path, identity) == catalog_path.resolve(), "严格协议未通过")
        invalid = dict(protocol, factors=dict(protocol["factors"], source_sha256="wrong"))
        try:
            validate_protocol(invalid, protocol_path, identity)
        except ValueError:
            pass
        else:
            raise AssertionError("错误因子源码SHA未阻断")
        report_path = root / "report.json"
        report = {"status": "ready", "minimum_listing_sessions": 120, "blocking_reasons": [],
                  "input_files": {"prepared_data": {"sha256": "synthetic_prepared"},
                                  "protocol": {"path": str(protocol_path), "sha256": sha256(protocol_path)}},
                  "outputs": {name: {"sha256": sha256(root / name)} for name in
                              ("eligible.npy", "dates.json", "symbols.json")}}
        atomic_json(report_path, report)
        synthetic_data = {"dates": ["20060104", "20261104"], "symbols": ["合成甲", "合成乙"]}
        validate_universe(report_path, eligible_path, synthetic_data, identity)
        for mutation in (dict(report, status="blocked"),
                         dict(report, input_files=dict(report["input_files"], protocol={"sha256": "wrong"}))):
            atomic_json(report_path, mutation)
            try:
                validate_universe(report_path, eligible_path, synthetic_data, identity)
            except ValueError:
                pass
            else:
                raise AssertionError("blocked或错协议资格报告未阻断")
        atomic_json(report_path, report)
        atomic_array(eligible_path, np.zeros((2, 2), dtype=bool))
        try:
            validate_universe(report_path, eligible_path, synthetic_data, identity)
        except ValueError:
            pass
        else:
            raise AssertionError("资格输出篡改未阻断")
    catalog_test = fc.test_synthetic()
    return {"status": "passed", "synthetic_only": True, "numpy_pandas_cases": checked,
            "checkpoint_tamper_and_locks": "passed", "catalog_factor_count": catalog_test["factor_count"],
            "gpu_comparison": "passed" if gpu else "not_run; use --gpu-self-test on CUDA host",
            "float32_tolerance": {"rtol": 3e-6, "atol": 3e-6}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-data")
    parser.add_argument("--eligible-file")
    parser.add_argument("--universe-report", help="默认eligible同目录/report.json，正式评分必须ready且完整SHA校验")
    parser.add_argument("--output-dir")
    parser.add_argument("--local-gpu", type=int, choices=(0, 1), default=0)
    parser.add_argument("--shard", type=int, choices=(0, 1))
    parser.add_argument("--protocol")
    parser.add_argument("--block-days", type=int, default=1024)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--gpu-self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test or args.gpu_self_test:
        result = self_test(gpu=args.gpu_self_test, local_gpu=args.local_gpu)
    else:
        for name in ("prepared_data", "eligible_file", "output_dir", "shard", "protocol"):
            if getattr(args, name) is None:
                parser.error("正式评分缺少--" + name.replace("_", "-"))
        if args.block_days < 1:
            parser.error("--block-days必须为正整数")
        result = prepare(args)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
