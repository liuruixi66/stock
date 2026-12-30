"""Build stock-major Transformer cache directly from the 50 audited full-A score memmaps."""
import json, hashlib, os, time
from pathlib import Path
import numpy as np
ROOT = Path(__file__).resolve().parents[1]
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'
OUT = ROOT/'transformer'/'cache'
OUT.mkdir(parents=True, exist_ok=True)
def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for c in iter(lambda:f.read(16*1024*1024), b''): h.update(c)
    return h.hexdigest()
def load(p): return json.loads(Path(p).read_text(encoding='utf-8'))
def save(p,o):
    p=Path(p); tmp=p.with_name(p.name+'.writing'); tmp.write_text(json.dumps(o,ensure_ascii=False,indent=2)+'\n',encoding='utf-8'); os.replace(tmp,p)
def main():
    t0=time.time()
    sm=load(FULL_A/'scores'/'scores_manifest.json')
    names=[x['id'] for x in sm['factors']]
    assert len(names)==50
    dates=[str(x) for x in load(FULL_A/'data'/'dates.json')]
    symbols=[str(x) for x in load(FULL_A/'data'/'symbols.json')]
    T,N=len(dates),len(symbols); assert (T,N)==(5060,5880)
    # Raw float16 date-major working tensor, NaN is preserved; missing values become 0 only after masks pass.
    big=np.empty((T,N,50),dtype=np.float16)
    finite_count=np.zeros((T,N),dtype=np.uint8)
    for j,fac in enumerate(sm['factors']):
        arr=np.load(FULL_A/'scores'/fac['score_file'], mmap_mode='r')
        assert arr.shape==(T,N)
        big[:,:,j]=arr
        finite_count += np.isfinite(arr).astype(np.uint8)
    print('loaded 50 score matrices', round(time.time()-t0,1), flush=True)
    elig=np.load(FULL_A/'universe'/'eligible.npy',mmap_mode='r')
    history_ok=np.zeros((T,N),dtype=np.uint8)
    dst_path=OUT/'features_stockmajor_float16.npy'
    dst=np.lib.format.open_memmap(dst_path,mode='w+',dtype=np.float16,shape=(N,T,50))
    for start in range(0,N,256):
        end=min(N,start+256)
        dst[start:end]=big[:,start:end,:].transpose(1,0,2)
        history_ok[:,start:end]=(np.asarray(elig[:,start:end],dtype=bool) & (finite_count[:,start:end]>=40)).astype(np.uint8)
    dst.flush(); del dst,big,finite_count
    print('transposed and wrote cache', round(time.time()-t0,1), flush=True)
    np.save(OUT/'history_ok_uint8.npy',history_ok)
    op=np.load(FULL_A/'data'/'matrices'/'open.npy',mmap_mode='r')
    af=np.load(FULL_A/'data'/'matrices'/'adj_factor.npy',mmap_mode='r')
    adj_open=(np.asarray(op,dtype=np.float64)*np.asarray(af,dtype=np.float64)).astype(np.float32)
    np.save(OUT/'adj_open_float32.npy',adj_open)
    ok=history_ok.astype(bool)
    hist_prefix=np.vstack([np.zeros((1,N),dtype=np.int32),np.cumsum(ok,axis=0,dtype=np.int32)])
    price_ok=np.isfinite(adj_open)&(adj_open>0)
    price_prefix=np.vstack([np.zeros((1,N),dtype=np.int32),np.cumsum(price_ok,axis=0,dtype=np.int32)])
    counts={}
    for year in range(2010,2027):
        sig=[]; nsig=0
        for t in range(59,T-21):
            if dates[t].startswith(str(year)):
                hv=(hist_prefix[t+1]-hist_prefix[t+1-60])==60
                fv=(price_prefix[t+22]-price_prefix[t+1])==21
                sig.append(int((hv&fv).sum())); nsig+=1
        counts[str(year)]={'days':int(nsig),'sum_all_daily_candidates':int(sum(sig)),'mean_daily_candidates':float(np.mean(sig))}
    def weekly(start,end):
        first=next(i for i,d in enumerate(dates) if d>=start)
        out=[]; t=first
        while t<=T-22 and dates[t]<=end and dates[t+21]<=end:
            out.append(t); t+=5
        return out
    splits={'train':weekly('20100104','20201231'),'validation':weekly('20210104','20231229'),'holdout':weekly('20240102','20261104')}
    sample_index={}
    for split,poss in splits.items():
        ss=[]; dd=[]
        for t in poss:
            hv=(hist_prefix[t+1]-hist_prefix[t+1-60])==60
            fv=(price_prefix[t+22]-price_prefix[t+1])==21
            idx=np.flatnonzero(hv&fv).astype(np.int32)
            ss.append(idx); dd.append(np.full(len(idx),t,dtype=np.int32))
        sample_index[split]={'t':np.concatenate(dd),'s':np.concatenate(ss)}
        print(split,'dates',len(poss),'samples',len(sample_index[split]['t']),'first',dates[poss[0]],'last',dates[poss[-1]],flush=True)
    np.savez_compressed(OUT/'sample_index_weekly.npz',
        train_t=sample_index['train']['t'],train_s=sample_index['train']['s'],
        val_t=sample_index['validation']['t'],val_s=sample_index['validation']['s'],
        holdout_t=sample_index['holdout']['t'],holdout_s=sample_index['holdout']['s'],
        train_dates=np.asarray([dates[t] for t in splits['train']]),val_dates=np.asarray([dates[t] for t in splits['validation']]),holdout_dates=np.asarray([dates[t] for t in splits['holdout']]))
    meta_out={'source_scores_manifest':str((FULL_A/'scores'/'scores_manifest.json').resolve()),'source_scores_manifest_sha256':sha(FULL_A/'scores'/'scores_manifest.json'),
              'score_files_sha256':{fac['id']:sha(FULL_A/'scores'/fac['score_file']) for fac in sm['factors']},
              'n_factors':50,'dtype':'float16','cache_shape':[N,T,50],'nan_preserved':True,
              'cache_file':str(dst_path.resolve()),'cache_sha256':sha(dst_path),'adj_open_file':str((OUT/'adj_open_float32.npy').resolve()),'adj_open_sha256':sha(OUT/'adj_open_float32.npy'),
              'history_ok_file':str((OUT/'history_ok_uint8.npy').resolve()),'history_ok_sha256':sha(OUT/'history_ok_uint8.npy'),
              'sample_index_file':str((OUT/'sample_index_weekly.npz').resolve()),'sample_index_sha256':sha(OUT/'sample_index_weekly.npz'),
              'dates':dates,'symbols':symbols,'split_dates':{k:[dates[t] for t in v] for k,v in splits.items()},
              'split_sizes':{k:int(len(v['t'])) for k,v in sample_index.items()},'year_daily_candidates':counts,
              'built_seconds':float(time.time()-t0)}
    save(OUT/'cache_meta.json',meta_out)
    print('DONE',meta_out['split_sizes'],'year_counts',counts,'sec',round(time.time()-t0,1),flush=True)
if __name__=='__main__': main()
