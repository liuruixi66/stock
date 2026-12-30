#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Evaluate multi-seed v3 Transformer predictions with the independent full-A ledger engine."""
from __future__ import annotations
import argparse,json,os,sys,time
from pathlib import Path
import numpy as np, pandas as pd
PROJECT=Path(__file__).resolve().parent; ROOT=PROJECT.parent; FULL_A=ROOT.parent/'full_a_rebuild_20261230'
sys.path.insert(0,str(FULL_A/'scripts'))
import full_a_account_20261230 as fa
import combo_execution_20261125 as engine
from backtest_combo_20261125 import validate_ledger
from full_a_panel import prepare_full_a_panel
def require(c,m):
    if not c: raise RuntimeError(m)
def atomic_json(path,val):
    path=Path(path); tmp=path.with_suffix(path.suffix+'.tmp'); tmp.write_text(json.dumps(val,ensure_ascii=False,indent=2),encoding='utf-8'); os.replace(tmp,path)
def row_z(row):
    out=np.full(row.shape,np.nan,dtype=np.float32); finite=np.isfinite(row)
    if finite.any():
        v=row[finite].astype(np.float64); sd=float(np.std(v,ddof=0)); out[finite]=((v-float(np.mean(v)))/sd if sd>1e-15 else 0.0).astype(np.float32)
    return out
def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--output-dir',type=str,default=str(PROJECT/'backtest')); args=ap.parse_args(); out=Path(args.output_dir); (out/'nav').mkdir(parents=True,exist_ok=True); (out/'orders').mkdir(parents=True,exist_ok=True)
    protocol=json.loads((PROJECT/'protocol_final.json').read_text(encoding='utf-8')); p_sha=fa.sha256(PROJECT/'protocol_final.json'); seeds=[int(s) for s in protocol['seeds']]; require(len(seeds)==3,'expected three pre-registered final seeds')
    dates=[str(x) for x in json.loads((FULL_A/'scores'/'dates.json').read_text(encoding='utf-8'))]; symbols=[str(x) for x in json.loads((FULL_A/'scores'/'symbols.json').read_text(encoding='utf-8'))]; T,N=len(dates),len(symbols); require((T,N)==(5060,5880),'unexpected panel axes')
    preds={}; input_hashes={}
    for seed in seeds:
        d=PROJECT/'runs'/f'seed_{seed}'; mp=d/'metrics.json'; require(mp.exists(),f'missing final metrics for {seed}'); met=json.loads(mp.read_text(encoding='utf-8')); require(met.get('stage')=='final' and not met.get('smoke',False),f'seed {seed} is not a final run'); require(met.get('protocol_sha256')==p_sha,f'seed {seed} protocol hash mismatch'); require(met['config']==protocol['selected_config'],f'seed {seed} config mismatch')
        pred_file=d/'predictions_weekly_trade.npz'; require(fa.sha256(pred_file)==met['predictions_trade_sha256'],f'seed {seed} prediction hash mismatch'); require(fa.sha256(d/'best.pt')==met['best_checkpoint_sha256'],f'seed {seed} checkpoint hash mismatch'); z=np.load(pred_file,allow_pickle=False); pos=z['positions'].astype(np.int64); sc=z['scores'].astype(np.float32); require(sc.shape==(len(pos),N),'prediction shape mismatch'); require(len(pos)==138,'expected 138 weekly inference signals'); preds[seed]={'positions':pos,'dates':[str(x) for x in z['dates']],'scores':sc}; input_hashes[str(seed)]={'predictions_sha256':fa.sha256(pred_file),'predictions_test_sha256':met['predictions_test_sha256'],'predictions_validation_sha256':met['predictions_validation_sha256'],'metrics_sha256':fa.sha256(mp),'best_checkpoint_sha256':met['best_checkpoint_sha256'],'best_epoch':met['best_epoch'],'epochs_run':met['epochs_run']}
    base_pos=preds[seeds[0]]['positions']; require(base_pos[0]>=59 and base_pos[-1]+1<T,'bad signal positions')
    for seed in seeds[1:]: require(np.array_equal(preds[seed]['positions'],base_pos),'seed positions differ')
    zstack=np.stack([np.stack([row_z(preds[seed]['scores'][i]) for i in range(len(base_pos))]) for seed in seeds],axis=0); ens=np.where(np.isfinite(zstack).any(axis=0),np.nanmean(zstack,axis=0),np.nan).astype(np.float32); print('ensemble finite weekly cells',int(np.isfinite(ens).sum()),flush=True)
    print('loading full-A execution panel',flush=True); data=prepare_full_a_panel(FULL_A/'data'/'matrices',dates,symbols,FULL_A/'universe'/'eligible.npy',FULL_A/'universe'/'risk_excluded.npy',FULL_A/'universe'/'name_known.npy',start='20240101')
    bt=protocol['backtest_plan']; base_params={'commission_rate':0.00015,'minimum_commission':5.0,'slippage':0.001,'sell_tax':0.001,'participation':0.01}; primary={'name':'primary_100k_top12','capital':100000,'top_n':12,'max_weight':0.20}; tasks=[]
    for seed in seeds: tasks.append({'name':f'transformer_v3_seed_{seed}_primary_100k_top12','scores':preds[seed]['scores'],'profile':primary,'slippage':base_params['slippage']})
    tasks.append({'name':'transformer_v3_ensemble_primary_100k_top12','scores':ens,'profile':primary,'slippage':base_params['slippage']}); tasks.append({'name':'transformer_v3_ensemble_stress_3x_slippage_primary','scores':ens,'profile':primary,'slippage':base_params['slippage']*3.0}); tasks.append({'name':'transformer_v3_ensemble_sensitivity_10k_top5','scores':ens,'profile':{'name':'10k_top5','capital':10000,'top_n':5,'max_weight':0.20},'slippage':base_params['slippage']}); tasks.append({'name':'transformer_v3_ensemble_sensitivity_200k_top20','scores':ens,'profile':{'name':'200k_top20','capital':200000,'top_n':20,'max_weight':0.20},'slippage':base_params['slippage']})
    results=[]; t0=time.time()
    for task in tasks:
        name=task['name']; prof=task['profile']; capital=float(prof['capital']); top_n=int(prof['top_n']); slip=float(task['slippage']); r0=time.time(); print('running',name,'capital',capital,'top_n',top_n,'slippage',slip,flush=True); sig=np.full((T,N),np.nan,dtype=np.float32)
        for row,t in enumerate(base_pos): sig[int(t),:]=task['scores'][row]
        data['model_score']=pd.DataFrame(sig,index=data['dates'],columns=data['symbols']); engine.MAX_WEIGHT=float(prof['max_weight']); engine.COMMISSION_RATE=base_params['commission_rate']; engine.MIN_COMMISSION=base_params['minimum_commission']; engine.SLIPPAGE=slip; engine.PARTICIPATION=base_params['participation']; result,frame=engine.run_strategy(data,'composite_event',top_n=top_n,sell_tax=base_params['sell_tax'],initial_cash=capital,signal_key='model_score'); require(result.get('status')=='ok','engine failed for '+name+': '+str(result)); orders=result.pop('order_ledger'); validation=validate_ledger(result,frame,orders,capital,base_params['sell_tax']); require(isinstance(validation,dict) and validation.get('passed') is True,'independent ledger validation failed for '+name)
        nav_path=out/'nav'/(name+'.csv'); ord_path=out/'orders'/(name+'.csv'); fa.atomic_csv(nav_path,frame); cols=['date','signal_date','ts_code','side','quantity','execution_price','gross','commission','sell_tax','cash_after','shares_after','forced_eligibility_exit','execution_status_known','execution_risk_excluded']; fa.atomic_csv(ord_path,pd.DataFrame(orders,columns=cols)); metrics=engine.metric_summary(frame.nav,capital); annual,periods=engine.period_diagnostics(frame,capital); costs={c:float(frame[c].sum()) for c in ['commission','sell_tax','slippage_cost','buy_notional','sell_notional','orders','turnover'] if c in frame.columns}; holdings={'holdings_mean':float(frame['holdings'].mean()) if 'holdings' in frame.columns else None,'exposure_mean':float(frame['exposure'].mean()) if 'exposure' in frame.columns else None}
        rec={'name':name,'profile':prof,'initial_cash':capital,'top_n':top_n,'per_stock_cap':float(prof['max_weight']),'slippage':slip,'start':str(frame.date.iloc[0]),'end':str(frame.date.iloc[-1]),'metrics':metrics,'costs':costs,'holdings':holdings,'periods':periods,'annual':annual,'ledger_validation':validation,'nav_csv':str(nav_path),'nav_sha256':fa.sha256(nav_path),'orders_csv':str(ord_path),'orders_sha256':fa.sha256(ord_path),'seconds':round(time.time()-r0,1)}; results.append(rec); print(json.dumps({'name':name,'total_return':metrics['total_return'],'annual_return':metrics['annual_return'],'sharpe':metrics['sharpe_zero_rf'],'max_drawdown':metrics['max_drawdown'],'orders':costs.get('orders'),'validation_ok':bool(validation.get('passed',False))},ensure_ascii=False),flush=True); atomic_json(out/'summary_partial.json',{'strategies':results})
    bench_metrics,bench_frame=engine.benchmark(data,100000.0); bench_path=out/'nav'/'eligible_equal_weight_ideal.csv'; fa.atomic_csv(bench_path,bench_frame); summary={'experiment_id':protocol['experiment_id'],'selected_name':protocol['selected_name'],'protocol_sha256':p_sha,'precomputed_inputs':input_hashes,'ensemble_definition':'per-date cross-sectional z-score (population std, all finite model predictions) for each seed, then equal-weight mean of three z-score rows; NaN preserved only if no seed has a finite value','backtest_parameters':base_params,'strategies':results,'benchmark_ideal_equal_weight':{'description':'eligible universe equal-weight, T-1 pool, close-to-close, no transaction costs; ideal reference only','initial_cash':100000.0,'metrics':bench_metrics,'nav_csv':str(bench_path),'nav_sha256':fa.sha256(bench_path)},'runtime':{'numpy':np.__version__,'pandas':pd.__version__,'engine_file':str(FULL_A/'scripts'/'combo_execution_20261125.py'),'ledger_validator_file':str(FULL_A/'scripts'/'backtest_combo_20261125.py'),'total_seconds':round(time.time()-t0,1)},'limitations':protocol['limitations']+protocol.get('v2_disclosure',[])}; atomic_json(out/'summary.json',summary)
    try: (out/'summary_partial.json').unlink()
    except FileNotFoundError: pass
    print('DONE',json.dumps({r['name']:r['metrics']['total_return'] for r in results},ensure_ascii=False),flush=True)
if __name__=='__main__': main()