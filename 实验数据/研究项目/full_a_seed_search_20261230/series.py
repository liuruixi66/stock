"""Shared immutable experiment inputs and chronological splits."""
from datetime import datetime
import numpy as np
from scipy.stats import rankdata
from prepare import CACHE, HERE, PANEL, TR, read, sha, verify

CFG = read(HERE / 'protocol.json')
PH = sha(HERE / 'protocol.json')
SEEDS = np.random.default_rng(2026123001).integers(1, 2**31, size=256).tolist()
if len(set(SEEDS)) != 256:
    raise ValueError('seed collision')
DATES = read(PANEL / 'data/dates.json')
SYMS = read(PANEL / 'data/symbols.json')
RUNS = HERE / 'runs'
CUTOFF = datetime.fromisoformat(CFG['cutoff_local']).timestamp()


def matrix(k):
    return np.load(PANEL / 'data/matrices' / (k+'.npy'), mmap_mode='r')


def week(split):
    start, end = CFG[split]
    return np.array([i for i in range(len(DATES)-21)
                     if DATES[i] >= start and DATES[i+21] <= end][::5], dtype=np.int32)


def signals(split):
    if split == 'history':
        first = DATES.index('20231229')
        return np.arange(first, len(DATES)-1, 5, dtype=np.int32)
    return week(split)


def row_ic(x, y):
    x, y = np.asarray(x), np.asarray(y)
    if x.ndim != 2 or y.shape != (x.shape[1],) or not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError('Invalid IC inputs')
    a, b = rankdata(x, axis=1), rankdata(y)
    a -= a.mean(axis=1, keepdims=True)
    b -= b.mean()
    denom = np.sqrt(np.sum(a*a, axis=1)*np.dot(b,b))
    if np.any(denom == 0):
        raise ValueError('Constant IC inputs')
    return np.sum(a*b, axis=1) / denom


def budget_target(price, ret, bins):
    # Price at decision time estimates room. Return labels mature at the next open + 20 sessions.
    p = np.asarray(price, np.float64)[None, :]
    room = np.asarray(bins, np.float64)[:, None]
    lot = 100 * p * 1.001
    qty = np.floor(np.minimum(room-5, room/1.00015)/lot) * 100
    paid = qty*p*1.001
    proceeds = qty*p*(1+np.asarray(ret, np.float64)[None, :])*.999
    profit = np.where(qty > 0, proceeds*.999 - np.maximum(5, proceeds*.00015)
                      - paid - np.maximum(5, paid*.00015), 0.)
    conventional = rankdata(ret) / p.shape[1] - .5
    utility = rankdata(profit/room, axis=1) / p.shape[1] - .5
    return (.8*conventional[None, :] + .2*utility).astype(np.float32)


def check_inputs():
    verify(TR / 'protocol.json', CFG['baseline_protocol'])
    verify(TR / 'train_tfregime_full_a.py', CFG['trainer_source'])
    ready = read(CACHE/'ready.json')
    verify(CACHE/'meta.json', ready['meta'])
    meta = read(CACHE/'meta.json')
    source = read(TR/'protocol.json')['source']
    if meta['source_dates'] != DATES or meta['symbols'] != SYMS:
        raise ValueError('different stock or time axis')
    for name, value in meta['file_sha256'].items():
        verify(CACHE/name, value)
    verify(CACHE/'features_featuremajor_float16.npy', source['features_sha256'])
    verify(CACHE/'router_features.npy', source['router_features_sha256'])
    verify(PANEL/'r3/forward20_selected_full_a.npy', source['forward_sha256'])
    for left, right in zip(('train','stop','select','confirm'), ('stop','select','confirm','history')):
        if signals(left)[-1]+21 >= signals(right)[0]:
            raise ValueError('Label overlap across '+left+' and '+right)
