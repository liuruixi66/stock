"""Validation-only selection from completed v2 tuning runs; never reads holdout outputs."""
from __future__ import annotations
import json,hashlib,os
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]; V2=Path(__file__).resolve().parent; V1=ROOT/'transformer'
def sha256(p):
    h=hashlib.sha256()
    with open(p,'rb') as f:
        for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
    return h.hexdigest()
def load(p): return json.loads(Path(p).read_text(encoding='utf-8'))
def atomic(p,obj):
    p=Path(p); tmp=p.with_name(p.name+'.writing'); tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8'); os.replace(tmp,p)
def main():
    tp=V2/'protocol_tuning.json'; t=load(tp); tsha=sha256(tp); seed=int(t['tuning_seed']); rows=[]
    for name in t['candidate_model_training_configs']:
        d=V2/'tuning'/name/f'seed_{seed}'; mp=d/'metrics.json'
        if not mp.exists(): raise FileNotFoundError(f'missing completed tuning metrics: {mp}')
        m=load(mp)
        assert m.get('smoke') is False and m.get('status')=='completed', name
        assert m.get('protocol_sha256')==tsha, f'{name}: tuning protocol hash mismatch'
        assert m.get('validation_only') is True, f'{name}: tuning run not validation-only'
        assert sha256(d/'best.pt')==m['best_checkpoint_sha256'], f'{name}: best checkpoint hash mismatch'
        h=load(d/'training_history.json'); assert h['protocol_sha256']==tsha and len(h['history'])==m['epochs_run']
        best=[e for e in h['history'] if e['epoch']==m['best_epoch']]; assert len(best)==1
        vs=m['validation_summary']; rows.append({'candidate':name,'source':'new_v2_tuning','val_rank_ic':float(vs['rank_ic_mean']),'val_mse_all20_at_best_epoch':float(best[0]['val_mse_all20']),'val_best_epoch_training_ic':float(m['best_val_rank_ic']),'val_top20_mean_20d':float(vs['top20_mean_20d_mean']),'val_top20_excess_20d':float(vs['top20_excess_20d_mean']),'val_positive_ic_rate':float(vs['positive_ic_rate']),'best_epoch':int(m['best_epoch']),'epochs_run':int(m['epochs_run']),'total_parameters':int(m['total_parameters']),'config':t['candidate_model_training_configs'][name]})
    bp=V1/'runs'/'seed_20261230'/'metrics.json'; b=load(bp); bh=load(V1/'runs'/'seed_20261230'/'training_history.json')
    be=[e for e in bh['history'] if e['epoch']==b['best_epoch']]; assert len(be)==1
    rows.append({'candidate':'baseline_reference','source':'existing_v1_validation_only','val_rank_ic':float(b['validation_summary']['rank_ic_mean']),'val_mse_all20_at_best_epoch':float(be[0]['val_mse_all20']),'val_best_epoch_training_ic':float(b['best_val_rank_ic']),'val_top20_mean_20d':float(b['validation_summary']['top20_mean_20d_mean']),'val_top20_excess_20d':float(b['validation_summary']['top20_excess_20d_mean']),'val_positive_ic_rate':float(b['validation_summary']['positive_ic_rate']),'best_epoch':int(b['best_epoch']),'epochs_run':int(b['epochs_run']),'total_parameters':int(b['total_parameters']),'config':t['reference_baseline']['config']})
    rows.sort(key=lambda r:(-r['val_rank_ic'],r['val_mse_all20_at_best_epoch']))
    chosen=rows[0]['candidate']; assert chosen!= 'baseline_reference' or rows[0]['val_rank_ic']>=rows[1]['val_rank_ic']
    out={'selection_rule':t['selection_rule'],'selection_metric':'validation_summary.rank_ic_mean','tuning_seed':seed,'tuning_protocol_sha256':tsha,'validation_only':True,'selection_uses_holdout':False,'selected_name':chosen,'ranking':[dict(r,rank=i+1) for i,r in enumerate(rows)],'next_step':f'Run build_v2_protocols.py --final-select {chosen}, then train three fresh final seeds.'}
    ap=V2/'selection.json'; atomic(ap,out); print('SELECTED',chosen); print(json.dumps([{k:r[k] for k in ['rank','candidate','val_rank_ic','val_mse_all20_at_best_epoch','best_epoch','epochs_run','total_parameters']} for r in out['ranking']],ensure_ascii=False,indent=2)); print('SELECTION_SHA',sha256(ap))
if __name__=='__main__': main()