"""Pre-register isolated v3 anti-overfitting candidates and bind validation-only final selection."""
from __future__ import annotations
import argparse, json, hashlib
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
V3 = Path(__file__).resolve().parent
V2 = ROOT / "transformer_v2"
V1 = ROOT / "transformer"
def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(16 * 1024 * 1024), b""): h.update(c)
    return h.hexdigest()
def load(p): return json.loads(Path(p).read_text(encoding="utf-8"))
def save(p, obj): Path(p).write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

def base_config(v2t):
    c = dict(v2t["candidate_model_training_configs"]["compact_reg"])
    c.update({"ema_decay": None, "ema_warmup": True, "drop_path_max": 0.0, "feature_noise_std": 0.0, "label_shrink": 0.0, "consistency_weight": 0.0})
    return c

def make(base, **kw):
    c = dict(base); c.update(kw); return c

def write_tuning():
    v2p = V2 / "protocol_tuning.json"; v2f = V2 / "protocol_final.json"; v1p = V1 / "protocol.json"
    v2t = load(v2p); v2final = load(v2f); v1 = load(v1p); base = base_config(v2t)
    candidates = {
        "ema995": make(base, ema_decay=0.995),
        "droppath20": make(base, drop_path_max=0.20),
        "ema995_droppath20": make(base, ema_decay=0.995, drop_path_max=0.20),
        "strong_reg": make(base, dropout=0.30, weight_decay=0.10),
        "input_noise05": make(base, feature_noise_std=0.05),
        "rdrop05": make(base, consistency_weight=0.5),
        "label_smooth10": make(base, label_shrink=0.10),
    }
    ref_p = V2 / "tuning" / "compact_reg" / "seed_20261230" / "metrics.json"; ref = load(ref_p)
    assert ref["validation_only"] is True and ref["smoke"] is False and ref["status"] == "completed"
    ref_score = float(ref["validation_summary"]["rank_ic_mean"]) + float(ref["validation_summary"]["top20_excess_20d_mean"])
    proto = {
        "experiment_id": "full_a_transformer_v3_regularization_20261230",
        "created_local_date": "2026-12-30", "status": "pre_registered_before_v3_optimization",
        "purpose": "Test mainstream large-model anti-overfitting mechanisms on the frozen full-A compact_reg Transformer; validation-only screening with a joint ranking and top-20 excess score.",
        "parent_protocol_file": str(v2p), "parent_protocol_sha256": sha256(v2p),
        "parent_final_protocol_file": str(v2f), "parent_final_protocol_sha256": sha256(v2f),
        "parent_v1_protocol_sha256": sha256(v1p),
        "data": dict(v1["data"]), "split": v1["split"],
        "tuning_seed": int(v2t["tuning_seed"]),
        "base_config": base, "candidate_model_training_configs": candidates,
        "reference_baseline": {"description": "Existing v2 compact_reg tuning seed, identical split and frozen backbone. Reused only for validation comparison; never retrained or overwritten.", "config": dict(v2t["candidate_model_training_configs"]["compact_reg"]), "metrics_file": str(ref_p), "metrics_sha256": sha256(ref_p), "val_joint_score": ref_score},
        "fixed_training": dict(v2t["fixed_training"]),
        "anti_overfit_definitions": {
            "ema_decay": "Exponential moving average of all model state tensors after each optimizer step, Timm warmup decay=min(target,(1+step)/(10+step)); if enabled, validation and best checkpoint use EMA weights.",
            "drop_path_max": "Stochastic depth on encoder residual blocks, linearly increasing rates 0..max over layers; independent per sample, identity at eval.",
            "feature_noise_std": "Add zero-mean Gaussian noise with this std to standardized 60x50 factor windows during training only.",
            "label_shrink": "Continuous label smoothing y=(1-eps)*y+eps*train_mean_y_by_horizon, reducing extreme target magnitude during training.",
            "consistency_weight": "R-Drop: two dropout forward passes, loss=0.5*MSE(p1,y)+0.5*MSE(p2,y)+weight*MSE(p1,p2).",
            "classic": "dropout and AdamW weight_decay remain config fields; early stopping, gradient clipping and best-checkpoint restore remain active.",
        },
        "selection_metric": "val_joint_score = validation_summary.rank_ic_mean + validation_summary.top20_excess_20d_mean",
        "selection_rule": "After all candidates complete non-smoke validation-only tuning, rank candidates and frozen v2 compact_reg reference by val_joint_score descending; tie-break lower val_mse_all20 at best epoch. Select highest. No holdout inputs or outputs may be read by tuning/selection.",
        "candidate_count": len(candidates),
        "tuning_evaluation": "Only validation 2021-2023. Tune runs must not load holdout inputs, compute holdout predictions or report holdout metrics. Monitor-model validation RankIC controls best checkpoint and early stopping identically for all candidates.",
        "final_training_plan": {"seeds": [20270103, 20270104, 20270105], "fresh_initialization_per_seed": True, "note": "New seeds distinct from v2; selected config retrained from scratch for all three seeds."},
        "disclosure": ["Seven predefined anti-overfitting candidates are screened on one tuning seed; selection on validation introduces optimism and multiple-comparison risk.", "Validation 2021-2023 and holdout 2024-2026 were observed in earlier work. Final holdout is historical re-use, not pristine future evidence.", "The joint score adds rank IC and Top20 excess (same dimensionless scale) to avoid selecting only overall ranking while ignoring head alpha; it was registered before any v3 run.", "All candidates start from the v2 compact_reg config; differences are limited to listed regularization fields."],
        "limitations": list(v2final.get("limitations", v1.get("limitations", []))) + ["Anti-overfitting can reduce variance but may underfit; validation gains do not guarantee backtest or future gains."],
        "outputs_dir": str(V3),
    }
    out = V3 / "protocol_tuning.json"; save(out, proto); print("WROTE", out, "sha", sha256(out), "candidates", len(candidates))

def write_final(selected):
    tp = V3 / "protocol_tuning.json"; selp = V3 / "selection.json"; t = load(tp); sel = load(selp); v2f = load(V2 / "protocol_final.json")
    assert sel["selected_name"] == selected and sel["tuning_protocol_sha256"] == sha256(tp) and sel["validation_only"] is True and sel["selection_uses_holdout"] is False
    if selected == "baseline_reference": cfg = dict(t["base_config"])
    else: assert selected in t["candidate_model_training_configs"]; cfg = dict(t["candidate_model_training_configs"][selected])
    proto = {
        "experiment_id": "full_a_transformer_v3_final_20261230", "created_local_date": "2026-12-30", "status": "pre_registered_before_v3_final_training",
        "purpose": "Fresh-seed final evaluation of the validation-selected v3 anti-overfitting Transformer config.",
        "protocol_tuning_sha256": sha256(tp), "selection_file": str(selp), "selection_sha256": sha256(selp),
        "selected_name": selected, "selected_config": cfg, "config": cfg, "seeds": list(t["final_training_plan"]["seeds"]),
        "data": dict(t["data"]), "split": t["split"], "training_fixed": dict(t["fixed_training"]),
        "training": cfg, "evaluation": v2f["evaluation"], "backtest_plan": v2f["backtest_plan"], "limitations": t["limitations"],
        "v3_disclosure": ["Config selected using validation 2021-2023 among seven predefined regularization candidates plus frozen v2 compact_reg reference; selection optimism remains.", "Three fresh seeds 20270103/20270104/20270105 are trained from scratch; ensemble averages per-date cross-sectional z-scores of the three scores.", "Holdout 2024-2026 was inspected in earlier experiments and is not a pristine future sample."],
        "artifacts_dir": str(V3),
    }
    out = V3 / "protocol_final.json"; save(out, proto); print("WROTE", out, "sha", sha256(out), "selected", selected)

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--final-select", default=""); a = ap.parse_args()
    write_final(a.final_select) if a.final_select else write_tuning()
