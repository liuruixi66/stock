"""Train full-A QuantFactorTransformer from scratch with pre-registered split and MSE objective."""
from __future__ import annotations
import argparse, json, os, random, sys, time, hashlib, importlib.util
from pathlib import Path
import numpy as np
import torch
import torch.nn.functional as F
from scipy.stats import rankdata

ROOT = Path(__file__).resolve().parents[1]
TR = ROOT / 'transformer'
CACHE = TR / 'cache'
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'
OLD_MODEL = ROOT.parents[2] / 'backend' / 'Ashare_Transformer_Step2000' / 'model.py'
SEQ = 60
NF = 50
NH = 20

def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(16 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()

def load_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))

def save_json(path, obj):
    path = Path(path); tmp = path.with_name(path.name + '.writing')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)

def atomic_torch_save(path, obj):
    path = Path(path); tmp = path.with_name(path.name + '.writing')
    torch.save(obj, tmp); os.replace(tmp, path)

def to_cpu(obj):
    if torch.is_tensor(obj):
        return obj.detach().cpu()
    if isinstance(obj, dict):
        return {k: to_cpu(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [to_cpu(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(to_cpu(v) for v in obj)
    return obj

def load_model_class():
    spec = importlib.util.spec_from_file_location('frozen_arch_model', str(OLD_MODEL))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod.QuantFactorTransformer

def make_targets(t, s, prices):
    assert np.all(t >= 59) and np.all(t + 21 < prices.shape[0])
    den = prices[t + 1, s].astype(np.float64)
    assert np.all(np.isfinite(den)) and np.all(den > 0)
    future = t[:, None] + np.arange(2, 22, dtype=np.int32)[None, :]
    num = prices[future, s[:, None]].astype(np.float64)
    assert np.all(np.isfinite(num)) and np.all(num > 0)
    y = (num / den[:, None] - 1.0).astype(np.float32)
    assert np.all(np.isfinite(y))
    return y

def gather_windows(cache, t, s):
    b = len(t)
    out = np.empty((b, SEQ, NF), dtype=np.float32)
    for k in range(b):
        out[k] = cache[int(s[k]), int(t[k]) - SEQ + 1:int(t[k]) + 1]
    np.nan_to_num(out, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    return out

def val_blocks(val_t):
    assert np.all(np.diff(val_t) >= 0), 'validation samples must be date-sorted'
    _, starts, counts = np.unique(val_t, return_index=True, return_counts=True)
    return [(int(a), int(a + n)) for a, n in zip(starts, counts)]

def spearman_ic(pred, target):
    return float(np.corrcoef(rankdata(pred), rankdata(target))[0, 1])

def predict_last(model, cache, t, s, device, batch=256, limit_batches=None):
    model.eval(); n = len(t); out = np.empty(n, dtype=np.float32)
    starts = range(0, n, batch)
    if limit_batches is not None:
        starts = starts[:limit_batches]
    with torch.inference_mode():
        for bi, i in enumerate(starts):
            j = min(i + batch, n)
            x = torch.from_numpy(gather_windows(cache, t[i:j], s[i:j])).to(device)
            with torch.autocast(device_type='cuda', dtype=torch.bfloat16):
                p = model(x)[:, -1]
            out[i:j] = p.float().cpu().numpy()
    if limit_batches is not None and out[min(limit_batches * batch, n):].size:
        out[min(limit_batches * batch, n):] = np.nan
    return out

def predict_all(model, cache, t, s, device, batch=256):
    model.eval(); n = len(t); out = np.empty((n, NH), dtype=np.float32)
    with torch.inference_mode():
        for i in range(0, n, batch):
            j = min(i + batch, n)
            x = torch.from_numpy(gather_windows(cache, t[i:j], s[i:j])).to(device)
            with torch.autocast(device_type='cuda', dtype=torch.bfloat16):
                p = model(x)
            out[i:j] = p.float().cpu().numpy()
    return out

def validate_epoch(model, cache, val_t, val_s, y_val, blocks, device, batch=256, limit_batches=None):
    model.eval(); n = len(val_t)
    scores = np.empty(n, dtype=np.float32); total_sq = 0.0; total_n = 0
    end_limit = n
    starts = list(range(0, n, batch))
    if limit_batches is not None:
        starts = starts[:limit_batches]; end_limit = min(limit_batches * batch, n)
    with torch.inference_mode():
        for i in starts:
            j = min(i + batch, n)
            x = torch.from_numpy(gather_windows(cache, val_t[i:j], val_s[i:j])).to(device)
            y = torch.from_numpy(y_val[i:j]).to(device)
            with torch.autocast(device_type='cuda', dtype=torch.bfloat16):
                p = model(x)
            pf = p.float()
            diff = pf - y
            total_sq += float((diff * diff).sum().item()); total_n += int(diff.numel())
            scores[i:j] = pf[:, -1].cpu().numpy()
    val_loss = total_sq / total_n
    ics = []
    for lo, hi in blocks:
        if lo >= end_limit:
            break
        hi2 = min(hi, end_limit)
        if hi2 - lo >= 100:
            ics.append(spearman_ic(scores[lo:hi2], y_val[lo:hi2, -1]))
    return val_loss, float(np.mean(ics)), scores

def trading_positions(dates, start='20240101', end='20261104', cadence=5):
    dates = [str(d) for d in dates]
    first = next(i for i, d in enumerate(dates) if d >= start)
    last_idx = len(dates) - 1
    assert dates[last_idx] >= end
    out = []
    for i in range(first - 1, len(dates) - 1):
        if dates[i + 1] <= end and (i + 1 - first) % cadence == 0:
            out.append(i)
    return out

def flat_to_score_rows(t, s, pred, positions, n_stocks, n_dates):
    pos_arr = np.asarray(positions, dtype=np.int32)
    out = np.full((len(pos_arr), n_stocks), np.nan, dtype=np.float32)
    if len(pos_arr) == 0:
        return out
    idx = np.searchsorted(pos_arr, t.astype(np.int32))
    valid = idx < len(pos_arr)
    safe = np.minimum(idx, len(pos_arr) - 1)
    ok = valid & (pos_arr[safe] == t)
    out[safe[ok], s[ok]] = pred[ok].astype(np.float32)
    return out

def evaluate_rows(scores_rows, positions, dates, eligible, forward, top_n=20):
    dates = [str(d) for d in dates]
    recs = []
    for r, t in enumerate(positions):
        mask = eligible[t] & np.isfinite(scores_rows[r]) & np.isfinite(forward[t])
        n = int(mask.sum())
        if n < 100:
            continue
        sc = scores_rows[r, mask]; fw = forward[t, mask]
        top = np.argpartition(-sc, min(top_n, n) - 1)[:top_n] if n > top_n else np.arange(n)
        top_ret = float(np.mean(fw[top]))
        uni_ret = float(np.mean(fw))
        recs.append({'date': dates[t], 'n': n, 'rank_ic': spearman_ic(sc, fw),
                     'top20_mean_20d': top_ret, 'universe_mean_20d': uni_ret,
                     'top20_excess_20d': top_ret - uni_ret, 'top20_positive': float(np.mean(fw[top] > 0))})
    if not recs:
        return recs, {}
    keys = ['rank_ic', 'top20_mean_20d', 'universe_mean_20d', 'top20_excess_20d', 'top20_positive']
    summary = {'observations': len(recs), 'candidate_count_mean': float(np.mean([r['n'] for r in recs]))}
    for k in keys:
        v = np.asarray([r[k] for r in recs], dtype=float)
        summary[k + '_mean'] = float(np.mean(v))
        if k == 'rank_ic':
            summary['rank_ic_std'] = float(np.std(v, ddof=1)) if len(v) > 1 else float('nan')
            summary['icir_per_signal'] = float(summary[k + '_mean'] / summary['rank_ic_std']) if summary['rank_ic_std'] else float('nan')
            summary['positive_ic_rate'] = float(np.mean(v > 0))
    return recs, summary

def write_csv(path, recs):
    if not recs:
        Path(path).write_text('', encoding='utf-8'); return
    cols = list(recs[0].keys())
    lines = [','.join(cols)]
    for r in recs:
        lines.append(','.join(str(r[c]) for c in cols))
    Path(path).write_text('\n'.join(lines) + '\n', encoding='utf-8')

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--device', default='cuda:0')
    ap.add_argument('--output-dir', default='')
    ap.add_argument('--resume', action='store_true')
    ap.add_argument('--smoke', action='store_true')
    ap.add_argument('--limit-train-batches', type=int, default=30)
    ap.add_argument('--limit-val-batches', type=int, default=30)
    args = ap.parse_args()
    protocol = load_json(TR / 'protocol.json')
    protocol_sha = sha256(TR / 'protocol.json')
    meta = load_json(CACHE / 'cache_meta.json')
    assert sha256(CACHE / 'cache_meta.json') == protocol['data']['cache_meta_sha256'], 'cache metadata hash mismatch'
    seed = int(protocol['seed'])
    train_cfg = protocol['training']; eval_cfg = protocol['evaluation']
    outdir = Path(args.output_dir) if args.output_dir else (TR / 'runs' / ('_smoke' if args.smoke else f'seed_{seed}'))
    outdir = outdir.resolve(); outdir.mkdir(parents=True, exist_ok=True)
    assert (args.smoke and outdir.name == '_smoke') or ((not args.smoke) and outdir.name == f'seed_{seed}'), 'smoke/final output directory separation required'
    print('protocol_sha', protocol_sha, 'seed', seed, 'smoke', args.smoke, 'outdir', outdir, flush=True)
    for key, fn in [('cache_sha256', meta['cache_file']), ('adj_open_sha256', meta['adj_open_file']), ('history_ok_sha256', meta['history_ok_file']), ('sample_index_sha256', meta['sample_index_file'])]:
        got = sha256(fn)
        assert got == meta[key], (key, got, meta[key])
    print('cache hashes verified', flush=True)
    npz = np.load(CACHE / 'sample_index_weekly.npz', allow_pickle=False)
    train_t = npz['train_t'].astype(np.int32); train_s = npz['train_s'].astype(np.int32)
    val_t = npz['val_t'].astype(np.int32); val_s = npz['val_s'].astype(np.int32)
    hold_t = npz['holdout_t'].astype(np.int32); hold_s = npz['holdout_s'].astype(np.int32)
    assert len(train_t) == protocol['split']['train']['samples']
    assert len(val_t) == protocol['split']['validation']['samples']
    assert len(hold_t) == protocol['split']['holdout']['samples']
    cache = np.load(meta['cache_file'], mmap_mode='r')
    assert cache.shape == (5880, 5060, 50) and cache.dtype == np.float16
    dates = [str(d) for d in meta['dates']]; symbols = [str(s) for s in meta['symbols']]
    assert len(dates) == 5060 and len(symbols) == 5880
    adj_open = np.load(meta['adj_open_file'])
    y_train = make_targets(train_t, train_s, adj_open)
    y_val = make_targets(val_t, val_s, adj_open)
    y_hold = make_targets(hold_t, hold_s, adj_open)
    print('targets ready', y_train.shape, y_val.shape, y_hold.shape, 'train_std_last', float(np.std(y_train[:, -1])), 'val_std_last', float(np.std(y_val[:, -1])), flush=True)
    blocks = val_blocks(val_t)
    assert len(blocks) == protocol['split']['validation']['signal_dates']
    torch.manual_seed(seed); np.random.seed(seed); random.seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.benchmark = True
    device = torch.device(args.device)
    Model = load_model_class()
    ma = protocol['model']
    model = Model(n_factors=ma['n_factors'], d_model=ma['d_model'], nhead=ma['nhead'], num_encoder_layers=ma['num_encoder_layers'], dim_feedforward=ma['dim_feedforward'], dropout=ma['dropout'], seq_len=ma['seq_len'], pred_horizon=ma['pred_horizon'], n_stocks=ma['n_stocks'])
    total_params = sum(p.numel() for p in model.parameters()); trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
    assert total_params == protocol['model']['total_parameters'] and trainable == protocol['model']['trainable_parameters'], (total_params, trainable)
    model = model.to(device)
    print('model params', total_params, trainable, flush=True)
    opt = torch.optim.AdamW(model.parameters(), lr=train_cfg['lr'], weight_decay=train_cfg['weight_decay'])
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, mode='max', factor=0.5, patience=2, min_lr=1e-5)
    start_epoch = 0; history = []; best_ic = -float('inf'); best_epoch = -1; bad_epochs = 0; stop_best = -float('inf'); stop_epoch = -1
    if args.resume and (outdir / 'last.pt').exists():
        ck = torch.load(outdir / 'last.pt', map_location='cpu', weights_only=False)
        model.load_state_dict(ck['model_state_dict']); opt.load_state_dict(ck['optimizer_state_dict']); scheduler.load_state_dict(ck['scheduler_state_dict'])
        start_epoch = int(ck['epoch_completed']) + 1; history = ck['history']; best_ic = float(ck['best_ic']); best_epoch = int(ck['best_epoch']); bad_epochs = int(ck['bad_epochs'])
        stop_best = float(ck.get('stop_best', best_ic)); stop_epoch = int(ck.get('stop_epoch', best_epoch))
        torch.set_rng_state(ck['torch_rng_state']); torch.cuda.set_rng_state_all(ck['cuda_rng_state'])
        print('resumed from epoch', start_epoch, 'best_ic', best_ic, flush=True)
    batch = int(train_cfg['batch_size']); max_epochs = 1 if args.smoke else int(train_cfg['max_epochs'])
    patience = int(train_cfg['early_stopping']['patience']); min_delta = float(train_cfg['early_stopping']['min_delta'])
    for epoch in range(start_epoch, max_epochs):
        t0 = time.time(); model.train(); rng = np.random.default_rng(seed * 1000003 + epoch)
        perm = rng.permutation(len(train_t))
        n_batches = (len(perm) + batch - 1) // batch
        if args.smoke:
            n_batches = min(n_batches, args.limit_train_batches)
        run_loss = 0.0; run_n = 0
        print(f'EPOCH_START {epoch+1}/{max_epochs} train_samples={len(train_t)} batches={n_batches}', flush=True)
        for bi in range(n_batches):
            idx = perm[bi * batch:(bi + 1) * batch]
            x = torch.from_numpy(gather_windows(cache, train_t[idx], train_s[idx])).to(device)
            y = torch.from_numpy(y_train[idx]).to(device)
            opt.zero_grad(set_to_none=True)
            with torch.autocast(device_type='cuda', dtype=torch.bfloat16):
                pred = model(x)
                loss = F.mse_loss(pred.float(), y)
            assert torch.isfinite(loss), f'nonfinite loss at epoch {epoch+1} batch {bi}'
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), float(train_cfg['grad_clip']))
            opt.step()
            run_loss += float(loss.detach().item()) * len(idx); run_n += len(idx)
            if (bi + 1) % 200 == 0 or bi + 1 == n_batches:
                print(f'  batch {bi+1}/{n_batches} train_loss_running={run_loss/max(run_n,1):.6f} elapsed={time.time()-t0:.1f}s', flush=True)
        train_loss = run_loss / max(run_n, 1)
        tv = time.time()
        val_loss, val_ic, _ = validate_epoch(model, cache, val_t, val_s, y_val, blocks, device, batch=256, limit_batches=(args.limit_val_batches if args.smoke else None))
        lr_now = float(opt.param_groups[0]['lr'])
        print(f'EPOCH_END {epoch+1} train_loss={train_loss:.6f} val_mse_all20={val_loss:.6f} val_rank_ic={val_ic:.6f} lr={lr_now:.8g} train_sec={tv-t0:.1f} val_sec={time.time()-tv:.1f}', flush=True)
        history.append({'epoch': epoch + 1, 'train_loss': train_loss, 'val_mse_all20': val_loss, 'val_rank_ic': val_ic, 'lr': lr_now, 'train_seconds': tv - t0, 'val_seconds': time.time() - tv})
        save_json(outdir / 'training_history.json', {'history': history, 'protocol_sha256': protocol_sha, 'seed': seed, 'smoke': bool(args.smoke)})
        if val_ic > best_ic:
            best_ic = val_ic; best_epoch = epoch + 1
            checkpoint = {'model_state_dict': to_cpu(model.state_dict()), 'model_args': {k: ma[k] for k in ['n_factors','d_model','nhead','num_encoder_layers','dim_feedforward','dropout','seq_len','pred_horizon','n_stocks']}, 'epoch': best_epoch, 'val_rank_ic': best_ic, 'protocol_sha256': protocol_sha, 'seed': seed, 'smoke': bool(args.smoke)}
            atomic_torch_save(outdir / 'best.pt', checkpoint)
            print('  saved best.pt epoch', best_epoch, 'val_ic', best_ic, flush=True)
        scheduler.step(val_ic)
        # Separate stop-best: only a gain above min_delta resets the patience counter.
        if val_ic > stop_best + min_delta:
            stop_best = val_ic; stop_epoch = best_epoch; bad_epochs = 0
        else:
            bad_epochs += 1
        last_ck = {'model_state_dict': to_cpu(model.state_dict()), 'optimizer_state_dict': to_cpu(opt.state_dict()), 'scheduler_state_dict': scheduler.state_dict(), 'epoch_completed': epoch, 'history': history, 'best_ic': best_ic, 'best_epoch': best_epoch, 'bad_epochs': bad_epochs, 'stop_best': stop_best, 'stop_epoch': stop_epoch, 'torch_rng_state': torch.get_rng_state(), 'cuda_rng_state': torch.cuda.get_rng_state_all()}
        atomic_torch_save(outdir / 'last.pt', last_ck)
        if args.smoke:
            if epoch + 1 >= 1:
                break
        if bad_epochs >= patience:
            print('EARLY_STOP at epoch', epoch + 1, 'best_epoch', best_epoch, 'best_ic', best_ic, flush=True)
            break
    assert (outdir / 'best.pt').exists(), 'no checkpoint saved'
    ck = torch.load(outdir / 'best.pt', map_location='cpu', weights_only=False)
    model.load_state_dict(ck['model_state_dict']); model = model.to(device); model.eval()
    print('loaded best epoch', ck['epoch'], 'val_rank_ic', ck['val_rank_ic'], flush=True)
    save_json(outdir / 'training_history.json', {'history': history, 'protocol_sha256': protocol_sha, 'seed': seed, 'smoke': bool(args.smoke)})
    # Final predictions and metrics. In smoke mode only small slices are exported to verify the full code path.
    n_hold = min(20000, len(hold_t)) if args.smoke else len(hold_t)
    n_valout = min(20000, len(val_t)) if args.smoke else len(val_t)
    hold_p = predict_all(model, cache, hold_t[:n_hold], hold_s[:n_hold], device)
    val_p = predict_all(model, cache, val_t[:n_valout], val_s[:n_valout], device)
    eligible = np.load(FULL_A / 'universe' / 'eligible.npy', mmap_mode='r')
    forward = np.load(FULL_A / 'r3' / 'forward20_selected_full_a.npy', mmap_mode='r')
    hold_positions = np.unique(hold_t[:n_hold]).astype(np.int32)
    val_positions = np.unique(val_t[:n_valout]).astype(np.int32)
    hold_rows = flat_to_score_rows(hold_t[:n_hold], hold_s[:n_hold], hold_p[:, -1], hold_positions, len(symbols), len(dates))
    val_rows = flat_to_score_rows(val_t[:n_valout], val_s[:n_valout], val_p[:, -1], val_positions, len(symbols), len(dates))
    test_recs, test_summary = evaluate_rows(hold_rows, hold_positions, dates, eligible, forward, top_n=20)
    val_recs, val_summary = evaluate_rows(val_rows, val_positions, dates, eligible, forward, top_n=20)
    write_csv(outdir / 'test_metrics.csv', test_recs); write_csv(outdir / 'validation_metrics.csv', val_recs)
    np.savez_compressed(outdir / 'predictions_test_weekly.npz', positions=hold_positions, scores=hold_rows, dates=np.array([dates[i] for i in hold_positions]))
    np.savez_compressed(outdir / 'predictions_validation_weekly.npz', positions=val_positions, scores=val_rows, dates=np.array([dates[i] for i in val_positions]))
    trade_pos = trading_positions(dates, start='20240101', end='20261104', cadence=5)
    assert len(trade_pos) == 138
    if args.smoke:
        trade_pos = trade_pos[:2]
    hist = np.load(meta['history_ok_file'])
    pref = np.zeros((hist.shape[0] + 1, hist.shape[1]), dtype=np.int32)
    np.cumsum(hist, axis=0, dtype=np.int32, out=pref[1:])
    trade_rows = np.full((len(trade_pos), len(symbols)), np.nan, dtype=np.float32)
    for r, t in enumerate(trade_pos):
        valid = (pref[t + 1] - pref[t - 59]) == SEQ
        idx = np.flatnonzero(valid).astype(np.int32)
        tt = np.full(len(idx), t, dtype=np.int32)
        p = predict_last(model, cache, tt, idx, device, batch=256)
        trade_rows[r, idx] = p
        print('trade_pred', r + 1, len(trade_pos), dates[t], 'candidates', len(idx), flush=True)
    np.savez_compressed(outdir / 'predictions_weekly_trade.npz', positions=np.asarray(trade_pos, dtype=np.int32), scores=trade_rows, dates=np.array([dates[i] for i in trade_pos]))
    if args.smoke:
        metrics = {'smoke': True, 'protocol_sha256': protocol_sha, 'best_epoch': int(ck['epoch']), 'val_rank_ic_best_during_training': float(ck['val_rank_ic']), 'note': 'limited batches/slices; NOT a research result'}
        save_json(outdir / 'smoke.json', metrics)
        print('SMOKE_DONE', json.dumps(metrics), flush=True)
        return
    metrics = {'status': 'completed', 'smoke': False, 'experiment_id': protocol['experiment_id'], 'protocol_sha256': protocol_sha, 'cache_meta_sha256': protocol['data']['cache_meta_sha256'], 'code_file': str(Path(__file__).resolve()), 'code_sha256': sha256(Path(__file__)), 'seed': seed, 'best_epoch': int(ck['epoch']), 'epochs_run': len(history), 'best_val_rank_ic': float(ck['val_rank_ic']), 'best_checkpoint_file': str((outdir / 'best.pt').resolve()), 'best_checkpoint_sha256': sha256(outdir / 'best.pt'), 'model_args': ck['model_args'], 'total_parameters': total_params, 'trainable_parameters': trainable, 'train_samples': int(len(train_t)), 'validation_samples': int(len(val_t)), 'holdout_samples': int(len(hold_t)), 'validation_summary': val_summary, 'test_summary': test_summary, 'predictions_test_sha256': sha256(outdir / 'predictions_test_weekly.npz'), 'predictions_validation_sha256': sha256(outdir / 'predictions_validation_weekly.npz'), 'predictions_trade_sha256': sha256(outdir / 'predictions_weekly_trade.npz'), 'test_first_signal': dates[int(hold_positions.min())], 'test_last_signal': dates[int(hold_positions.max())], 'trade_first_signal': dates[trade_pos[0]], 'trade_last_signal': dates[trade_pos[-1]], 'training_history_file': str((outdir / 'training_history.json').resolve()), 'target_std_by_horizon_train': [float(x) for x in np.std(y_train, axis=0)], 'target_mean_by_horizon_train': [float(x) for x in np.mean(y_train, axis=0)]}
    save_json(outdir / 'metrics.json', metrics)
    print('FINAL_DONE', json.dumps({'best_epoch': metrics['best_epoch'], 'val_ic_train_eval': metrics['best_val_rank_ic'], 'test_ic': test_summary.get('rank_ic_mean'), 'test_top20_excess': test_summary.get('top20_excess_20d_mean')}), flush=True)

if __name__ == '__main__':
    main()
