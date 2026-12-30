"""Full-A Transformer v3: validation-only anti-overfitting ablation, frozen-protocol final seeds."""
from __future__ import annotations
import argparse, json, os, random, sys, time, hashlib
from pathlib import Path
import numpy as np
import torch
import torch.nn.functional as F
V3 = Path(__file__).resolve().parent; ROOT = V3.parent; V1 = ROOT / "transformer"; CACHE = V1 / "cache"; FULL_A = ROOT.parent / "full_a_rebuild_20261230"
sys.path.insert(0, str(V1)); sys.path.insert(0, str(V3))
import train_full_a_transformer as b
from anti_overfit import ModelEMA, apply_stochastic_depth, add_feature_noise, smooth_regression_targets, rdrop_consistency_mse, build_regularization_summary
def cfg_hash(cfg): return hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["tune", "final"], required=True)
    ap.add_argument("--name", default=""); ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--device", default="cuda:0"); ap.add_argument("--resume", action="store_true"); ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--limit-train-batches", type=int, default=3); ap.add_argument("--limit-val-batches", type=int, default=3)
    args = ap.parse_args()
    if args.stage == "tune":
        pfile = V3 / "protocol_tuning.json"; proto = b.load_json(pfile); assert args.name in proto["candidate_model_training_configs"], f"unknown candidate {args.name}"
        cfg = dict(proto["candidate_model_training_configs"][args.name]); fixed = proto["fixed_training"]; seed = int(proto["tuning_seed"]); stage_tag = "tune"; assert args.seed in (0, seed)
        outdir = (V3 / "tuning_smoke" / args.name) if args.smoke else (V3 / "tuning" / args.name / f"seed_{seed}")
    else:
        pfile = V3 / "protocol_final.json"; proto = b.load_json(pfile); cfg = dict(proto["selected_config"]); fixed = proto["training_fixed"]; seed = int(args.seed); stage_tag = "final"
        assert seed in [int(s) for s in proto["seeds"]], f"seed {seed} not pre-registered in final protocol"
        outdir = (V3 / "final_smoke" / f"seed_{seed}") if args.smoke else (V3 / "runs" / f"seed_{seed}")
    psha = b.sha256(pfile); cfgh = cfg_hash(cfg); outdir = outdir.resolve(); outdir.mkdir(parents=True, exist_ok=True)
    if (outdir / "metrics.json").exists(): raise FileExistsError(f"already completed: {outdir}")
    if (outdir / "last.pt").exists() and not args.resume: raise FileExistsError(f"partial output exists; use --resume: {outdir}")
    print("stage", args.stage, "name", args.name or proto.get("selected_name"), "seed", seed, "smoke", args.smoke, "protocol_sha", psha, "config_sha", cfgh, "outdir", outdir, flush=True)
    meta = b.load_json(CACHE / "cache_meta.json"); data_proto = proto["data"]
    assert b.sha256(CACHE / "cache_meta.json") == data_proto["cache_meta_sha256"], "cache metadata hash mismatch"
    for key, fn in [("cache_sha256", meta["cache_file"]), ("adj_open_sha256", meta["adj_open_file"]), ("history_ok_sha256", meta["history_ok_file"]), ("sample_index_sha256", meta["sample_index_file"])]:
        got = b.sha256(fn); assert got == meta[key] == data_proto[key], (key, got, meta[key], data_proto[key])
    print("cache hashes verified", flush=True)
    npz = np.load(CACHE / "sample_index_weekly.npz", allow_pickle=False)
    train_t = npz["train_t"].astype(np.int32); train_s = npz["train_s"].astype(np.int32); val_t = npz["val_t"].astype(np.int32); val_s = npz["val_s"].astype(np.int32)
    assert len(train_t) == proto["split"]["train"]["samples"] and len(val_t) == proto["split"]["validation"]["samples"]
    cache = np.load(meta["cache_file"], mmap_mode="r"); assert cache.shape == (5880, 5060, 50) and cache.dtype == np.float16
    dates = [str(d) for d in meta["dates"]]; symbols = [str(s) for s in meta["symbols"]]; assert len(dates) == 5060 and len(symbols) == 5880
    adj_open = np.load(meta["adj_open_file"]); y_train = b.make_targets(train_t, train_s, adj_open); y_val = b.make_targets(val_t, val_s, adj_open)
    blocks = b.val_blocks(val_t); assert len(blocks) == proto["split"]["validation"]["signal_dates"]
    torch.manual_seed(seed); np.random.seed(seed); random.seed(seed); torch.cuda.manual_seed_all(seed); torch.backends.cuda.matmul.allow_tf32 = True; torch.backends.cudnn.benchmark = True
    device = torch.device(args.device); Model = b.load_model_class()
    model_args = {"n_factors": 50, "d_model": int(cfg["d_model"]), "nhead": int(cfg["nhead"]), "num_encoder_layers": int(cfg["num_encoder_layers"]), "dim_feedforward": int(cfg["dim_feedforward"]), "dropout": float(cfg["dropout"]), "seq_len": 60, "pred_horizon": 20, "n_stocks": 5880}
    model = Model(**model_args); apply_stochastic_depth(model, float(cfg.get("drop_path_max", 0.0)))
    total_params = sum(p.numel() for p in model.parameters()); trainable = sum(p.numel() for p in model.parameters() if p.requires_grad); model = model.to(device)
    ema = None if cfg.get("ema_decay") is None else ModelEMA(model, float(cfg["ema_decay"]), bool(cfg.get("ema_warmup", True)))
    monitor = "ema" if ema is not None else "live"
    reg_summary = build_regularization_summary(model, cfg)
    print("model params", total_params, trainable, "monitor", monitor, "regularization", json.dumps(reg_summary), flush=True)
    opt = torch.optim.AdamW(model.parameters(), lr=float(cfg["lr"]), weight_decay=float(cfg["weight_decay"]))
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, mode="max", factor=0.5, patience=2, min_lr=1e-5)

    start_epoch = 0; history = []; best_ic = -float("inf"); best_epoch = -1; bad_epochs = 0; stop_best = -float("inf"); stop_epoch = -1
    if args.resume and (outdir / "last.pt").exists():
        ck = torch.load(outdir / "last.pt", map_location="cpu", weights_only=False); assert ck.get("config_sha") == cfgh and ck.get("protocol_sha256") == psha, "resume protocol/config mismatch"
        model.load_state_dict(ck["model_state_dict"]); opt.load_state_dict(ck["optimizer_state_dict"]); scheduler.load_state_dict(ck["scheduler_state_dict"])
        if ema is not None:
            assert "ema_state_dict" in ck and "ema_step" in ck; ema.module.load_state_dict(ck["ema_state_dict"]); ema.step = int(ck["ema_step"])
        start_epoch = int(ck["epoch_completed"]) + 1; history = ck["history"]; best_ic = float(ck["best_ic"]); best_epoch = int(ck["best_epoch"]); bad_epochs = int(ck["bad_epochs"]); stop_best = float(ck.get("stop_best", best_ic)); stop_epoch = int(ck.get("stop_epoch", best_epoch))
        torch.set_rng_state(ck["torch_rng_state"]); torch.cuda.set_rng_state_all(ck["cuda_rng_state"]); print("resumed from epoch", start_epoch + 1, "best_ic", best_ic, flush=True)
    batch = int(fixed["batch_size"]); max_epochs = 1 if args.smoke else int(fixed["max_epochs"]); patience = int(fixed["early_stopping"]["patience"]); min_delta = float(fixed["early_stopping"]["min_delta"])
    y_center = torch.from_numpy(np.mean(y_train, axis=0).astype(np.float32)).to(device)
    noise_std = float(cfg.get("feature_noise_std", 0.0)); label_shrink = float(cfg.get("label_shrink", 0.0)); consistency_weight = float(cfg.get("consistency_weight", 0.0))
    assert noise_std >= 0.0 and 0.0 <= label_shrink < 1.0 and consistency_weight >= 0.0
    val_lim = args.limit_val_batches if args.smoke else None
    for epoch in range(start_epoch, max_epochs):
        t0 = time.time(); model.train()
        if ema is not None: ema.module.eval()
        rng = np.random.default_rng(seed * 1000003 + epoch); perm = rng.permutation(len(train_t)); n_batches = (len(perm) + batch - 1) // batch
        if args.smoke: n_batches = min(n_batches, args.limit_train_batches)
        run_loss = 0.0; run_mse = 0.0; run_n = 0
        print(f"EPOCH_START {epoch+1}/{max_epochs} train_samples={len(train_t)} batches={n_batches} monitor={monitor}", flush=True)
        for bi in range(n_batches):
            idx = perm[bi * batch:(bi + 1) * batch]; x = torch.from_numpy(b.gather_windows(cache, train_t[idx], train_s[idx])).to(device)
            x = add_feature_noise(x, noise_std)
            y = torch.from_numpy(y_train[idx]).to(device); yt = smooth_regression_targets(y, y_center, label_shrink)
            opt.zero_grad(set_to_none=True)
            with torch.autocast(device_type="cuda", dtype=torch.bfloat16):
                pred1 = model(x)
                if consistency_weight > 0.0: pred2 = model(x)
            p1f = pred1.float()
            if consistency_weight > 0.0:
                p2f = pred2.float(); mse_data = 0.5 * (F.mse_loss(p1f, yt) + F.mse_loss(p2f, yt)); loss = mse_data + consistency_weight * rdrop_consistency_mse(p1f, p2f)
            else:
                mse_data = F.mse_loss(p1f, yt); loss = mse_data
            assert torch.isfinite(loss), f"nonfinite loss at epoch {epoch+1} batch {bi}"
            loss.backward(); torch.nn.utils.clip_grad_norm_(model.parameters(), float(fixed["grad_clip"])); opt.step()
            if ema is not None: ema.update(model)
            run_loss += float(loss.detach().item()) * len(idx); run_mse += float(mse_data.detach().item()) * len(idx); run_n += len(idx)
            if (bi + 1) % 200 == 0 or bi + 1 == n_batches: print(f"  batch {bi+1}/{n_batches} train_loss_running={run_loss/max(run_n,1):.6f} train_mse_running={run_mse/max(run_n,1):.6f} elapsed={time.time()-t0:.1f}s", flush=True)

        train_loss = run_loss / max(run_n, 1); train_mse = run_mse / max(run_n, 1); tv = time.time()
        live_loss, live_ic, _ = b.validate_epoch(model, cache, val_t, val_s, y_val, blocks, device, batch=256, limit_batches=val_lim)
        if ema is not None: val_loss, val_ic, _ = b.validate_epoch(ema.module, cache, val_t, val_s, y_val, blocks, device, batch=256, limit_batches=val_lim)
        else: val_loss, val_ic = live_loss, live_ic
        lr_now = float(opt.param_groups[0]["lr"]); ema_step = ema.step if ema is not None else 0
        print(f"EPOCH_END {epoch+1} train_loss={train_loss:.6f} train_mse={train_mse:.6f} val_mse_all20={val_loss:.6f} val_rank_ic={val_ic:.6f} live_val_rank_ic={live_ic:.6f} lr={lr_now:.8g} ema_step={ema_step} train_sec={tv-t0:.1f} val_sec={time.time()-tv:.1f}", flush=True)
        history.append({"epoch": epoch + 1, "train_loss": train_loss, "train_mse_data": train_mse, "val_mse_all20": val_loss, "val_rank_ic": val_ic, "val_mse_all20_live": live_loss, "val_rank_ic_live": live_ic, "lr": lr_now, "ema_step": ema_step, "monitor_model": monitor, "train_seconds": tv - t0, "val_seconds": time.time() - tv})
        history_payload = {"history": history, "protocol_sha256": psha, "seed": seed, "smoke": bool(args.smoke), "config": cfg, "config_sha256": cfgh}
        b.save_json(outdir / "training_history.json", history_payload)
        if val_ic > best_ic:
            best_ic = val_ic; best_epoch = epoch + 1; active_model = ema.module if ema is not None else model
            checkpoint = {"model_state_dict": b.to_cpu(active_model.state_dict()), "model_args": model_args, "epoch": best_epoch, "val_rank_ic": best_ic, "monitor_model": monitor, "protocol_sha256": psha, "seed": seed, "smoke": bool(args.smoke), "config": cfg, "config_sha256": cfgh}
            b.atomic_torch_save(outdir / "best.pt", checkpoint); print("  saved best.pt epoch", best_epoch, "tracked_ic", best_ic, "monitor", monitor, flush=True)
        scheduler.step(val_ic)
        if val_ic > stop_best + min_delta: stop_best = val_ic; stop_epoch = best_epoch; bad_epochs = 0
        else: bad_epochs += 1
        last_ck = {"model_state_dict": b.to_cpu(model.state_dict()), "optimizer_state_dict": b.to_cpu(opt.state_dict()), "scheduler_state_dict": scheduler.state_dict(), "epoch_completed": epoch, "history": history, "best_ic": best_ic, "best_epoch": best_epoch, "bad_epochs": bad_epochs, "stop_best": stop_best, "stop_epoch": stop_epoch, "torch_rng_state": torch.get_rng_state(), "cuda_rng_state": torch.cuda.get_rng_state_all(), "config_sha": cfgh, "config": cfg, "protocol_sha256": psha}
        if ema is not None: last_ck.update({"ema_state_dict": b.to_cpu(ema.module.state_dict()), "ema_step": ema.step})
        b.atomic_torch_save(outdir / "last.pt", last_ck)
        if bad_epochs >= patience: print("EARLY_STOP at epoch", epoch + 1, "best_epoch", best_epoch, "best_ic", best_ic, flush=True); break
    assert (outdir / "best.pt").exists(), "no checkpoint saved"; ck = torch.load(outdir / "best.pt", map_location="cpu", weights_only=False); assert ck.get("monitor_model") == monitor; model.load_state_dict(ck["model_state_dict"]); model = model.to(device); model.eval(); print("loaded best epoch", ck["epoch"], "val_rank_ic", ck["val_rank_ic"], "monitor", monitor, flush=True)
    history_payload = {"history": history, "protocol_sha256": psha, "seed": seed, "smoke": bool(args.smoke), "config": cfg, "config_sha256": cfgh}; b.save_json(outdir / "training_history.json", history_payload)
    if args.smoke:
        sm = {"smoke": True, "protocol_sha256": psha, "config": cfg, "config_sha256": cfgh, "best_epoch": int(ck["epoch"]), "val_rank_ic_best_during_training": float(ck["val_rank_ic"]), "monitor_model": monitor, "note": "limited batches; NOT a research result"}; b.save_json(outdir / "smoke.json", sm); print("SMOKE_DONE", json.dumps(sm), flush=True); return
    eligible = np.load(FULL_A / "universe" / "eligible.npy", mmap_mode="r"); forward = np.load(FULL_A / "r3" / "forward20_selected_full_a.npy", mmap_mode="r")
    val_p = b.predict_last(model, cache, val_t, val_s, device, batch=256); val_positions = np.unique(val_t).astype(np.int32); val_rows = b.flat_to_score_rows(val_t, val_s, val_p, val_positions, len(symbols), len(dates)); val_recs, val_summary = b.evaluate_rows(val_rows, val_positions, dates, eligible, forward, top_n=20)
    b.write_csv(outdir / "validation_metrics.csv", val_recs); np.savez_compressed(outdir / "predictions_validation_weekly.npz", positions=val_positions, scores=val_rows, dates=np.array([dates[i] for i in val_positions]))
    common = {"status": "completed", "smoke": False, "experiment_id": proto["experiment_id"], "stage": stage_tag, "protocol_sha256": psha, "config_sha256": cfgh, "config": cfg, "name": args.name or proto.get("selected_name"), "cache_meta_sha256": proto["data"]["cache_meta_sha256"], "code_file": str(Path(__file__).resolve()), "code_sha256": b.sha256(__file__), "base_trainer_file": str((V1 / "train_full_a_transformer.py").resolve()), "base_trainer_sha256": b.sha256(V1 / "train_full_a_transformer.py"), "model_source_file": str(b.OLD_MODEL.resolve()), "model_source_sha256": b.sha256(b.OLD_MODEL), "anti_overfit_file": str((V3 / "anti_overfit.py").resolve()), "anti_overfit_sha256": b.sha256(V3 / "anti_overfit.py"), "seed": seed, "monitor_model": monitor, "ema_steps_total": ema.step if ema is not None else 0, "regularization": reg_summary, "best_epoch": int(ck["epoch"]), "epochs_run": len(history), "best_val_rank_ic": float(ck["val_rank_ic"]), "best_checkpoint_file": str((outdir / "best.pt").resolve()), "best_checkpoint_sha256": b.sha256(outdir / "best.pt"), "model_args": ck["model_args"], "total_parameters": total_params, "trainable_parameters": trainable, "train_samples": int(len(train_t)), "validation_samples": int(len(val_t)), "validation_summary": val_summary, "predictions_validation_sha256": b.sha256(outdir / "predictions_validation_weekly.npz"), "training_history_file": str((outdir / "training_history.json").resolve()), "training_history_sha256": b.sha256(outdir / "training_history.json"), "target_std_by_horizon_train": [float(x) for x in np.std(y_train, axis=0)], "target_mean_by_horizon_train": [float(x) for x in np.mean(y_train, axis=0)]}
    if args.stage == "tune":
        for forbidden in ["test_summary", "predictions_test_sha256", "predictions_trade_sha256"]: assert forbidden not in common
        common.update({"validation_only": True, "holdout_loaded": False}); b.save_json(outdir / "metrics.json", common); print("TUNE_DONE", json.dumps({"name": args.name, "best_epoch": common["best_epoch"], "epochs_run": common["epochs_run"], "val_rank_ic": val_summary.get("rank_ic_mean"), "top20_excess": val_summary.get("top20_excess_20d_mean"), "val_joint_score": float(val_summary.get("rank_ic_mean")) + float(val_summary.get("top20_excess_20d_mean"))}), flush=True); return

    hold_t = npz["holdout_t"].astype(np.int32); hold_s = npz["holdout_s"].astype(np.int32); assert len(hold_t) == proto["split"]["holdout"]["samples"]; y_hold = b.make_targets(hold_t, hold_s, adj_open)
    hold_p = b.predict_last(model, cache, hold_t, hold_s, device, batch=256); hold_positions = np.unique(hold_t).astype(np.int32); hold_rows = b.flat_to_score_rows(hold_t, hold_s, hold_p, hold_positions, len(symbols), len(dates)); test_recs, test_summary = b.evaluate_rows(hold_rows, hold_positions, dates, eligible, forward, top_n=20); b.write_csv(outdir / "test_metrics.csv", test_recs); np.savez_compressed(outdir / "predictions_test_weekly.npz", positions=hold_positions, scores=hold_rows, dates=np.array([dates[i] for i in hold_positions]))
    trade_pos = b.trading_positions(dates, start="20240101", end="20261104", cadence=5); assert len(trade_pos) == 138; hist = np.load(meta["history_ok_file"]); pref = np.zeros((hist.shape[0] + 1, hist.shape[1]), dtype=np.int32); np.cumsum(hist, axis=0, dtype=np.int32, out=pref[1:]); trade_rows = np.full((len(trade_pos), len(symbols)), np.nan, dtype=np.float32)
    for r, t in enumerate(trade_pos):
        valid = (pref[t + 1] - pref[t - 59]) == 60; idx = np.flatnonzero(valid).astype(np.int32); tt = np.full(len(idx), t, dtype=np.int32); p = b.predict_last(model, cache, tt, idx, device, batch=256); trade_rows[r, idx] = p; print("trade_pred", r + 1, len(trade_pos), dates[t], "candidates", len(idx), flush=True)
    np.savez_compressed(outdir / "predictions_weekly_trade.npz", positions=np.asarray(trade_pos, dtype=np.int32), scores=trade_rows, dates=np.array([dates[i] for i in trade_pos]))
    common.update({"test_summary": test_summary, "predictions_test_sha256": b.sha256(outdir / "predictions_test_weekly.npz"), "predictions_trade_sha256": b.sha256(outdir / "predictions_weekly_trade.npz"), "test_first_signal": dates[int(hold_positions.min())], "test_last_signal": dates[int(hold_positions.max())], "trade_first_signal": dates[trade_pos[0]], "trade_last_signal": dates[trade_pos[-1]], "holdout_samples": int(len(hold_t)), "holdout_loaded_for_training_or_selection": False})
    b.save_json(outdir / "metrics.json", common); print("FINAL_DONE", json.dumps({"seed": seed, "best_epoch": common["best_epoch"], "epochs_run": common["epochs_run"], "val_ic": val_summary.get("rank_ic_mean"), "test_ic": test_summary.get("rank_ic_mean"), "test_top20_excess": test_summary.get("top20_excess_20d_mean")}), flush=True)
if __name__ == "__main__": main()
