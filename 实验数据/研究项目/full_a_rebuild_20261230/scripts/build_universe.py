#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""全A资格矩阵：上市满120交易日、20日均成交额>=2000万元、反转/BP/Amihud可算、剔除5%涨跌停档代理ST；保留退市前历史。"""
from __future__ import annotations
import hashlib,json,time
from pathlib import Path
import numpy as np, pandas as pd
ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'data'; MAT=DATA/'matrices'; UNI=ROOT/'universe'
def sha256(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for b in iter(lambda:f.read(8*1024*1024),b''): h.update(b)
    return h.hexdigest()
def log(m): print(time.strftime('[%F %T]'),m,flush=True)
def main():
    UNI.mkdir(exist_ok=True)
    dates=json.loads((DATA/'dates.json').read_text(encoding='utf-8')); symbols=json.loads((DATA/'symbols.json').read_text(encoding='utf-8'))
    idx=pd.Index(dates,name='trade_date'); cols=pd.Index(symbols,name='ts_code'); shape=(len(dates),len(symbols))
    log('loading')
    def frame(name): return pd.DataFrame(np.load(MAT/(name+'.npy')),index=idx,columns=cols,copy=False).astype('float64')
    price=frame('adj_close'); amount=frame('amount'); pb=frame('pb'); pre=frame('pre_close'); up=frame('up_limit'); down=frame('down_limit')
    price=price.where(price>0); ret=price.pct_change(fill_method=None).replace([np.inf,-np.inf],np.nan)
    log('computing eligibility')
    reversal=(price.shift(20)/price-1.0).replace([np.inf,-np.inf],np.nan)
    bp=(1.0/pb).where(pb>0)
    amihud=(ret.abs()/amount.where(amount>0)).rolling(20,min_periods=20).mean()
    listing_age=price.notna().cumsum(); amount20=amount.rolling(20,min_periods=20).mean()
    base=((listing_age>=120)&(amount20>=20_000_000.0)&reversal.notna()&bp.notna()&amihud.notna())
    log('building ST proxy from 5pct limit band')
    valid=pre.notna()&(pre>0)&up.notna()&down.notna()
    u=(up/pre-1.0); d=(1.0-down/pre)
    band5=valid&((u-0.05).abs()<=0.006)&((d-0.05).abs()<=0.006)
    st_proxy=(band5&price.notna()).to_numpy(dtype=bool)
    base_np=base.to_numpy(dtype=bool)
    eligible=base_np&~st_proxy
    ind=json.loads('[]')
    # 所有5880只都有静态行业或Unknown标签，没有行业缺失被额外剔除
    inddf=pd.read_csv(DATA/'industry_full.csv',dtype=str).set_index('ts_code').reindex(symbols)
    assert inddf['industry'].notna().all()
    name_known=np.ones(shape,dtype=bool); status_known=np.ones(shape,dtype=bool); keep=np.ones(len(symbols),dtype=bool)
    outputs={}
    def save(name,arr):
        p=UNI/name; np.save(p,arr); outputs[name]={'sha256':sha256(p),'bytes':p.stat().st_size}
    save('eligible.npy',eligible); save('risk_excluded.npy',st_proxy); save('base_pool_pre_st.npy',base_np); save('name_known.npy',name_known); save('status_known.npy',status_known)
    np.save(UNI/'keep.npy',keep); outputs['keep.npy']={'sha256':sha256(UNI/'keep.npy'),'bytes':(UNI/'keep.npy').stat().st_size}
    (UNI/'dates.json').write_text(json.dumps(dates,ensure_ascii=False),encoding='utf-8'); outputs['dates.json']={'sha256':sha256(UNI/'dates.json')}
    (UNI/'symbols.json').write_text(json.dumps(symbols,ensure_ascii=False),encoding='utf-8'); outputs['symbols.json']={'sha256':sha256(UNI/'symbols.json')}
    ps=json.loads((DATA/'prepared_summary.json').read_text(encoding='utf-8')); proto=ROOT/'protocol.json'
    exec_start=next(i for i,d in enumerate(dates) if d>='20240101')
    stats={'symbols':len(symbols),'dates':len(dates),'mean_pool_before_st':float(base_np.mean()),'mean_eligible':float(eligible.mean()),'mean_st_proxy':float(st_proxy.mean()),'eligible_last_day':int(eligible[-1].sum()),'eligible_2024plus_mean':float(eligible[exec_start:].sum(axis=1).mean()),'symbols_with_any_eligible':int(eligible.any(axis=0).sum()),'symbols_with_any_st_proxy':int(st_proxy.any(axis=0).sum()),'suspended_true_days':int(np.load(MAT/'suspended.npy').sum())}
    log('stats '+json.dumps(stats))
    report={'status':'ready','status_source':'local_rebuilt_full_a_20261230','st_filter_applied':True,'st_filter_method':'每日涨跌停价相对前收同处约5%价档的多日代理；无法识别20%档科创板/创业板改革后ST与30%档北交所ST；历史namechange接口403为空','minimum_listing_sessions':120,'blocking_reasons':[],'input_files':{'prepared_data':{'path':ps['path'],'sha256':ps['sha256']},'protocol':{'path':str(proto.resolve()),'sha256':sha256(proto)}},'outputs':outputs,'stats':stats,'definitions':{'listing_age':'adj_close>0的累计交易日数>=120','amount20':'amount(元)20日均值>=20,000,000元','factors_required':['reversal20','bp','amihud20'],'st_proxy':'abs(up_limit/pre_close-1-0.05)<=0.006 且 abs(1-down_limit/pre_close-0.05)<=0.006','industry':'静态快照：cn_info.sector -> 旧industry_static.csv -> Unknown','universe':'ts_daily全部5880只（含沪深主板/创业板/科创板/北交所与已退市有行情证券）'},'limitations':['ST仅5%价档代理，20%/30%板块ST不可辨','行业非时点且北交所多为Unknown','无历史namechange；risk_excluded仅用于退避，不声称完整ST名单','未剔除退市前股票']}
    (UNI/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    log('DONE report sha '+sha256(UNI/'report.json'))
if __name__=='__main__': main()