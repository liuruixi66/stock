"""Train newly initialized full-A TFRegime-style members and export ticket score panels."""
from __future__ import annotations
import argparse, json, time, hashlib, gc
from pathlib import Path
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from scipy.stats import rankdata

ROOT = Path(__file__).resolve().parents[1]
TR = ROOT / 'tfregime'
CACHE = TR / 'cache'
FULL_A = ROOT.parent / 'full_a_rebuild_20261230'
MAT = FULL_A / 'data' / 'matrices'
BINS = [1500, 2000, 2500, 3500, 6000, 12000, 24000, 45000]
SEQ = 120

def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for c in iter(lambda: f.read(16*1024*1024), b''): h.update(c)
    return h.hexdigest()

class Experts(nn.Module):
    def __init__(self):
        super().__init__()
        def ff(): return nn.Sequential(nn.Linear(256,512),nn.GELU(),nn.Dropout(.22),nn.Linear(512,256))
        self.shared = ff(); self.experts = nn.ModuleList(ff() for _ in range(4)); self.router = nn.Linear(256,4,bias=False)
    def forward(self,x):
        a = x.flatten(0,1); weight,ids = self.router(a).float().softmax(-1).max(1)
        y = self.shared(a); routed = torch.zeros_like(y)
        for i,expert in enumerate(self.experts):
            at = torch.nonzero(ids == i, as_tuple=True)[0]
            if len(at):
                routed.index_copy_(0, at, expert(a.index_select(0,at)).to(routed.dtype))
        return (y + weight[:,None].to(y.dtype)*routed).reshape_as(x)

class Encoder(nn.Module):
    def __init__(self):
        super().__init__()
        self.embed = nn.Sequential(nn.Linear(14,256),nn.LayerNorm(256),nn.GELU(),nn.Dropout(.22))
        self.patch_embed = nn.Linear(1280,256); self.pos = nn.Parameter(torch.zeros(1,24,256))
        layer = nn.TransformerEncoderLayer(256,8,1024,.22,activation='gelu',batch_first=True,norm_first=True)
        self.enc = nn.TransformerEncoder(layer,6,norm=nn.LayerNorm(256),enable_nested_tensor=False)
        for layer in list(self.enc.layers)[-2:]:
            del layer.linear1, layer.linear2
            layer.moe = Experts()
    def forward(self,x):
        z = self.patch_embed(self.embed(x).reshape(len(x),24,1280)) + self.pos
        for layer in self.enc.layers:
            a = layer.norm1(z); first = layer.self_attn(a,a,a,need_weights=False)[0]; h = layer.norm2(z+first)
            ff = layer.moe(h) if hasattr(layer,'moe') else layer.linear2(layer.activation(layer.linear1(h)))
            z = z + (first + ff)
        return self.enc.norm(z[:,-1])

class Member(nn.Module):
    def __init__(self):
        super().__init__()
        def policy(n): return nn.Sequential(nn.Linear(n,32),nn.Tanh(),nn.Linear(32,3))
        self.enc = Encoder()
        self.head = nn.Sequential(nn.Linear(262,48),nn.GELU(),nn.Dropout(.12),nn.Linear(48,1))
        self.aware = policy(14); self.ticket = policy(3)
    def forward(self,x,cond,base):
        z = self.enc(x)
        data = torch.cat([z.unsqueeze(0).expand(8,-1,-1), cond], dim=-1)
        return self.head(data).squeeze(-1).float() + 0.35 * base.unsqueeze(0)

def make_member(seed):
    torch.manual_seed(int(seed))
    return Member()

def make_cond(prices, tickets, br, trend):
    # prices [B], tickets [8], br/trend [B] -> [8,B,6]
    price = prices.float().unsqueeze(1); ticket = tickets.float().unsqueeze(0)
    b = len(prices); lot = price * 100.0
    gross = (torch.floor((ticket - 5.0) / (lot * 1.015)) * lot).clamp_min(0.0)
    cols = [torch.log(ticket / 2500.0) / 3.0 * torch.ones_like(price),
            (lot / ticket).clamp(0.0, 2.0),
            gross / ticket,
            (10.0 / gross.clamp_min(500.0)).clamp_min(0.0003) * 50.0,
            br.float().unsqueeze(1).expand(b,8),
            trend.float().unsqueeze(1).expand(b,8)]
    return torch.stack(cols, dim=-1).permute(1,0,2).contiguous()

def weekly_positions(dates,start,end,stride=5,L=21):
    pos = [t for t in range(len(dates)-L) if dates[t] >= start and dates[t+L] <= end]
    return pos[::stride]

def trade_positions(dates,start='20240101',end='20261104',cadence=5):
    first = next(i for i,d in enumerate(dates) if d >= start)
    return [p for p in range(first-1,len(dates)-1) if dates[p+1] <= end and (p+1-first) % cadence == 0]

def gather_training_batch(cache,ts,ss,L=SEQ):
    out = np.empty((len(ts),L,14),dtype=np.float32)
    for k in range(len(ts)):
        out[k] = cache[:, int(ss[k]), int(ts[k])-L+1:int(ts[k])+1].T
    return out

def gather_stocks(cache,t,ids,L=SEQ):
    view = cache[:, :, t-L+1:t+1]
    arr = np.take(view, ids, axis=1)
    return np.ascontiguousarray(arr.transpose(1,2,0), dtype=np.float32)

def load_data(meta):
    cache = np.load(CACHE/'features_featuremajor_float16.npy', mmap_mode='r')
    valid = np.load(CACHE/'valid.npy')
    cand = np.load(CACHE/'candidate_mask.npy')
    fwd_rank = np.load(CACHE/'forward_rank.npy')
    market = np.load(CACHE/'market_features.npy')
    close = np.load(MAT/'close.npy').astype(np.float32)
    T,N = len(meta['source_dates']),len(meta['symbols'])
    assert cache.shape == (14,N,T) and valid.shape == (T,N) and cand.shape == (T,N)
    assert fwd_rank.shape == (T,N) and market.shape == (T,2) and close.shape == (T,N)
    return dict(cache=cache,valid=valid,cand=cand,fwd_rank=fwd_rank,market=market,close=close,T=T,N=N)

@torch.inference_mode()
def infer_positions(model,data,positions,device,batch_stocks=512):
    cache = data['cache']; valid = data['valid']; market = data['market']; close = data['close']
    out = np.full((8,len(positions),data['N']),np.nan,dtype=np.float32)
    model.eval()
    tickets = torch.tensor(BINS,device=device,dtype=torch.float32)
    for pi,t in enumerate(positions):
        idx = np.flatnonzero(valid[t])
        if len(idx) == 0: continue
        for lo in range(0,len(idx),batch_stocks):
            ids = idx[lo:lo+batch_stocks]
            x = gather_stocks(cache,t,ids)
            xt = torch.from_numpy(x).to(device)
            price = torch.from_numpy(close[t,ids].astype(np.float32)).to(device)
            base = torch.from_numpy(cache[11,ids,t].astype(np.float32)).to(device)
            br = torch.full((len(ids),),float(market[t,0]),dtype=torch.float32,device=device)
            trend = torch.full((len(ids),),float(market[t,1]),dtype=torch.float32,device=device)
            cond = make_cond(price,tickets,br,trend)
            with torch.autocast(device_type='cuda',dtype=torch.bfloat16):
                s = model(xt,cond,base)
            out[:,pi,ids] = s.detach().float().cpu().numpy()
    return out

def evaluate_scores(scores,positions,data,validation_forward,top_n=20):
    ic = np.full((8,len(positions)),np.nan,dtype=np.float64)
    top = np.full((8,len(positions)),np.nan,dtype=np.float64)
    uni = np.full(len(positions),np.nan,dtype=np.float64)
    fwd_rank = data['fwd_rank']; cand = data['cand']
    for pi,t in enumerate(positions):
        cidx = np.flatnonzero(cand[t])
        if len(cidx) < 5: continue
        y = fwd_rank[t,cidx].astype(np.float64); fwd = validation_forward[t,cidx].astype(np.float64)
        uni[pi] = fwd.mean()
        k = min(top_n,len(cidx))
        for b in range(8):
            sc = scores[b,pi,cidx].astype(np.float64)
            if not np.isfinite(sc).all(): continue
            rx = rankdata(sc)
            if rx.std() > 0 and y.std() > 0: ic[b,pi] = np.corrcoef(rx,y)[0,1]
            top[b,pi] = np.mean(fwd[np.argsort(-sc,kind='stable')[:k]])
    def mean(x): return float(np.nanmean(x)) if np.isfinite(x).any() else None
    top_ic = np.array([mean(ic[b]) if mean(ic[b]) is not None else np.nan for b in range(8)])
    top20_t = np.array([mean(top[b]) if mean(top[b]) is not None else np.nan for b in range(8)])
    uni_mean = mean(uni)
    excess_t = top20_t - uni_mean if uni_mean is not None else np.full(8,np.nan)
    return {
      'rank_ic_mean':mean(top_ic),'rank_ic_tickets':[float(x) for x in top_ic],
      'top20_mean_20d':mean(top20_t),'top20_tickets':[float(x) for x in top20_t],
      'universe_mean_20d':uni_mean,'top20_excess_20d':mean(excess_t),'top20_excess_tickets':[float(x) for x in excess_t],
      'n_signal_dates':len(positions),'top_n':top_n,
    }

def sample_epoch(train_pos,cand,seed,epoch,cap):
    rng = np.random.default_rng(int(seed)*1000003 + int(epoch))
    ts_list = []; ss_list = []
    for t in train_pos:
        idx = np.flatnonzero(cand[t])
        if len(idx) == 0: continue
        if len(idx) > cap: idx = rng.choice(idx,size=cap,replace=False)
        ts_list.extend([t]*len(idx)); ss_list.extend(idx.tolist())
    order = rng.permutation(len(ts_list))
    return np.asarray(ts_list,dtype=np.int32)[order],np.asarray(ss_list,dtype=np.int32)[order]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--members',default='0,1,2,3,4,5,6,7')
    ap.add_argument('--device',default='cuda:0')
    ap.add_argument('--output-root',default=str(TR/'runs'))
    ap.add_argument('--resume',action='store_true')
    ap.add_argument('--smoke',action='store_true')
    ap.add_argument('--max-epochs',type=int,default=None)
    ap.add_argument('--limit-train-batches',type=int,default=None)
    ap.add_argument('--limit-val-dates',type=int,default=None)
    ap.add_argument('--batch-size',type=int,default=None)
    args = ap.parse_args()
    if not torch.cuda.is_available(): raise RuntimeError('CUDA required')
    device = torch.device(args.device if args.device != 'auto' else 'cuda:0')
    torch.set_num_threads(4)
    torch.backends.cuda.matmul.allow_tf32 = True
    protocol_path = TR/'protocol.json'
    protocol = json.loads(protocol_path.read_text(encoding='utf-8'))
    protocol_sha = sha256(protocol_path)
    meta_path = CACHE/'meta.json'
    meta = json.loads(meta_path.read_text(encoding='utf-8'))
    assert sha256(meta_path) == protocol['source']['feature_meta_sha256'], 'feature meta sha mismatch'
    assert sha256(Path(meta['features_file'])) == protocol['source']['features_sha256'], 'features sha mismatch'
    assert protocol['architecture']['members_seeds'] == [20261230,20261231,20270101,20270102,20270103,20270104,20270105,20270106]
    if not args.smoke:
        assert args.max_epochs is None and args.limit_train_batches is None and args.limit_val_dates is None and args.batch_size is None, 'formal run must use preregistered settings'
    dates = [str(x) for x in meta['source_dates']]
    symbols = meta['symbols']
    train_pos = weekly_positions(dates,'20100104','20201231')
    val_pos = weekly_positions(dates,'20210104','20231229')
    trade_pos = trade_positions(dates)
    assert len(trade_pos) == 138 and dates[trade_pos[0]] == '20231229' and dates[trade_pos[-1]] == '20261103'
    print('SCHEDULE train',len(train_pos),dates[train_pos[0]],dates[train_pos[-1]],'val',len(val_pos),dates[val_pos[0]],dates[val_pos[-1]],'trade',len(trade_pos),dates[trade_pos[0]],dates[trade_pos[-1]],'protocol',protocol_sha,flush=True)
    data = load_data(meta)
    forward = np.load(meta['source_forward_file'])
    assert forward.shape == (data['T'],data['N'])
    # strict shape compatibility check against local legacy state_dict; old values are never loaded into a model
    backend = ROOT.parents[2] / 'backend'
    old_sd = torch.load(backend/'tfregime25a'/'weights'/'member0.pt',map_location='cpu',weights_only=True)
    fresh_sd = make_member(20261230).state_dict()
    assert list(old_sd.keys()) == list(fresh_sd.keys()), 'state_dict keys mismatch'
    for k in fresh_sd: assert tuple(old_sd[k].shape) == tuple(fresh_sd[k].shape), f'shape mismatch {k}'
    del old_sd, fresh_sd; gc.collect()
    print('ARCH_COMPAT_OK keys',len(make_member(20261230).state_dict()),'params',sum(p.numel() for p in make_member(20261230).parameters()),flush=True)

    members = [int(x) for x in args.members.split(',')]
    for m in members: assert 0 <= m < len(protocol['architecture']['members_seeds'])
    out_root = Path(args.output_root); out_root.mkdir(parents=True,exist_ok=True)
    seeds = protocol['architecture']['members_seeds']
    for member_index in members:
        seed = seeds[member_index]
        mdir = out_root/f'member_{member_index}'; mdir.mkdir(parents=True,exist_ok=True)
        metrics_path = mdir/'metrics.json'
        if (not args.smoke) and args.resume and metrics_path.exists():
            oldm = json.loads(metrics_path.read_text(encoding='utf-8'))
            if oldm.get('protocol_sha256') == protocol_sha and not oldm.get('smoke',False):
                print('SKIP_COMPLETE member',member_index,flush=True); continue
        print('MEMBER_START',member_index,'seed',seed,'device',device,flush=True)
        t_start = time.time()
        model = make_member(seed).to(device)
        optimizer = torch.optim.AdamW(model.parameters(),lr=3e-4,weight_decay=0.01)
        scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(optimizer,mode='max',factor=0.5,patience=2,min_lr=1e-5)
        best_path = mdir/'best.pt'; last_path = mdir/'last.pt'
        history = []; start_epoch = 0; best_ic = -1e30; best_epoch = -1; stop_best = -1e30; bad_epochs = 0
        if (not args.smoke) and args.resume and last_path.exists():
            st = torch.load(last_path,map_location=device,weights_only=False)
            if st.get('protocol_sha256') == protocol_sha and st.get('seed') == seed:
                model.load_state_dict(st['model']); optimizer.load_state_dict(st['optimizer']); scheduler.load_state_dict(st['scheduler'])
                history = st['history']; start_epoch = st['epoch']; best_ic = st['best_ic']; best_epoch = st['best_epoch']; stop_best = st['stop_best']; bad_epochs = st['bad_epochs']
                try:
                    torch.set_rng_state(st['cpu_rng']); torch.cuda.set_rng_state(st['cuda_rng'],device)
                except Exception as ex:
                    print('RNG_RESTORE_WARN',repr(ex),flush=True)
                print('RESUMED member',member_index,'next_epoch',start_epoch+1,'best',best_ic,'best_epoch',best_epoch,flush=True)
        max_epochs = args.max_epochs if args.smoke and args.max_epochs is not None else protocol['training']['max_epochs']
        batch_size = args.batch_size if args.smoke and args.batch_size is not None else protocol['training']['batch_size_samples']
        min_delta = float(protocol['training']['early_stopping'].split('min_delta=')[1].split(',')[0]) if False else 0.0003
        patience = 8
        cap = 256
        for epoch in range(start_epoch,max_epochs):
            torch.manual_seed(seed + epoch); torch.cuda.manual_seed_all(seed + epoch)
            model.train()
            ts_all,ss_all = sample_epoch(train_pos,data['cand'],seed,epoch,cap)
            n_batches = (len(ts_all)+batch_size-1)//batch_size
            if args.smoke and args.limit_train_batches is not None: n_batches = min(n_batches,args.limit_train_batches)
            optimizer.zero_grad(set_to_none=True)
            running = 0.0; ep_t0 = time.time()
            for bi in range(n_batches):
                sl = slice(bi*batch_size,min((bi+1)*batch_size,len(ts_all)))
                if sl.start >= len(ts_all): break
                ts = ts_all[sl]; ss = ss_all[sl]
                x = gather_training_batch(data['cache'],ts,ss)
                y = data['fwd_rank'][ts,ss]
                prices = data['close'][ts,ss]
                br = data['market'][ts,0]; trend = data['market'][ts,1]
                xt = torch.from_numpy(x).to(device,non_blocking=False)
                yt = torch.from_numpy(y.astype(np.float32)).to(device)
                pt = torch.from_numpy(prices.astype(np.float32)).to(device)
                brt = torch.from_numpy(br.astype(np.float32)).to(device)
                trt = torch.from_numpy(trend.astype(np.float32)).to(device)
                tickets = torch.tensor(BINS,device=device,dtype=torch.float32)
                cond = make_cond(pt,tickets,brt,trt)
                with torch.autocast(device_type='cuda',dtype=torch.bfloat16):
                    scores = model(xt,cond,pt*0.0 + xt[:,-1,11])
                loss = F.mse_loss(scores,yt.unsqueeze(0).expand_as(scores))
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(),1.0)
                optimizer.step(); optimizer.zero_grad(set_to_none=True)
                lv = float(loss.detach().cpu()); running += lv
                if args.smoke or ((bi+1) % 250 == 0):
                    print('TRAIN member',member_index,'epoch',epoch+1,'batch',bi+1,'/',n_batches,'loss',round(lv,6),'elapsed',round(time.time()-ep_t0,1),flush=True)
            train_loss = running/max(1,min(n_batches,len(ts_all)//batch_size+1))
            vp = val_pos[:args.limit_val_dates] if args.smoke and args.limit_val_dates is not None else val_pos
            tv0 = time.time()
            val_scores = infer_positions(model,data,vp,device)
            val_summary = evaluate_scores(val_scores,vp,data,forward)
            del val_scores; gc.collect()
            val_ic = val_summary['rank_ic_mean']
            if val_ic is None: raise RuntimeError('validation rank IC missing')
            scheduler.step(val_ic)
            lr = optimizer.param_groups[0]['lr']
            improved = val_ic > stop_best + min_delta
            if improved: stop_best = val_ic; bad_epochs = 0
            else: bad_epochs += 1
            is_best = val_ic > best_ic
            if is_best:
                best_ic = val_ic; best_epoch = epoch+1
                torch.save({k:v.detach().cpu() for k,v in model.state_dict().items()},best_path)
            entry = {'epoch':epoch+1,'train_loss':float(train_loss),'val_rank_ic':float(val_ic),'val':val_summary,'lr_after_step':float(lr),'train_seconds':round(time.time()-ep_t0,1),'validation_seconds':round(time.time()-tv0,1),'best_epoch':best_epoch,'best_val_rank_ic':float(best_ic),'bad_epochs':bad_epochs}
            history.append(entry)
            (mdir/'training_history.json').write_text(json.dumps(history,ensure_ascii=False,indent=2),encoding='utf-8')
            if not args.smoke:
                torch.save({'protocol_sha256':protocol_sha,'seed':seed,'epoch':epoch+1,'model':model.state_dict(),'optimizer':optimizer.state_dict(),'scheduler':scheduler.state_dict(),'history':history,'best_ic':best_ic,'best_epoch':best_epoch,'stop_best':stop_best,'bad_epochs':bad_epochs,'cpu_rng':torch.get_rng_state(),'cuda_rng':torch.cuda.get_rng_state(device).cpu()},last_path)
            print('EPOCH_END member',member_index,'epoch',epoch+1,'train_loss',round(float(train_loss),6),'val_rank_ic',round(float(val_ic),6),'top20ex',None if val_summary['top20_excess_20d'] is None else round(val_summary['top20_excess_20d'],6),'lr',lr,'train_sec',round(time.time()-ep_t0,1),'val_sec',round(time.time()-tv0,1),'best_epoch',best_epoch,'bad',bad_epochs,flush=True)
            if bad_epochs >= patience:
                print('EARLY_STOP member',member_index,'epoch',epoch+1,'best_epoch',best_epoch,'best_ic',best_ic,flush=True); break
        if not best_path.exists(): raise RuntimeError('best checkpoint missing')
        elapsed_train = round(time.time()-t_start,1)
        if args.smoke:
            smoke_info = {'smoke':True,'member_index':member_index,'protocol_sha256':protocol_sha,'best_epoch':best_epoch,'epochs_run':len(history),'best_val_rank_ic':float(best_ic),'batch_size':batch_size,'train_batches_limit':args.limit_train_batches,'val_dates_limit':args.limit_val_dates,'elapsed_seconds':elapsed_train,'history':history}
            (mdir/'smoke_metrics.json').write_text(json.dumps(smoke_info,ensure_ascii=False,indent=2),encoding='utf-8')
            print('SMOKE_DONE',member_index,'train_sec',elapsed_train,'best_epoch',best_epoch,'best_val_ic',best_ic,'elapsed',round(time.time()-t_start,1),flush=True); continue
        model.load_state_dict(torch.load(best_path,map_location='cpu',weights_only=True)); model.eval()
        pred_files = {}
        jobs = [('router_train',train_pos),('val_weekly',val_pos),('holdout_trade',trade_pos)]
        for name,pos in jobs:
            ti = time.time()
            scores = infer_positions(model,data,pos,device)
            path = mdir/f'pred_{name}.npz'
            np.savez(path,scores=scores,positions=np.asarray(pos,dtype=np.int32),dates=np.asarray([dates[i] for i in pos]))
            pred_files[name] = {'file':str(path),'sha256':sha256(path),'shape':list(scores.shape),'seconds':round(time.time()-ti,1)}
            print('PRED_SAVED member',member_index,name,scores.shape,'seconds',round(time.time()-ti,1),flush=True)
            del scores; gc.collect()
        best_entry = next(x for x in history if x['epoch'] == best_epoch)
        metrics = {'smoke':False,'member_index':member_index,'seed':seed,'protocol_sha256':protocol_sha,'feature_meta_sha256':sha256(meta_path),'features_sha256':protocol['source']['features_sha256'],'best_epoch':best_epoch,'epochs_run':len(history),'best_val_rank_ic':float(best_ic),'best_val_summary':best_entry['val'],'checkpoint_file':str(best_path),'checkpoint_sha256':sha256(best_path),'training_seconds':elapsed_train,'total_seconds':round(time.time()-t_start,1),'prediction_files':pred_files,'history_file':str(mdir/'training_history.json')}
        metrics_path.write_text(json.dumps(metrics,ensure_ascii=False,indent=2),encoding='utf-8')
        print('MEMBER_DONE',member_index,'best_epoch',best_epoch,'best_val_ic',round(float(best_ic),6),'total_sec',round(time.time()-t_start,1),flush=True)
    print('ALL_ASSIGNED_MEMBERS_DONE',members,flush=True)

if __name__ == '__main__':
    main()
