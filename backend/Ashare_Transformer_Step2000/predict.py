"""Run the frozen A-share Transformer, step 2000, on standardized factor windows."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="第 2,000 步冻结 Transformer。默认使用 CPU，可用 --device cuda:0 指定 CUDA。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "解压并进入本目录，建议使用 64 位 Python 3.11。\n"
            "安装依赖：python -m pip install -r requirements.txt\n"
            "Windows / Linux 如需 CPU 版，先运行：\n"
            "  python -m pip install torch --index-url https://download.pytorch.org/whl/cpu\n"
            "验证环境：python predict.py --self-test\n"
            "示例推理：python predict.py --input example_input.npy --output predictions.npy\n\n"
            "输入：NumPy .npy 数组，形状 [N, 60, 50] 或单条 [60, 50]。交易日从旧到新，\n"
            "第 60 日为信号日。特征轴严格按 factor_catalog_20261125_r1.json 的列表顺序。\n"
            "输入为训练口径的标准化因子分数。原始因子先应用清单指定的方向、按当日共同池筛选，\n"
            "再对行业内和全截面依次做稳健标准化。入选股票的连续 60 日应均在共同池内，\n"
            "且每天至少有 40 个有限分数。输入中剩下的缺失分数由脚本填零。\n\n"
            "输出：形状 [N, 20]，样本顺序与输入一致。值是累计收益的小数形式。\n"
            "第 k 列对应自信号日后第 1 个交易日开盘至第 k+1 个交易日开盘的累计收益。\n"
            "如需 T 日收盘选股评分，可使用最后一列。实际运行需自行准备行情和因子分数。"
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--self-test", action="store_true", help="用包内合成输入校验前向输出")
    mode.add_argument("--input", type=Path, help="已标准化因子分数的 .npy 文件")
    parser.add_argument("--output", type=Path, help="预测结果路径，使用 .npy 后缀")
    parser.add_argument("--device", default="cpu", help="例如 cpu、cuda:0 或 mps")
    parser.add_argument("--batch-size", type=int, default=32, help="推理批大小，默认 32")
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size 必须为正整数")
    if args.input and (args.output is None or args.output.suffix.lower() != ".npy"):
        parser.error("--input 模式需要指定 --output predictions.npy")
    if args.output and args.output.exists():
        parser.error(f"输出文件已存在，请指定新路径：{args.output}")

    try:
        import numpy as np
        import torch
    except ImportError as error:
        parser.exit(1, f"依赖未安装：{error}。请运行 python -m pip install -r requirements.txt\n")

    from model import QuantFactorTransformer

    config = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    weights_path = ROOT / "weights.pt"
    for path in (weights_path, ROOT / "factor_catalog_20261125_r1.json"):
        if sha256(path) != config["sha256"][path.name]:
            parser.exit(1, f"文件 SHA-256 校验失败：{path.name}\n")

    model_args = config["model_args"]
    seq_len, n_factors = model_args["seq_len"], model_args["n_factors"]
    horizon = model_args["pred_horizon"]
    source = ROOT / "example_input.npy" if args.self_test else args.input
    assert source is not None
    inputs = np.load(source, allow_pickle=False, mmap_mode="r")
    if inputs.ndim == 2:
        inputs = inputs[None, :, :]
    if inputs.ndim != 3 or inputs.shape[1:] != (seq_len, n_factors) or not len(inputs):
        parser.error(f"输入形状应为 [{seq_len}, {n_factors}] 或 [N, {seq_len}, {n_factors}]。")
    if inputs.dtype.kind != "f":
        parser.error("输入需要浮点类型，建议保存为 float32。")

    device = torch.device(args.device)
    if device.type == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA 不可用，请使用 --device cpu 或检查目标设备的 PyTorch 安装。")
    if device.type == "mps" and not torch.backends.mps.is_available():
        parser.error("MPS 不可用，请使用 --device cpu。")
    if device.type == "cpu":
        torch.set_num_threads(min(4, torch.get_num_threads()))
    model = QuantFactorTransformer(**model_args)
    state = torch.load(weights_path, map_location="cpu", weights_only=True)
    model.load_state_dict(state, strict=True)
    del state
    model.eval().to(device)
    predictions = np.empty((len(inputs), horizon), dtype=np.float32)
    with torch.inference_mode():
        for start in range(0, len(inputs), args.batch_size):
            batch = inputs[start:start + args.batch_size].astype(np.float32, copy=True)
            finite = np.isfinite(batch)
            below_min = (finite.sum(axis=2) < config["min_finite_factors_per_day"]).any(axis=1)
            bad = np.flatnonzero(below_min)
            if len(bad):
                parser.error(f"第 {start + int(bad[0]) + 1} 条样本有交易日的有限因子数低于 40。")
            batch[~finite] = 0.0
            predictions[start:start + len(batch)] = model(torch.from_numpy(batch).to(device)).float().cpu().numpy()
    if not np.isfinite(predictions).all():
        parser.exit(1, "模型输出包含非有限值，请检查输入的数据范围。\n")
    if args.self_test:
        expected = np.load(ROOT / "example_expected.npy", allow_pickle=False)
        np.testing.assert_allclose(predictions, expected, rtol=2e-3, atol=5e-5)
        max_diff = float(np.max(np.abs(predictions - expected)))
        print(f"SELF_TEST_OK device={device} torch={torch.__version__} shape={predictions.shape} max_abs_diff={max_diff:.3g}")
    else:
        assert args.output is not None
        with args.output.open("xb") as stream:
            np.save(stream, predictions, allow_pickle=False)
        print(f"Saved {predictions.shape[0]} predictions × {horizon} horizons to {args.output}")


if __name__ == "__main__":
    main()
