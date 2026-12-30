"""Fit the declared full-A market-weight router and assemble 8-member ticket score ensembles."""
from __future__ import annotations
import json, hashlib, time, gc
from pathlib import Path
import numpy as np
from scipy.stats import rankdata

ROOT = Path(__file__).resolve().parents[1]
TR = ROOT/'tfregime'; CACHE = TR/'cache'; FULL_A = ROOT.parent/'full_a_rebuild_20261230'
BINS = [1500, 2000, 2500, 3500, 6000, 12000, 24000, 45000]
GRID = [0.0, 0.175, 0.35, 0.525, 0.70]

def sha256(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for c in iter(lambda:f.read(16*1024*1024),b''): h.update(c)
    return h.hexdigest()

def prank(x):
    return (rankdata(x,method='average') / len(x) - 0.5).astype(np.float32)

def load_ensemble(prefix, valid, expected_positions, expected_dates, protocol_sha, members=range(8)):
    P = len(expected_positions); N = valid.shape[1]
    summed = np.zeros((P,8,N),dtype=np.float32)
    t0 = time.time()
    for mi in members:
        md = TR/'runs'/f'member_{mi}'
        metrics = json.loads((md/'metrics.json').read_text(encoding='utf-8'))
        assert metrics.get('smoke') is False and metrics.get('protocol_sha256') == protocol_sha
        info = metrics['prediction_files'][prefix]
        pf = Path(info['file'])
        assert pf.exists() and sha256(pf) == info['sha256'], f'prediction sha mismatch {mi} {prefix}'
        z = np.load(pf)
        pos = z['positions']; dts = z['dates'].astype(str)
        assert np.array_equal(pos,np.asarray(expected_positions)) and np.array_equal(dts,np.asarray(expected_dates))
        arr = z['scores']
        assert arr.shape == (8,P,N)
        for pi,t in enumerate(expected_positions):
            idx = np.flatnonzero(valid[t])
            for b in range(8):
                vals = arr[b,pi,idx]
                assert np.isfinite(vals).all(), f'non-finite member score {mi} {prefix} p{pi} b{b}'
                summed[pi,b,idx] += prank(vals)
        del arr,z; gc.collect()
        print('ranked member',mi,prefix,'elapsed',round(time.time()-t0,1),flush=True)
    summed /= np.float32(len(list(members)))
    return summed

def evaluate_final(scores,positions,valid,cand,fwd_rank,forward,top_n=20):
    ic=np.full((8,len(positions)),np.nan,np.float64)
    top=np.full((8,len(positions)),np.nan,np.float64)
    uni=np.full(len(positions),np.nan,np.float64)
    for pi,t in enumerate(positions):
        cidx=np.flatnonzero(cand[t])
        if len(cidx)<5: continue
        y=fwd_rank[t,cidx].astype(np.float64); fwd=forward[t,cidx].astype(np.float64)
        uni[pi]=fwd.mean(); k=min(top_n,len(cidx))
        for b in range(8):
            sc=scores[b,pi,cidx].astype(np.float64)
            if not np.isfinite(sc).all():
                raise RuntimeError(f'final score invalid {t} ticket {BINS[b]}')
            rx=rankdata(sc)
            if rx.std()>0 and y.std()>0: ic[b,pi]=np.corrcoef(rx,y)[0,1]
            top[b,pi]=np.mean(fwd[np.argsort(-sc,kind='stable')[:k]])
    def mean(x): return float(np.nanmean(x)) if np.isfinite(x).any() else None
    ic_t=np.array([mean(ic[b]) if mean(ic[b]) is not None else np.nan for b in range(8)])
    top_t=np.array([mean(top[b]) if mean(top[b]) is not None else np.nan for b in range(8)])
    uni_mean=mean(uni)
    excess_t=top_t-uni_mean if uni_mean is not None else np.full(8,np.nan)
    rows=[]
    for b in range(8):
        rows.append({'ticket_index':b,'ticket_cny':BINS[b],'rank_ic':float(ic_t[b]),'top20_mean_20d':float(top_t[b]),'universe_mean_20d':float(uni_mean) if uni_mean is not None else None,'top20_excess_20d':float(excess_t[b]),'ic_positive_fraction':float(np.nanmean(ic[b]>0))})
    return {'rank_ic_mean':mean(ic_t),'rank_ic_tickets':[float(x) for x in ic_t],'top20_mean_20d':mean(top_t),'top20_tickets':[float(x) for x in top_t],'universe_mean_20d':uni_mean,'top20_excess_20d':mean(excess_t),'top20_excess_tickets':[float(x) for x in excess_t],'ic_positive_fraction_mean':mean(np.mean(ic>0,axis=1)),'n_signal_dates':len(positions),'top_n':top_n,'per_ticket':rows}

def main():
    t_all=time.time()
    protocol_path=TR/'protocol.json'
    protocol=json.loads(protocol_path.read_text(encoding='utf-8')); psha=sha256(protocol_path)
    meta=json.loads((CACHE/'meta.json').read_text(encoding='utf-8'))
    dates=[str(x) for x in meta['source_dates']]; symbols=meta['symbols']; T,N=len(dates),len(symbols)
    valid=np.load(CACHE/'valid.npy'); cand=np.load(CACHE/'candidate_mask.npy')
    base_rank=np.load(CACHE/'base_rank.npy'); fwd_rank=np.load(CACHE/'forward_rank.npy')
    market_features=np.load(CACHE/'market_features.npy'); router_features=np.load(CACHE/'router_features.npy')
    forward=np.load(meta['source_forward_file'])
    z0=np.load(TR/'runs'/'member_0'/'pred_router_train.npz')
    train_pos=z0['positions']; train_dates=z0['dates'].astype(str); z0.close()
    z0=np.load(TR/'runs'/'member_0'/'pred_val_weekly.npz'); val_pos=z0['positions']; val_dates=z0['dates'].astype(str); z0.close()
    z0=np.load(TR/'runs'/'member_0'/'pred_holdout_trade.npz'); trade_pos=z0['positions']; trade_dates=z0['dates'].astype(str); z0.close()
    print('positions',len(train_pos),len(val_pos),len(trade_pos),flush=True)
    out=TR/'ensemble'; out.mkdir(parents=True,exist_ok=True)
    # ---------- Router training labels from training-period members only ----------
    learned_train=load_ensemble('router_train',valid,train_pos,train_dates,psha)
    labels=[]; rows=[]; skipped=[]; used_positions=[]
    for pi,t in enumerate(train_pos):
        idx=np.flatnonzero(valid[t]); local_cand=np.flatnonzero(cand[t,idx])
        if len(local_cand)<20:
            skipped.append({'signal_date':dates[t],'candidate_count':int(len(local_cand))})
            continue
        yret=forward[t,idx[local_cand]].astype(np.float64)
        avg_w=[]; per_ticket={}
        for wi,w in enumerate(GRID):
            vals=[]
            for b in range(8):
                combined=(1.0-w)*base_rank[t,idx]+w*learned_train[pi,b,idx]
                ranked=prank(combined)
                order=local_cand[np.argsort(-ranked[local_cand],kind='stable')[:20]]
                vals.append(float(np.mean(forward[t,idx[order]])))
            avg_w.append(float(np.mean(vals))); per_ticket[wi]=vals
        best=int(np.argmax(avg_w))
        labels.append(best); used_positions.append(int(t))
        rows.append({'signal_date':dates[t],'ret_w0':avg_w[0],'ret_w1':avg_w[1],'ret_w2':avg_w[2],'ret_w3':avg_w[3],'ret_w4':avg_w[4],'best_w':GRID[best],'best_index':best})
    labels=np.asarray(labels,dtype=np.int64)
    import csv
    with open(out/'router_training_labels.csv','w',newline='',encoding='utf-8') as f:
        wr=csv.DictWriter(f,fieldnames=list(rows[0].keys())); wr.writeheader(); wr.writerows(rows)
    class_counts={str(i):int((labels==i).sum()) for i in range(5)}
    print('router labels used',len(labels),'skipped_sparse',len(skipped),'classes',class_counts,flush=True)
    Xtrain=router_features[np.asarray(used_positions)].astype(np.float64)
    assert np.isfinite(Xtrain).all()
    mean=Xtrain.mean(axis=0); scale=Xtrain.std(axis=0,ddof=0); scale=np.where(scale<1e-12,1.0,scale); center=np.zeros(6)
    z=np.clip((Xtrain-mean)/scale,-3.0,3.0)-center
    from sklearn.linear_model import LogisticRegression
    clf=LogisticRegression(C=1.0,solver='lbfgs',max_iter=5000,random_state=20261230)
    clf.fit(z,labels)
    classes=[int(x) for x in clf.classes_]
    assert classes==[0,1,2,3,4], f'not all router classes observed: {classes}'
    beta=clf.coef_.T.astype(np.float64); intercept=clf.intercept_.astype(np.float64)
    router={'experiment_id':protocol['experiment_id'],'protocol_sha256':psha,'features':['market_return20','breadth','market_vol20','dispersion20','turnover_ratio_log','style_momentum20'],'mean':mean.tolist(),'scale':scale.tolist(),'center':center.tolist(),'beta':beta.tolist(),'intercept':intercept.tolist(),'classes':classes,'temperature':0.01,'grid_w':GRID,'training_signals_available':len(train_pos),'training_dates':len(labels),'skipped_sparse_dates':skipped,'mature_holdout_metric_signals':134,'train_first':dates[train_pos[0]],'train_last':dates[train_pos[-1]],'class_counts':class_counts,'fit_sec':None}
    (out/'router.json').write_text(json.dumps(router,ensure_ascii=False,indent=2),encoding='utf-8')
    print('router fitted beta',beta.shape,'intercept',intercept,flush=True)
    del learned_train, Xtrain, z; gc.collect()
    # ---------- Assemble validation and holdout trade predictions ----------
    results={'protocol_sha256':psha,'router':router,'files_sha256':{}}
    for prefix,pos,pdates in [('val_weekly',val_pos,val_dates),('holdout_trade',trade_pos,trade_dates)]:
        learned=load_ensemble(prefix,valid,pos,pdates,psha)
        rf=router_features[pos].astype(np.float64)
        zz=np.clip((rf-mean)/scale,-3.0,3.0)-center
        u=zz@beta+intercept
        pr=np.exp((u-u.max(axis=1,keepdims=True))/0.01); pr=pr/pr.sum(axis=1,keepdims=True)
        w=pr@np.asarray(GRID)
        assert np.isfinite(w).all() and (w>=0).all() and (w<=0.70).all()
        with open(out/f'router_weights_{prefix}.csv','w',newline='',encoding='utf-8') as f:
            wr=csv.writer(f); wr.writerow(['signal_date','weight_w','p0','p1','p2','p3','p4'])
            for pi,t in enumerate(pos): wr.writerow([dates[t],f'{w[pi]:.10f}']+[f'{x:.10f}' for x in pr[pi]])
        scores=np.full((8,len(pos),N),np.nan,dtype=np.float32)
        for pi,t in enumerate(pos):
            idx=np.flatnonzero(valid[t])
            for b in range(8):
                combined=(1.0-w[pi])*base_rank[t,idx]+w[pi]*learned[pi,b,idx]
                scores[b,pi,idx]=prank(combined)
        np.savez(out/f'predictions_{prefix}.npz',scores=scores,positions=np.asarray(pos,dtype=np.int32),dates=np.asarray(pdates),ticket_bins=np.asarray(BINS,dtype=np.float32),router_weight=w.astype(np.float32))
        results['files_sha256'][f'predictions_{prefix}.npz']=sha256(out/f'predictions_{prefix}.npz')
        print('ASSEMBLED',prefix,scores.shape,'w mean/min/max',float(w.mean()),float(w.min()),float(w.max()),flush=True)
        if prefix=='val_weekly':
            summ=evaluate_final(scores,pos,valid,cand,fwd_rank,forward); results['val_summary']=summ
        else:
            mature=[j for j,t in enumerate(pos) if t+21<T and dates[t+21]<=protocol['split']['holdout_label_end']]
            assert len(mature)==134, f'mature trade positions {len(mature)}'
            summ=evaluate_final(scores[:,mature,:],pos[mature],valid,cand,fwd_rank,forward); results['holdout_summary']=summ
            results['holdout_n_metric_dates']=len(mature)
            results['holdout_metric_first_signal']=dates[pos[mature[0]]]; results['holdout_metric_last_signal']=dates[pos[mature[-1]]]
            # evaluate raw member ensemble mean as a diagnostic without router/base blending
            # (not used for model selection)
        del learned,scores; gc.collect()
    results['elapsed_seconds']=round(time.time()-t_all,1)
    router['fit_sec']=None
    (out/'ensemble_metrics.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
    print('ENSEMBLE_DONE val_ic',results['val_summary']['rank_ic_mean'],'holdout_ic',results['holdout_summary']['rank_ic_mean'],'holdout_excess',results['holdout_summary']['top20_excess_20d'],'elapsed',results['elapsed_seconds'],flush=True)

if __name__ == '__main__':
    main()
