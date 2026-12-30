#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Full-A cross-sectional shared-weight LSTM experiment (pre-registered protocol)."""
from __future__ import annotations
import argparse, bisect, hashlib, json, math, os, time
from pathlib import Path
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import torch.nn.functional as F
from scipy.stats import rankdata

torch.set_num_threads(4)
PROJECT = Path(__file__).resolve().parents[1]
FULL_A = PROJECT.parent / 'full_a_rebuild_20261230'
CACHE = PROJECT / 'cache'
RUNS = PROJECT / 'runs'

def require(c, m):
    if not c: raise RuntimeError(m)

def sha256(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for b in iter(lambda:f.read(4*1024*1024),b''): h.update(b)
    return h.hexdigest()

def atomic_json(path, value):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
    os.replace(tmp,path)

def seed_everything(seed):
    import random
    random.seed(seed); np.random.seed(seed); torch.manual_seed(seed)
    if torch.cuda.is_available(): torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.benchmark=False; torch.backends.cudnn.deterministic=True

def load_axes():
    dates=[str(x) for x in json.loads((FULL_A/'scores'/'dates.json').read_text(encoding='utf-8'))]
    symbols=[str(x) for x in json.loads((FULL_A/'scores'/'symbols.json').read_text(encoding='utf-8'))]
    return dates,symbols

def build_cache(protocol):
    CACHE.mkdir(parents=True,exist_ok=True)
    feat_path=CACHE/'features_float16.npy'; names_path=CACHE/'feature_names.json'; fwd_path=CACHE/'forward20_float32.npy'
    dates,symbols=load_axes(); T,N=len(dates),len(symbols)
    manifest=json.loads((FULL_A/'scores'/'scores_manifest.json').read_text(encoding='utf-8'))
    factors=manifest['factors']; require(len(factors)==50,'expected 50 factors')
    names=[f['id'] for f in factors]+['log_amount20_cs_z','market_return20','market_vol20','market_dispersion20','factor_availability']
    require(len(names)==55,'expected 55 features')
    if feat_path.exists() and names_path.exists() and fwd_path.exists():
        saved=json.loads(names_path.read_text(encoding='utf-8'))
        if saved.get('names')==names and feat_path.stat().st_size>=T*N*len(names)*2 and fwd_path.stat().st_size>=T*N*4:
            return names, feat_path, fwd_path
    print('building feature cache',flush=True)
    elig=np.load(FULL_A/'universe'/'eligible.npy',mmap_mode='r')
    tmp_feat=CACHE/'features_float16.building.npy'
    out=np.lib.format.open_memmap(tmp_feat,mode='w+',dtype=np.float16,shape=(T,N,len(names)))
    finite_count=np.zeros((T,N),dtype=np.int16)
    for k,f in enumerate(factors):
        a=np.load(FULL_A/'scores'/f['score_file'],mmap_mode='r')
        require(a.shape==(T,N),'score shape mismatch: '+f['id'])
        arr=np.asarray(a,dtype=np.float32)
        fin=np.isfinite(arr); finite_count+=fin.astype(np.int16)
        out[:,:,k]=np.where(fin,arr,0).astype(np.float16)
        print('factor',k,f['id'],flush=True)
    del arr,fin,a
    # engineered 1: 20-session mean log amount, robust z among eligible cross-section
    amount=np.load(FULL_A/'data'/'matrices'/'amount.npy',mmap_mode='r')
    loga=np.log1p(np.maximum(np.nan_to_num(np.asarray(amount,dtype=np.float32),nan=0.0,posinf=0.0,neginf=0.0),0.0)).astype(np.float32)
    cs=np.cumsum(loga,axis=0,dtype=np.float64)
    roll=np.zeros((T,N),dtype=np.float32)
    prev=np.vstack([np.zeros((1,N),dtype=np.float64),cs[0:T-20]])
    roll[19:]=((cs[19:]-prev)/20.0).astype(np.float32)
    del cs,prev,loga,amount
    col55=np.zeros((T,N),dtype=np.float32)
    for t in range(19,T):
        x=roll[t]; mask=np.asarray(elig[t],dtype=bool)&np.isfinite(x)
        if int(mask.sum())<100: continue
        vals=x[mask]; med=float(np.median(vals)); mad=float(np.median(np.abs(vals-med))); scale=1.4826*mad
        if scale>1e-12: col55[t,mask]=np.clip((vals-med)/scale,-3.0,3.0)
    out[:,:,50]=col55.astype(np.float16); del roll,col55
    print('engineered log_amount20 done',flush=True)
    # engineered 2: market state, expanding standardization only up to t
    adj=np.load(FULL_A/'data'/'matrices'/'adj_close.npy',mmap_mode='r')
    ret=np.full((T,N),np.nan,dtype=np.float32)
    for t in range(1,T):
        r=np.asarray(adj[t],dtype=np.float32)/np.asarray(adj[t-1],dtype=np.float32)-1.0
        ret[t]=np.where(np.isfinite(r)&(r>-1.0),r,np.nan)
    del adj
    mret=np.full(T,np.nan,dtype=np.float64); dis=np.full(T,np.nan,dtype=np.float64)
    for t in range(1,T):
        mask=np.asarray(elig[t],dtype=bool)&np.isfinite(ret[t])
        if int(mask.sum())>=100:
            vals=ret[t,mask].astype(np.float64); mret[t]=vals.mean(); dis[t]=vals.std(ddof=0)
    del ret
    sret=pd.Series(mret); sdis=pd.Series(dis)
    mkt=pd.DataFrame({
      'market_return20':sret.rolling(20,min_periods=20).sum(),
      'market_vol20':sret.rolling(20,min_periods=20).std(ddof=0),
      'market_dispersion20':sdis.rolling(20,min_periods=20).mean()})
    for k,col in enumerate(['market_return20','market_vol20','market_dispersion20']):
        s=mkt[col]; base=s.expanding(min_periods=60).mean(); sd=s.expanding(min_periods=60).std(ddof=0)
        z=((s-base)/sd.where(sd>1e-15,1.0)).fillna(0.0).clip(-3.0,3.0).to_numpy(dtype=np.float16)
        out[:,:,51+k]=z[:,None]
    out[:,:,54]=(finite_count.astype(np.float32)/50.0).astype(np.float16)
    del finite_count,mkt
    out.flush(); del out
    os.replace(tmp_feat,feat_path)
    # forward label t: adj_open[t+21] / adj_open[t+1] - 1
    op=np.load(FULL_A/'data'/'matrices'/'open.npy',mmap_mode='r'); af=np.load(FULL_A/'data'/'matrices'/'adj_factor.npy',mmap_mode='r')
    aopen=(np.asarray(op,dtype=np.float64)*np.asarray(af,dtype=np.float64)).astype(np.float32)
    del op,af
    fwd=np.full((T,N),np.nan,dtype=np.float32)
    with np.errstate(divide='ignore',invalid='ignore'):
        fwd[:-21]=(aopen[21:]/aopen[1:-20]-1.0).astype(np.float32)
    fwd[~np.isfinite(fwd)]=np.nan
    tmp_fwd=CACHE/'forward20_float32.building.npy'
    np.save(tmp_fwd,fwd); os.replace(tmp_fwd,fwd_path)
    atomic_json(names_path,{'names':names,'factor_count':50,'engineered':names[50:],'feature_dtype':'float16','forward_dtype':'float32','panel_years':[dates[0],dates[-1]],'n_dates':T,'n_symbols':N})
    print('feature cache built',flush=True)
    return names,feat_path,fwd_path

class SharedLSTMRanker(nn.Module):
    def __init__(self,input_size=55,hidden_size=96,num_layers=2,dropout=0.20):
        super().__init__()
        self.input_drop=nn.Dropout(0.10)
        self.lstm=nn.LSTM(input_size,hidden_size,num_layers=num_layers,batch_first=True,dropout=dropout if num_layers>1 else 0.0)
        self.norm=nn.LayerNorm(hidden_size)
        self.head=nn.Linear(hidden_size,1)
    def forward(self,x):
        h,_=self.lstm(self.input_drop(x))
        return self.head(self.norm(h[:,-1,:])).squeeze(-1)

def weekly_metric_positions(dates,start,end,L=20,stride=5):
    first=bisect.bisect_left(dates,start); out=[]
    for t in range(max(first,L-1),len(dates)-21):
        if dates[t]>end: break
        if dates[t+21]<=end: out.append(t)
    return out[::stride]

def trading_positions(dates,start,end,cadence=5):
    first=bisect.bisect_left(dates,start); require(first is not None and first>0,'bad trading start')
    out=[]; p=first-1
    while p+1<len(dates) and dates[p+1]<=end:
        out.append(p); p+=cadence
    return out

def make_targets(forward,elig,deadzone=0.02):
    T,N=forward.shape; target=np.zeros((T,N),dtype=np.float32)
    for t in range(T-21):
        valid=np.flatnonzero(np.asarray(elig[t],dtype=bool)&np.isfinite(forward[t]))
        if len(valid)<100: continue
        pct=rankdata(forward[t,valid],method='average')/float(len(valid))
        y=np.clip((pct-deadzone)/(1.0-2.0*deadzone),0.0,1.0)
        y=y/y.sum(); target[t,valid]=y.astype(np.float32)
    return target

def cross_section_eval(score_mat,positions,dates,elig,forward,top_n=20):
    rows=[]
    for row,t in enumerate(positions):
        mask=np.asarray(elig[t],dtype=bool)&np.isfinite(score_mat[row])&np.isfinite(forward[t]); n=int(mask.sum())
        if n<100: continue
        s=score_mat[row,mask].astype(np.float64); r=forward[t,mask].astype(np.float64)
        ic=float(np.corrcoef(rankdata(s,method='average'),rankdata(r,method='average'))[0,1])
        order=np.argsort(-s,kind='stable')[:top_n]
        rows.append({'signal_date':dates[t],'label_date':dates[t+21],'n':n,'rank_ic':ic,'top20_mean_20d':float(r[order].mean()),'universe_mean_20d':float(r.mean()),'top20_excess_20d':float(r[order].mean()-r.mean())})
    df=pd.DataFrame(rows)
    if df.empty: return df,{}
    ic=df['rank_ic'].to_numpy(dtype=float); mean=float(ic.mean()); sd=float(ic.std(ddof=1)) if len(ic)>1 else float('nan')
    summary={'n_dates':int(len(df)),'ic_mean':mean,'ic_std':sd,'ic_min':float(ic.min()),'ic_max':float(ic.max()),'ic_positive_rate':float((ic>0).mean()),'icir_per_signal':float(mean/sd) if sd and np.isfinite(sd) and sd>0 else None,'top20_mean_20d':float(df['top20_mean_20d'].mean()),'universe_mean_20d':float(df['universe_mean_20d'].mean()),'top20_excess_20d':float(df['top20_excess_20d'].mean()),'top20_beats_universe_rate':float((df['top20_excess_20d']>0).mean())}
    return df,summary

@torch.no_grad()
def predict_positions(model,positions,features,elig,L,device,batch_stocks=4096):
    model.eval(); N=features.shape[1]; out=np.full((len(positions),N),np.nan,dtype=np.float32)
    for row,t in enumerate(positions):
        idx=np.flatnonzero(elig[t]); require(t>=L-1,'sequence history unavailable')
        for s in range(0,len(idx),batch_stocks):
            sel=idx[s:s+batch_stocks]
            seq=features[t-L+1:t+1,sel,:].transpose(1,0,2)
            x=torch.from_numpy(np.ascontiguousarray(seq)).to(device=device,dtype=torch.float32)
            score=model(x).detach().cpu().numpy().astype(np.float64)
            out[row,sel]=score
    return out

class TrainSampler:
    def __init__(self,positions,target,features,train_end,L,seed,stocks_per_date=128,dates_per_batch=16):
        self.positions=list(positions); self.target=target; self.features=features; self.L=L
        self.rng=np.random.default_rng(seed); self.stocks_per_date=stocks_per_date; self.dates_per_batch=dates_per_batch
        require(len(self.positions)>0,'no training dates')
        self.steps_per_epoch=int(math.ceil(len(self.positions)/dates_per_batch))
    def epoch(self):
        order=self.rng.permutation(len(self.positions))
        for b in range(self.steps_per_epoch):
            rows=order[b*self.dates_per_batch:(b+1)*self.dates_per_batch]
            if not len(rows): continue
            ts=[]; js=[]; ys=[]
            for r in rows:
                t=self.positions[int(r)]; valid=np.flatnonzero(self.target[t]>0)
                require(len(valid)>0,'empty valid stocks')
                sel=self.rng.choice(valid,size=self.stocks_per_date,replace=len(valid)<self.stocks_per_date)
                ts.append(np.full(self.stocks_per_date,t,dtype=np.int32)); js.append(sel.astype(np.int32)); ys.append(self.target[t,sel])
            tarr=np.concatenate(ts); jarr=np.concatenate(js); y=np.concatenate(ys).astype(np.float32)
            times=tarr[:,None]+np.arange(-self.L+1,1,dtype=np.int32)[None,:]
            x=self.features[times,jarr[:,None],:].astype(np.float32,casting='unsafe')
            yield torch.from_numpy(x),torch.from_numpy(y)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--seed',type=int,required=True)
    ap.add_argument('--max-epochs',type=int,default=None)
    ap.add_argument('--output-dir',type=str,default=None)
    ap.add_argument('--device',type=str,default='cuda:0')
    ap.add_argument('--limit-train-dates',type=int,default=None)
    ap.add_argument('--limit-val-dates',type=int,default=None)
    args=ap.parse_args()
    protocol=json.loads((PROJECT/'protocol.json').read_text(encoding='utf-8'))
    require(args.seed in protocol['seeds'],'seed was not pre-registered')
    device=torch.device(args.device); require(device.type=='cuda' and torch.cuda.is_available(),'CUDA required')
    torch.cuda.set_device(device)
    outdir=Path(args.output_dir) if args.output_dir else RUNS/f'seed_{args.seed}'
    outdir.mkdir(parents=True,exist_ok=True)
    print('torch',torch.__version__,'device',torch.cuda.get_device_name(device),'seed',args.seed,flush=True)
    seed_everything(args.seed)
    dates,symbols=load_axes(); T,N=len(dates),len(symbols)
    names,feat_path,fwd_path=build_cache(protocol)
    print('loading cache into RAM',flush=True)
    features=np.load(feat_path)
    forward=np.load(fwd_path)
    elig=np.load(FULL_A/'universe'/'eligible.npy')
    require(features.shape==(T,N,55),'feature shape mismatch')
    target=make_targets(forward,elig,0.02)
    L=int(protocol['model']['sequence_length'])
    # Explicit pre-registered windows.
    train_pos=weekly_metric_positions(dates,'20100104','20201231',L,5)
    val_pos=weekly_metric_positions(dates,'20210104','20231229',L,5)
    trade_pos=trading_positions(dates,'20240101','20261104',5)
    if args.limit_train_dates: train_pos=train_pos[:args.limit_train_dates]
    if args.limit_val_dates: val_pos=val_pos[:args.limit_val_dates]
    print('positions train',len(train_pos),dates[train_pos[0]],dates[train_pos[-1]],'val',len(val_pos),dates[val_pos[0]],dates[val_pos[-1]],'test_trade',len(trade_pos),flush=True)
    model=SharedLSTMRanker().to(device)
    print('model parameters',sum(p.numel() for p in model.parameters()),flush=True)
    mc=protocol['model']; opt=torch.optim.AdamW(model.parameters(),lr=mc['learning_rate'],weight_decay=mc['weight_decay'])
    scheduler=torch.optim.lr_scheduler.ReduceLROnPlateau(opt,mode='max',factor=0.5,patience=3,min_lr=1e-5)
    sampler=TrainSampler(train_pos,target,features,'20201231',L,args.seed,stocks_per_date=mc['sampled_stocks_per_date'],dates_per_batch=mc['training_dates_per_batch'])
    max_epochs=args.max_epochs if args.max_epochs is not None else int(mc['epochs_max'])
    es=protocol['early_stopping']; patience=0; best_val=-float('inf'); best_epoch=None; history=[]
    start_time=time.time()
    for epoch in range(1,max_epochs+1):
        model.train(); losses=[]; ep0=time.time()
        for x,y in sampler.epoch():
            x=x.to(device,non_blocking=True); y=y.to(device,non_blocking=True)
            opt.zero_grad(set_to_none=True)
            score=model(x)
            loss=F.cross_entropy(score/0.25,y)
            loss.backward(); torch.nn.utils.clip_grad_norm_(model.parameters(),mc['gradient_clip_norm']); opt.step()
            losses.append(float(loss.detach().cpu()))
        ep_train=time.time()-ep0
        val_mat=predict_positions(model,val_pos,features,elig,L,device)
        _,val_sum=cross_section_eval(val_mat,val_pos,dates,elig,forward,top_n=20)
        val_ic=val_sum.get('ic_mean',float('nan'))
        if not np.isfinite(val_ic): val_ic=-float('inf')
        old_lr=opt.param_groups[0]['lr']; scheduler.step(val_ic); new_lr=opt.param_groups[0]['lr']
        improved=val_ic>best_val+float(es['min_delta'])
        if improved:
            best_val=float(val_ic); best_epoch=epoch; patience=0
            torch.save({'model_state':model.state_dict(),'seed':args.seed,'epoch':epoch,'val_ic':float(val_ic),'input_size':55,'hidden_size':mc['hidden_size'],'num_layers':mc['num_layers'],'dropout':mc['dropout'],'feature_names':names},outdir/'best.pt')
        else: patience+=1
        rec={'epoch':epoch,'train_loss':float(np.mean(losses)),'val_ic':float(val_ic),'val_top20_excess_20d':val_sum.get('top20_excess_20d'),'best_val_ic':best_val,'best_epoch':best_epoch,'lr':new_lr,'train_seconds':round(ep_train,2),'total_seconds':round(time.time()-start_time,1)}
        history.append(rec); atomic_json(outdir/'history.json',{'seed':args.seed,'history':history,'smoke':bool(args.limit_train_dates or args.limit_val_dates)})
        print(json.dumps(rec,ensure_ascii=False),flush=True)
        if patience>=int(es['patience_epochs']): print('early stopping at epoch',epoch,flush=True); break
    ckpt=torch.load(outdir/'best.pt',map_location=device,weights_only=False)
    model.load_state_dict(ckpt['model_state']); model.eval()
    print('best epoch',best_epoch,'val_ic',best_val,flush=True)
    train_mat=predict_positions(model,train_pos,features,elig,L,device)
    _,train_sum=cross_section_eval(train_mat,train_pos,dates,elig,forward,top_n=20)
    val_mat=predict_positions(model,val_pos,features,elig,L,device)
    val_df,val_sum=cross_section_eval(val_mat,val_pos,dates,elig,forward,top_n=20)
    test_mat=predict_positions(model,trade_pos,features,elig,L,device)
    metric_positions=[t for t in trade_pos if t+21<T and dates[t+21]<='20261104' and dates[t]>='20240101']
    test_positions_arg=metric_positions if not (args.limit_train_dates or args.limit_val_dates) else trade_pos[:min(2,len(trade_pos))]
    test_mat_metric=test_mat[[trade_pos.index(t) for t in test_positions_arg]]
    test_df,test_sum=cross_section_eval(test_mat_metric,test_positions_arg,dates,elig,forward,top_n=20)
    pred_path=outdir/f'test_predictions_seed{args.seed}.npz'
    np.savez_compressed(pred_path,positions=np.asarray(trade_pos,dtype=np.int32),dates=np.asarray([dates[t] for t in trade_pos]),scores=test_mat.astype(np.float32),seed=np.int32(args.seed))
    if len(val_df): val_df.to_csv(outdir/'validation_metrics.csv',index=False,encoding='utf-8-sig')
    if len(test_df): test_df.to_csv(outdir/'test_metrics.csv',index=False,encoding='utf-8-sig')
    metrics={'experiment_id':protocol['experiment_id'],'seed':args.seed,'protocol_sha256':sha256(PROJECT/'protocol.json'),'smoke':bool(args.limit_train_dates or args.limit_val_dates),'best_epoch':best_epoch,'max_epochs':max_epochs,'epochs_run':len(history),'device':str(device),'gpu_name':torch.cuda.get_device_name(device),'torch_version':torch.__version__,'numpy_version':np.__version__,'pandas_version':pd.__version__,'parameter_count':int(sum(p.numel() for p in model.parameters())),'feature_names':names,'train':train_sum,'validation':val_sum,'test':test_sum,'test_metric_dates':len(metric_positions),'test_trade_signals':len(trade_pos),'test_first_signal':dates[trade_pos[0]],'test_last_signal':dates[trade_pos[-1]],'test_first_metric_signal':dates[metric_positions[0]] if metric_positions else None,'test_last_metric_signal':dates[metric_positions[-1]] if metric_positions else None,'best_checkpoint':str(outdir/'best.pt'),'best_checkpoint_sha256':sha256(outdir/'best.pt'),'predictions_file':str(pred_path),'predictions_sha256':sha256(pred_path),'history_sha256':sha256(outdir/'history.json'),'total_seconds':round(time.time()-start_time,1)}
    atomic_json(outdir/'metrics.json',metrics)
    print(json.dumps({'seed':args.seed,'train_ic':train_sum.get('ic_mean'),'val_ic':val_sum.get('ic_mean'),'test':test_sum,'total_seconds':metrics['total_seconds']},ensure_ascii=False),flush=True)

if __name__=='__main__':
    main()