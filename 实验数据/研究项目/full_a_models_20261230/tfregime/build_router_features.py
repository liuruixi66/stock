"""Compute six market-regime descriptors for the newly rebuilt TFRegime router."""
from __future__ import annotations
import json, hashlib, time
from pathlib import Path
import numpy as np, pandas as pd

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / 'tfregime' / 'cache'
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'
MAT = FULL_A / 'data' / 'matrices'

def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for c in iter(lambda: f.read(16*1024*1024), b''): h.update(c)
    return h.hexdigest()

def lag(x, n):
    y = np.full_like(x, np.nan); y[n:] = x[:-n]; return y

def roll(x, w, stat):
    obj = pd.Series(np.asarray(x, dtype=np.float64)).rolling(w, min_periods=w)
    return getattr(obj, stat)().to_numpy()

def rank_rows(x, ok):
    return pd.DataFrame(np.where(ok, x, np.nan).astype(np.float32)).rank(axis=1, pct=True).to_numpy(dtype=np.float32) - np.float32(0.5)

def main():
    t0 = time.time()
    dates = [str(x) for x in json.loads((FULL_A/'data'/'dates.json').read_text(encoding='utf-8'))]
    symbols = [str(x) for x in json.loads((FULL_A/'data'/'symbols.json').read_text(encoding='utf-8'))]
    T, N = len(dates), len(symbols)
    valid = np.load(CACHE/'valid.npy')
    close = np.load(MAT/'close.npy').astype(np.float32)
    adj_close = np.load(MAT/'adj_close.npy').astype(np.float32)
    amount = np.load(MAT/'amount.npy').astype(np.float32)
    r = (adj_close / lag(adj_close, 1) - 1).astype(np.float32)
    mem = (lag(valid.astype(np.float32), 1) == 1.0) & np.isfinite(r)
    ret = np.where(mem, np.clip(r, -0.15, 0.15), 0.0).astype(np.float64)
    cnt = mem.sum(axis=1).astype(np.float64).clip(1)
    daily = ret.sum(axis=1) / cnt
    disp = np.sqrt(np.maximum(0.0, (ret * ret).sum(axis=1) / cnt - daily * daily))
    del ret
    turn = np.where(valid, amount, 0.0).sum(axis=1, dtype=np.float64) / valid.sum(axis=1).clip(1)
    pr = lag(rank_rows(close, valid), 1)
    def group(q):
        return np.where(q, ret_placeholder := np.where(mem, np.clip(r, -0.15, 0.15), 0.0).astype(np.float64), 0.0).sum(axis=1) / np.maximum((mem & q).sum(axis=1), 1).astype(np.float64)
    style = group(pr < -0.25) - group(pr > 0.25)
    x0 = 20.0 * roll(daily, 20, 'mean')
    breadth = ((adj_close > lag(adj_close, 60)) & valid).sum(axis=1) / valid.sum(axis=1).clip(1)
    x2 = roll(daily, 20, 'std')
    x3 = roll(disp, 20, 'mean')
    x4 = np.log((roll(turn, 5, 'mean') + 1.0) / (roll(turn, 60, 'mean') + 1.0))
    x5 = 20.0 * roll(style, 20, 'mean')
    X = np.stack([x0, breadth, x2, x3, x4, x5], axis=1).astype(np.float32)
    names = ['market_return20','breadth','market_vol20','dispersion20','turnover_ratio_log','style_momentum20']
    assert np.isfinite(X[60:]).all(), 'router features contain non-finite values'
    out = CACHE / 'router_features.npy'
    np.save(out, X)
    meta = {'features': names, 'shape': list(X.shape), 'file_sha256': sha256(out), 'valid_from_index': 60, 'valid_from_date': dates[60], 'build_seconds': round(time.time()-t0,2), 'definitions': {'market_return20':'20 * trailing 20-day mean of daily equal-weight clipped(-0.15,0.15) adjusted return among stocks valid on prior day','breadth':'fraction of currently valid stocks whose adjusted close exceeds its close 60 sessions earlier','market_vol20':'trailing 20-day sample std (ddof=1) of daily equal-weight return','dispersion20':'trailing 20-day mean of cross-sectional std of clipped returns among prior-valid stocks','turnover_ratio_log':'log((trailing 5-day mean amount+1)/(trailing 60-day mean amount+1)) among valid stocks, amount in yuan','style_momentum20':'20 * trailing 20-day mean of (mean return in bottom prior-close-rank quartile - mean return in top prior-close-rank quartile) among prior-valid stocks'}}
    (CACHE/'router_features.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    print('ROUTER_FEATURES_DONE', X.shape, meta['file_sha256'], meta['build_seconds'], flush=True)

if __name__ == '__main__':
    main()
