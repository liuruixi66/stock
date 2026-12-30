"""Build full-A TFRegime-style 14-channel daily feature panel from frozen adjusted matrices."""
from __future__ import annotations
import json, os, time, hashlib, gc
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
TR = ROOT / 'tfregime'
CACHE = TR / 'cache'
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'
MAT = FULL_A / 'data' / 'matrices'

def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for c in iter(lambda: f.read(16*1024*1024), b''): h.update(c)
    return h.hexdigest()

def lag(x, n):
    y = np.full_like(x, np.nan)
    y[n:] = x[:-n]
    return y

def roll(x, w, stat):
    return getattr(pd.DataFrame(x).rolling(w, min_periods=w), stat)().to_numpy(dtype=np.float32)

def rank_rows(x, ok):
    masked = np.where(ok, x, np.nan).astype(np.float32)
    out = pd.DataFrame(masked).rank(axis=1, pct=True).to_numpy(dtype=np.float32) - np.float32(0.5)
    del masked
    return out

def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    dates = [str(x) for x in json.loads((FULL_A / 'data' / 'dates.json').read_text(encoding='utf-8'))]
    symbols = [str(x) for x in json.loads((FULL_A / 'data' / 'symbols.json').read_text(encoding='utf-8'))]
    T, N = len(dates), len(symbols)
    assert (T, N) == (5060, 5880)
    print('loading matrices', T, N, flush=True)
    price = np.load(MAT / 'close.npy').astype(np.float32)
    amount = np.load(MAT / 'amount.npy').astype(np.float32)
    adj_close = np.load(MAT / 'adj_close.npy').astype(np.float32)
    opn = np.load(MAT / 'open.npy').astype(np.float32)
    adj_factor = np.load(MAT / 'adj_factor.npy').astype(np.float32)
    adj_open = (opn * adj_factor).astype(np.float32)
    del opn, adj_factor
    pb = np.load(MAT / 'pb.npy').astype(np.float32)
    good = (np.isfinite(price) & (price > 0) & np.isfinite(amount) & (amount > 0) &
            np.isfinite(adj_close) & (adj_close > 0) & np.isfinite(adj_open) & (adj_open > 0))
    print('good rows mean', float(good.mean()), 'first_good_date', dates[np.argmax(good.any(axis=1))], flush=True)
    a = np.where(good, adj_close, np.nan).astype(np.float32)
    o = np.where(good, adj_open, np.nan).astype(np.float32)
    amt = np.where(good, amount, np.nan).astype(np.float32)
    r = a / lag(a, 1) - 1.0
    liq20 = roll(amt, 20, 'mean')
    vol20 = roll(r, 20, 'std')
    mom20 = a / lag(a, 20) - 1.0
    amihud20 = roll(np.abs(r) / np.maximum(amt, 1.0), 20, 'mean')
    # prior=0 since the panel starts at its first available history day.
    cs_good = np.cumsum(good, axis=0, dtype=np.int32)
    cs_pad = np.zeros((T + 1, N), dtype=np.int32); np.cumsum(good, axis=0, dtype=np.int32, out=cs_pad[1:])
    all100 = np.zeros((T, N), dtype=bool)
    all100[99:] = (cs_pad[100:] - cs_pad[:T - 99]) == 100
    del cs_good, cs_pad
    floor_pb = np.where(np.isfinite(pb) & (pb > 0), pb, np.nan).astype(np.float32)
    valid = (good & (np.cumsum(good, axis=0, dtype=np.int32) >= 250) & (price >= 3.0) &
             np.isfinite(liq20) & (liq20 >= 3.0e7) & np.isfinite(vol20) & (vol20 < 0.055) &
             np.isfinite(floor_pb) & all100)
    del all100
    print('valid mean', float(valid.mean()), 'first_valid_date', dates[np.argmax(valid.any(axis=1))], 'last_valid', int(valid[-1].sum()), flush=True)
    # Original base = average of cross-sectional ranks of -momentum, -pb, amihud20.
    r_mom = rank_rows(-mom20, valid)
    r_pb = rank_rows(-floor_pb, valid)
    r_amih = rank_rows(amihud20, valid)
    base_raw = (r_mom + r_pb + r_amih) / np.float32(3.0)
    del r_mom, r_pb, r_amih
    base_rank = rank_rows(base_raw, valid)
    np.save(CACHE / 'base_rank.npy', base_rank)
    print('base rank built', time.time() - t0, flush=True)
    # Daily market context variables used by the ticket-conditioned head.
    vc = valid.sum(axis=1).clip(1)
    br = 2.0 * (((valid & (mom20 > 0)).sum(axis=1) / vc) - 0.5)
    trend = np.where(valid, np.clip(mom20, -0.3, 0.3), 0.0).sum(axis=1, dtype=np.float64) / vc * 5.0
    market = np.stack([br, trend], axis=1).astype(np.float32)
    np.save(CACHE / 'market_features.npy', market)
    valid_t = np.load(MAT / 'up_limit.npy', mmap_mode='r') if False else None
    np.save(CACHE / 'valid.npy', valid)
    # Compute ranked features one at a time; feature-major float16 layout (14, N, T).
    feat_file = CACHE / 'features_featuremajor_float16.npy'
    out = np.lib.format.open_memmap(feat_file, mode='w+', dtype=np.float16, shape=(14, N, T))
    feature_names = ['ret1','ret5','mom20','ret60','vol20','overnight1','intraday1','amount_to_liq20','liq20','pb','close','base_raw','amihud1_thousands_equiv','valid_flag']
    def put(k, vals):
        ok = valid & np.isfinite(vals)
        rr = rank_rows(vals, ok)
        np.nan_to_num(rr, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        assert np.max(np.abs(rr)) <= 0.5001
        out[k] = rr.T.astype(np.float16)
        print('feature', k, feature_names[k], 'ranked_ok_mean', float(ok.mean()), 'elapsed', round(time.time()-t0,1), flush=True)
        del rr
    put(0, r)
    put(1, a / lag(a, 5) - 1.0)
    put(2, mom20)
    put(3, a / lag(a, 60) - 1.0)
    put(4, vol20)
    put(5, o / lag(a, 1) - 1.0)
    put(6, a / o - 1.0)
    put(7, amount / liq20)
    put(8, liq20)
    put(9, floor_pb)
    put(10, price)
    put(11, base_raw)
    put(12, np.abs(r) / np.maximum(amount, 1.0))
    out[13] = valid.T.astype(np.float16)
    out.flush(); del out; gc.collect()
    print('feature panel flushed', time.time()-t0, flush=True)
    forward = np.load(FULL_A / 'r3' / 'forward20_selected_full_a.npy')
    assert forward.shape == (T, N)
    cand = valid & np.isfinite(forward)
    fwd_rank = rank_rows(forward, cand)
    np.save(CACHE / 'candidate_mask.npy', cand)
    np.save(CACHE / 'forward_rank.npy', fwd_rank.astype(np.float32))
    years = sorted(set(d[:4] for d in dates))
    counts = {y: int(cand[[i for i,d in enumerate(dates) if d.startswith(y)], :].sum()) for y in years}
    print('candidate total', int(cand.sum()), 'by_year', counts, flush=True)
    del r, vol20, liq20, amihud20, mom20, o, a, amt, price, amount, adj_close, adj_open, pb, floor_pb, good, valid, base_raw, base_rank, fwd_rank, forward, cand
    gc.collect()
    files = {n: CACHE / n for n in ['features_featuremajor_float16.npy','valid.npy','base_rank.npy','candidate_mask.npy','forward_rank.npy','market_features.npy']}
    meta = {'build_seconds': round(time.time()-t0,2), 'source_full_a': str(FULL_A), 'source_forward_file': str(FULL_A/'r3'/'forward20_selected_full_a.npy'), 'source_forward_sha256': sha256(FULL_A/'r3'/'forward20_selected_full_a.npy'), 'source_dates': dates, 'symbols': symbols, 'axes_dates': T, 'symbols_count': N, 'feature_names': feature_names, 'features_file': str(feat_file), 'features_sha256': sha256(feat_file), 'features_layout': '[14,N,T] float16 stock-major per feature, ranked centered [-0.5,0.5], NaN->0', 'prior': 0, 'candidate_total': int(counts and sum(counts.values())), 'candidate_counts_by_year': counts, 'valid_total_days_stock': int(np.load(CACHE/'valid.npy').sum()), 'file_sha256': {n: sha256(p) for n,p in files.items()}, 'notes': ['No volume exported in FULL_A; good uses positive open/adj_open/close/adj_close/amount. This is practically equivalent for traded bars; amount>0 implies volume>0.', 'list_date/delist_date not needed because panel has no bars outside listed periods; 250 valid bars gate and 100 consecutive-good gate ensure history.', 'amount is yuan throughout; unlike legacy warm inputs, no *1000 conversion.', 'forward_rank target = cross-sectional percentile rank minus 0.5 of FULL_A forward20 among valid stocks with finite target; labels mature at t+21.', 'Features and target ranks computed per calendar signal day; no holdout fitting yet.']}
    (CACHE/'meta.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    print('TF_FEATURE_DONE', meta['candidate_total'], meta['build_seconds'], flush=True)

if __name__ == '__main__':
    main()
