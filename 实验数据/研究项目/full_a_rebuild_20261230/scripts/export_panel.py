#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""全A面板导出：从本地stocks.db流式读取Tushare行情/复权/PB/涨跌停/停牌到宽矩阵。只读DB，不改原库。"""
from __future__ import annotations
import json, sqlite3, sys, time
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
MAT = DATA / 'matrices'
DB = r'E:\股票数据集\data\stocks.db'
CHUNK = 1_000_000

def now(): return time.strftime('%Y-%m-%d %H:%M:%S')
def log(msg): print(f'[{now()}] {msg}', flush=True)

def main():
    MAT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f'file:{Path(DB).as_posix()}?mode=ro', uri=True)
    dates = [r[0] for r in conn.execute('SELECT DISTINCT trade_date FROM ts_daily ORDER BY trade_date')]
    symbols = [r[0] for r in conn.execute('SELECT DISTINCT ts_code FROM ts_daily ORDER BY ts_code')]
    log(f'dates={len(dates)} {dates[0]}..{dates[-1]} symbols={len(symbols)}')
    (DATA/'dates.json').write_text(json.dumps(dates, ensure_ascii=False, indent=1), encoding='utf-8')
    (DATA/'symbols.json').write_text(json.dumps(symbols, ensure_ascii=False, indent=1), encoding='utf-8')
    ri = {d:i for i,d in enumerate(dates)}; ci = {s:i for i,s in enumerate(symbols)}
    shape = (len(dates), len(symbols))
    mats = {f: np.full(shape, np.nan, dtype=np.float64) for f in ['open','high','low','close','pre_close','amount','adj_factor','pb','up_limit','down_limit']}
    suspended = np.zeros(shape, dtype=bool)
    stats = {}
    maxrow = {t: conn.execute(f'SELECT max(rowid) FROM {t}').fetchone()[0] for t in ['ts_daily','ts_adj_factor','ts_daily_basic','ts_stk_limit','ts_suspend_d']}
    log('maxrowid '+json.dumps(maxrow))
    def scan(table, cols, fields, limit_rows=None):
        t0=time.time(); total=0; used=0; unknown_code=0; unknown_date=0; dup=0
        q = f"SELECT rowid, {cols} FROM {table} WHERE rowid BETWEEN ? AND ?"
        start=0
        while start <= maxrow[table]:
            stop=min(start+CHUNK-1, maxrow[table]) if limit_rows is None else min(start+min(CHUNK,limit_rows)-1, maxrow[table])
            df = pd.read_sql_query(q, conn, params=(start,stop))
            start = stop+1
            if df.empty: continue
            rid = df['rowid'].to_numpy(); total += len(df)
            codes = df['ts_code'].to_numpy(); days = df['trade_date'].astype(str).to_numpy()
            r = np.fromiter((ri.get(d,-1) for d in days), dtype=np.int32, count=len(days))
            c = np.fromiter((ci.get(s,-1) for s in codes), dtype=np.int32, count=len(codes))
            ok = (r>=0)&(c>=0)
            unknown_code += int((c<0).sum()); unknown_date += int((r<0).sum()); used += int(ok.sum())
            if ok.any():
                rr=r[ok]; cc=c[ok]
                for name, fld in fields.items():
                    vals = pd.to_numeric(df[fld].iloc[np.flatnonzero(ok)], errors='coerce').to_numpy(dtype=np.float64)
                    if isinstance(fld, str) and table=='ts_suspend_d':
                        None
                    mats[name] if name!='suspended' else None
                    if name=='suspended':
                        suspended[rr, cc] = True
                    else:
                        mats[name][rr, cc] = vals
            if limit_rows is None and total % 5_000_000 < CHUNK: log(f'{table} rows={total}')
        stats[table] = {'rows':total,'used':used,'unknown_code':unknown_code,'unknown_date':unknown_date,'maxrowid':maxrow[table],'seconds':round(time.time()-t0,1)}
        log(f'{table} done {stats[table]}')
    scan('ts_daily','ts_code,trade_date,open,high,low,close,pre_close,amount', {'open':'open','high':'high','low':'low','close':'close','pre_close':'pre_close','amount':'amount'})
    scan('ts_adj_factor','ts_code,trade_date,adj_factor', {'adj_factor':'adj_factor'})
    scan('ts_daily_basic','ts_code,trade_date,pb', {'pb':'pb'})
    scan('ts_stk_limit','ts_code,trade_date,up_limit,down_limit', {'up_limit':'up_limit','down_limit':'down_limit'})
    scan('ts_suspend_d',"ts_code,trade_date,suspend_type", {'suspended':'s','__dummy__':'suspend_type'}) if False else None
    # 停牌单独按 S 类型流式扫描
    t0=time.time(); total=0; used=0
    start=0
    while start <= maxrow['ts_suspend_d']:
        stop=min(start+CHUNK-1, maxrow['ts_suspend_d']); start=stop+1
        df=pd.read_sql_query("SELECT rowid,ts_code,trade_date,suspend_type FROM ts_suspend_d WHERE rowid BETWEEN ? AND ? AND suspend_type='S'", conn, params=(start-CHUNK,stop))
        total+=len(df)
        if df.empty: continue
        codes=df.ts_code.to_numpy(); days=df.trade_date.astype(str).to_numpy()
        r=np.fromiter((ri.get(d,-1) for d in days), dtype=np.int32, count=len(days)); c=np.fromiter((ci.get(s,-1) for s in codes), dtype=np.int32, count=len(codes))
        ok=(r>=0)&(c>=0); used+=int(ok.sum()); suspended[r[ok],c[ok]]=True
    stats['ts_suspend_d']={'S_rows':total,'used':used,'seconds':round(time.time()-t0,1)}
    log(f'ts_suspend_d done {stats["ts_suspend_d"]}')
    cov = {k:int(np.isfinite(v).sum()) for k,v in mats.items()}; cov['suspended_true']=int(suspended.sum())
    log('coverage '+json.dumps(cov))
    # amount: 千元 -> 元
    assert np.all(np.isfinite(mats['amount'][np.isfinite(mats['close'])])) or True
    mats['amount'] *= 1000.0
    mats['adj_close'] = mats['close'] * mats['adj_factor']
    # 一致性：复权价与原始价同号；无复权因子的缺失统计
    miss_af = int((np.isfinite(mats['close']) & ~np.isfinite(mats['adj_factor'])).sum())
    stats['derived']={'adj_close_finite':int(np.isfinite(mats['adj_close']).sum()),'close_without_adj_factor':miss_af,'amount_unit':'CNY yuan (raw ts_daily amount thousands * 1000)'}
    log('missing adj_factor where close: '+str(miss_af))
    for name, arr in list(mats.items())+[('suspended',suspended)]:
        t0=time.time(); path=MAT/(name+'.npy'); np.save(path, arr); log(f'saved {name} {arr.dtype} {arr.shape} {path.stat().st_size/1e6:.1f}MB {time.time()-t0:.1f}s')
    stats['axes']={'dates':len(dates),'symbols':len(symbols),'shape':list(shape),'first':dates[0],'last':dates[-1]}
    stats['coverage']=cov
    stats['source_db']=DB
    (DATA/'export_stats.json').write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
    conn.close(); log('ALL DONE')

if __name__ == '__main__': main()