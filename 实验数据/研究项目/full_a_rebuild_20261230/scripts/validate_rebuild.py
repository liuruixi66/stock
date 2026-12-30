import json
from pathlib import Path
import numpy as np
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
OLD = Path(r'E:\量化\stock\backend\K9_RealData_Package_20261204\K9_RealData_Package_20261204\panel\market_panel.parquet')
dates = json.loads((ROOT/'data'/'dates.json').read_text(encoding='utf-8'))
symbols = json.loads((ROOT/'data'/'symbols.json').read_text(encoding='utf-8'))
di = {d:i for i,d in enumerate(dates)}
si = {s:i for i,s in enumerate(symbols)}
mat = {}
for col in ['close','adj_factor','adj_close','amount','pb','up_limit','down_limit']:
    mat[col] = np.load(ROOT/'data'/'matrices'/f'{col}.npy', mmap_mode='r')
susp = np.load(ROOT/'data'/'matrices'/'suspended.npy', mmap_mode='r')
columns = ['trade_date','ts_code','close','adj_factor','adj_close','amount','pb','up_limit','down_limit','suspended']
f = pq.ParquetFile(OLD)
stats = {c: {'old_finite':0,'both_finite':0,'match':0,'mismatch':0,'old_finite_new_nan':0,'both_nan':0,'max_abs_diff':0.0,'old_nan_new_finite':0} for c in columns[2:]}
rng = np.random.default_rng(20261230)
samples = []
rows_total = 0
for batch in f.iter_batches(batch_size=1000000, columns=columns):
    d = batch.to_pydict()
    d_idx = np.fromiter((di[x] for x in d['trade_date']), dtype=np.int64, count=len(d['trade_date']))
    s_idx = np.fromiter((si[x] for x in d['ts_code']), dtype=np.int64, count=len(d['ts_code']))
    rows_total += len(d_idx)
    for c in columns[2:]:
        a = np.asarray(d[c], dtype=object)
        if c == 'suspended':
            newvals = np.asarray(susp[d_idx, s_idx], dtype=bool)
            oldvals = a.astype(bool)
            st = stats[c]
            st['old_finite'] += int(len(oldvals)); st['match'] += int((oldvals == newvals).sum()); st['mismatch'] += int((oldvals != newvals).sum())
            continue
        oldvals = np.asarray(a, dtype=np.float64)
        newvals = np.asarray(mat[c][d_idx, s_idx], dtype=np.float64)
        of = np.isfinite(oldvals); nf = np.isfinite(newvals)
        st = stats[c]
        st['old_finite'] += int(of.sum()); st['both_finite'] += int((of & nf).sum()); st['old_finite_new_nan'] += int((of & ~nf).sum()); st['old_nan_new_finite'] += int((~of & nf).sum()); st['both_nan'] += int((~of & ~nf).sum())
        both = of & nf
        if both.any():
            diff = np.abs(oldvals[both] - newvals[both])
            tol = 1e-6 * np.maximum(1.0, np.abs(oldvals[both]))
            ok = diff <= tol
            st['match'] += int(ok.sum()); st['mismatch'] += int((~ok).sum()); st['max_abs_diff'] = max(st['max_abs_diff'], float(diff.max()))
    for name, cols in [('amount', ['amount'])]:
        pass
    # collect a deterministic handful of per-column sample rows around a 2024 date for the report
    want = np.where(np.asarray(d['trade_date'], dtype=object) == '20240102')[0]
    if len(want):
        for j in want[:3]:
            samples.append({c: (None if d[c][j] is None else float(d[c][j])) if c not in ('trade_date','ts_code') else d[c][j] for c in columns})
    # reset pb stats for extra info below
out = {'old_panel': str(OLD), 'old_panel_rows_scanned': rows_total, 'new_shape': [len(dates), len(symbols)], 'stats': stats, 'sample_20240102_old_rows': samples}
# New-side summary for the same common 4900 symbols from parquet distinct codes
old_codes = set()
for batch in f.iter_batches(batch_size=500000, columns=['ts_code']):
    old_codes.update(batch.column(0).to_pylist())
out['old_symbols'] = len(old_codes); out['old_symbols_found_in_new'] = sum(c in si for c in old_codes); out['common_symbols'] = sorted(old_codes & set(symbols))[:5]
dest = ROOT/'validation'; dest.mkdir(exist_ok=True)
(dest/'old_panel_overlap_check.json').write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(out, ensure_ascii=False, indent=2))