"""Validation-only selection for v3 anti-overfitting candidates; holdout is never opened."""
from __future__ import annotations
import json, hashlib, os
from pathlib import Path
V3 = Path(__file__).resolve().parent
def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(16 * 1024 * 1024), b""): h.update(c)
    return h.hexdigest()
def load(p): return json.loads(Path(p).read_text(encoding="utf-8"))
def atomic(p, obj):
    p = Path(p); tmp = p.with_name(p.name + ".writing"); tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8"); os.replace(tmp, p)
def row_from_metrics(name, source, m, h, cfg):
    vs = m["validation_summary"]; best = [e for e in h["history"] if e["epoch"] == m["best_epoch"]]; assert len(best) == 1
    ic = float(vs["rank_ic_mean"]); ex = float(vs["top20_excess_20d_mean"])
    return {"candidate": name, "source": source, "val_rank_ic": ic, "val_top20_excess_20d": ex, "val_joint_score": ic + ex, "val_mse_all20_at_best_epoch": float(best[0]["val_mse_all20"]), "val_best_epoch_training_ic": float(m["best_val_rank_ic"]), "val_top20_mean_20d": float(vs["top20_mean_20d_mean"]), "val_positive_ic_rate": float(vs["positive_ic_rate"]), "best_epoch": int(m["best_epoch"]), "epochs_run": int(m["epochs_run"]), "total_parameters": int(m["total_parameters"]), "config": cfg}
def main():
    tp = V3 / "protocol_tuning.json"; t = load(tp); tsha = sha256(tp); seed = int(t["tuning_seed"]); rows = []
    for name in t["candidate_model_training_configs"]:
        d = V3 / "tuning" / name / ("seed_%d" % seed); mp = d / "metrics.json"
        if not mp.exists(): raise FileNotFoundError("missing completed tuning metrics: %s" % mp)
        m = load(mp); assert m.get("smoke") is False and m.get("status") == "completed", name
        assert m.get("protocol_sha256") == tsha, f"{name}: protocol hash mismatch"
        assert m.get("validation_only") is True and m.get("holdout_loaded") is False, f"{name}: not validation-only"
        assert m.get("config") == t["candidate_model_training_configs"][name], f"{name}: config mismatch"
        assert sha256(d / "best.pt") == m["best_checkpoint_sha256"], f"{name}: checkpoint hash mismatch"
        h = load(d / "training_history.json"); assert h["protocol_sha256"] == tsha and len(h["history"]) == m["epochs_run"]
        for forbidden in ["test_summary", "predictions_test_sha256", "predictions_trade_sha256"]: assert forbidden not in m, f"{name}: holdout leak"
        rows.append(row_from_metrics(name, "new_v3_tuning", m, h, t["candidate_model_training_configs"][name]))
    rp = Path(t["reference_baseline"]["metrics_file"]); assert sha256(rp) == t["reference_baseline"]["metrics_sha256"]
    rm = load(rp); assert rm.get("validation_only") is True and rm.get("smoke") is False; rh = load(rp.parent / "training_history.json")
    rows.append(row_from_metrics("baseline_reference", "existing_v2_validation_only", rm, rh, t["reference_baseline"]["config"]))
    assert abs(t["reference_baseline"]["val_joint_score"] - rows[-1]["val_joint_score"]) < 1e-15
    rows.sort(key=lambda r: (-r["val_joint_score"], r["val_mse_all20_at_best_epoch"]))
    chosen = rows[0]["candidate"]
    out = {"selection_rule": t["selection_rule"], "selection_metric": t["selection_metric"], "tuning_seed": seed, "tuning_protocol_sha256": tsha, "validation_only": True, "selection_uses_holdout": False, "selected_name": chosen, "ranking": [dict(r, rank=i + 1) for i, r in enumerate(rows)], "next_step": f"Run build_v3_protocols.py --final-select {chosen}, then train three fresh final seeds."}
    ap = V3 / "selection.json"; atomic(ap, out); print("SELECTED", chosen); print(json.dumps([{k: r[k] for k in ["rank", "candidate", "val_rank_ic", "val_top20_excess_20d", "val_joint_score", "val_mse_all20_at_best_epoch", "best_epoch", "epochs_run"]} for r in out["ranking"]], ensure_ascii=False, indent=2)); print("SELECTION_SHA", sha256(ap))
if __name__ == "__main__": main()
