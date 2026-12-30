#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把导出宽矩阵组装为 prepare_combo_scores 所需的 prepared.pkl；仅静态行业映射，非时点。"""
from __future__ import annotations
import hashlib, json, pickle, sqlite3, sys, time
from pathlib import Path
import numpy as np, pandas as pd
ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'data'; MAT=DATA/'matrices'
DB=r'E:\股票数据集\data\stocks.db'
def sha256(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for b in iter(lambda:f.read(8*1024*1024), b''): h.update(b)
    return h.hexdigest()
def log(m): print(time.strftime('[%F %T]'),m,flush=True)
def build_industry(symbols):
    conn=sqlite3.connect(f'file:{Path(DB).as_posix()}?mode=ro',uri=True)
    rows=conn.execute('SELECT symbol,sector FROM cn_info').fetchall(); conn.close()
    sector={}
    for sym,sec in rows:
        if not sym or not sec: continue
        code=str(sym).strip()
        if code.endswith('.SS'): code=code[:-3]+'.SH'
        sector[code]=str(sec).strip()
    old_path=r'E:\量化\stock\backend\K9_RealData_Package_20261204\K9_RealData_Package_20261204\panel\industry_static.csv'
    old=pd.read_csv(old_path,dtype=str)
    oldmap={}
    for r in old.itertuples(index=False):
        code=str(r.ts_code).strip(); code=code[:-3]+'.SH' if code.endswith('.SS') else code
        if isinstance(r.industry,str) and r.industry and r.industry!='nan': oldmap[code]=r.industry.strip()
    final=[]; src_counts={}
    for s in symbols:
        if s in sector: val,src=sector[s],'cn_info_sector_static'
        elif s in oldmap: val,src=oldmap[s],'legacy_industry_static'
        else: val,src='Unknown','missing_unknown'
        final.append((s,val,src)); src_counts[src]=src_counts.get(src,0)+1
    out=pd.DataFrame(final,columns=['ts_code','industry','source'])
    out.to_csv(DATA/'industry_full.csv',index=False,encoding='utf-8-sig')
    log(f'industry rows={len(out)} sources={src_counts} sectors={out.industry.value_counts().to_dict()}')
    return out.set_index('ts_code')['industry'].reindex(symbols)
def main():
    dates=json.loads((DATA/'dates.json').read_text(encoding='utf-8')); symbols=json.loads((DATA/'symbols.json').read_text(encoding='utf-8'))
    idx=pd.Index(dates,name='trade_date'); cols=pd.Index(symbols,name='ts_code')
    log('loading matrices')
    fields=['adj_close','close','high','low','open','pre_close','adj_factor','pb']
    data={'dates':idx,'symbols':cols}
    adj=None
    for f in fields:
        arr=np.load(MAT/(f+'.npy')); data[f]=pd.DataFrame(arr,index=idx,columns=cols,copy=False)
        if f=='adj_close': adj=data[f]
        log('field '+f+' '+str(arr.shape))
    amount=np.load(MAT/'amount.npy'); data['amount']=pd.DataFrame(amount,index=idx,columns=cols,copy=False)
    log('computing ret')
    ret=adj.pct_change(fill_method=None).replace([np.inf,-np.inf],np.nan).astype('float64')
    data['ret']=ret
    log('building static industry matrix')
    ind=build_industry(symbols)
    obj=np.empty(len(symbols),dtype=object); obj[:]=ind.to_numpy()
    mat=np.tile(obj,(len(dates),1))
    data['industry']=pd.DataFrame(mat,index=idx,columns=cols,copy=False)
    pool=np.load(ROOT/'universe'/'eligible.npy',allow_pickle=False)
    assert pool.dtype==np.bool_ and pool.shape==(len(dates),len(symbols))
    data['pool']=pd.DataFrame(pool,index=idx,columns=cols,copy=False)
    log('attached universe eligible pool field')
    out=DATA/'full_a_prepared_20261230.pkl'
    log('pickling '+str(out))
    with open(out,'wb') as f: pickle.dump(data,f,protocol=pickle.HIGHEST_PROTOCOL)
    digest=sha256(out)
    summary={'path':str(out.resolve()),'sha256':digest,'shape':[len(dates),len(symbols)],'bytes':out.stat().st_size,'fields':sorted(k for k,v in data.items() if isinstance(v,pd.DataFrame)),'industry_is_pit':False,'industry_source':'cn_info.sector static fallback legacy industry_static.csv Unknown','created_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}
    (DATA/'prepared_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    log('DONE '+json.dumps(summary))
if __name__=='__main__': main()