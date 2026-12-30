"""One worker per GPU. Interrupted members restart from their original seed."""
import argparse
import os
import time
from datetime import datetime
import numpy as np
import torch
from scipy.stats import rankdata
from prepare import CACHE, HERE, PANEL, read, write, sha, verify
from series import (CFG, SEEDS, PH, CUTOFF, RUNS, SYMS, budget_target, check_inputs,
                    matrix, row_ic, signals)
import train_tfregime_full_a as core

SPLITS = ('select', 'confirm', 'history')


class Panel:
    def __init__(self, device):
        self.device = device
        self.valid = np.load(CACHE/'valid.npy')
        self.cand = np.load(CACHE/'candidate_mask.npy')
        self.forward = np.load(PANEL/'r3/forward20_selected_full_a.npy', mmap_mode='r')
        self.train = signals('train')
        self.bins = torch.tensor(core.BINS, device=device, dtype=torch.float32)
        self.market = torch.tensor(np.load(CACHE/'market_features.npy'), device=device)
        prices = matrix('close')
        self.prices = torch.tensor(np.array(prices, dtype=np.float32), device=device)
        features = np.load(CACHE/'features_featuremajor_float16.npy', mmap_mode='r')
        self.x = torch.empty((*self.valid.shape, 14), dtype=torch.float16, device=device)
        for start in range(0, len(self.valid), 256):
            sl = slice(start, start+256)
            self.x[sl].copy_(torch.from_numpy(np.ascontiguousarray(features[:,:,sl].transpose(2,1,0))))
        self.lags = torch.arange(-119,1,device=device)
        self.y = torch.zeros((len(self.train),len(SYMS),8), device=device)
        self.lookup = torch.full((len(self.valid),),-1,dtype=torch.long,device=device)
        for n,t in enumerate(self.train):
            ids = np.flatnonzero(self.cand[t])
            if not ids.size:
                continue
            target = budget_target(prices[t,ids], self.forward[t,ids], core.BINS)
            self.lookup[int(t)] = n
            self.y[n,torch.as_tensor(ids,device=device)] = torch.as_tensor(target.T,device=device)
        self.eval_sets = {}
        for key in ('stop',)+SPLITS:
            pos = signals(key)
            mask = self.cand[pos] if key == 'stop' else self.valid[pos]
            ix, jx = np.nonzero(mask)
            self.eval_sets[key] = (pos, mask, torch.as_tensor(pos[ix], device=device).long(),
                                   torch.as_tensor(jx, device=device), mask.sum(axis=1).cumsum())

    def score(self, model, t, s):
        x = self.x[t[:,None]+self.lags, s[:,None]].float()
        market = self.market[t]
        cond = core.make_cond(self.prices[t,s], self.bins, market[:,0], market[:,1])
        with torch.autocast(device_type='cuda',dtype=torch.bfloat16):
            return model(x, cond, x[:,-1,11])

    @torch.inference_mode()
    def evaluate(self, model, key, dest=None):
        model.eval()
        pos, mask, t, s, ends = self.eval_sets[key]
        values = torch.cat([self.score(model,t[i:i+1024],s[i:i+1024])
                            for i in range(0,len(t),1024)], dim=1).cpu().numpy()
        if not np.isfinite(values).all():
            raise ValueError('nonfinite scores')
        out = [] if key == 'stop' else np.zeros((len(pos),8,len(SYMS)),np.uint16)
        start = 0
        for i,end in enumerate(ends):
            v = values[:,start:end]
            if key == 'stop':
                out.append(row_ic(v,self.forward[pos[i],mask[i]]))
            else:
                # Average ties represented exactly by twice the rank. Missing = 0.
                out[i][:,mask[i]] = (rankdata(v,axis=1)*2).astype(np.uint16)
            start = end
        if key == 'stop':
            return float(np.mean(out))
        np.save(dest/(key+'.npy'),out)


def train_one(panel, index, folder, smoke=False):
    seed = SEEDS[index]
    device = panel.device
    model = core.make_member(seed).to(device)
    opt = torch.optim.AdamW(model.parameters(),lr=.0003,weight_decay=.01)
    sched = torch.optim.lr_scheduler.ReduceLROnPlateau(opt,mode='max',factor=.5,patience=2,min_lr=1e-5)
    best, floor, stale, history = -np.inf, -np.inf, 0, []
    tic = time.monotonic()
    best_file = folder/'best.pt'
    for epoch in range(1 if smoke else 40):
        torch.manual_seed(seed+epoch)
        model.train()
        ts, ss = core.sample_epoch(panel.train,panel.cand,seed,epoch,256)
        ts = torch.as_tensor(ts,device=device).long()
        ss = torch.as_tensor(ss,device=device).long()
        loss_total = torch.zeros((),device=device)
        for j,start in enumerate(range(0, len(ts) if not smoke else 1024,512)):
            t,s = ts[start:start+512],ss[start:start+512]
            opt.zero_grad(set_to_none=True)
            y = panel.y[panel.lookup[t],s].T
            loss = torch.nn.functional.mse_loss(panel.score(model,t,s),y)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),1.,error_if_nonfinite=True)
            opt.step()
            loss_total += loss.detach()
        val = panel.evaluate(model,'stop')
        sched.step(val)
        if val > floor + .0003:
            floor, stale = val, 0
        else:
            stale += 1
        if val > best:
            best, best_epoch = val, epoch+1
            torch.save(model.state_dict(),best_file)
        elapsed = round(time.monotonic()-tic,2)
        history.append(dict(epoch=epoch+1,ic=val,loss=float(loss_total)/(j+1),seconds=elapsed))
        write(folder/'progress.json',dict(seed=seed,index=index,history=history))
        print(datetime.now().isoformat(timespec='seconds'), index, epoch+1, round(val,6), elapsed,flush=True)
        if stale >= 8:
            break
    model.load_state_dict(torch.load(best_file,map_location=device,weights_only=True))
    for key in SPLITS:
        panel.evaluate(model,key,folder)
    files = {p.name:sha(p) for p in [best_file]+[folder/(k+'.npy') for k in SPLITS]}
    metric = dict(index=index,seed=seed,protocol=PH,smoke=smoke,best_epoch=best_epoch,best_ic=best,
                  seconds=round(time.monotonic()-tic,2),history=history,hashes=files,
                  gpu=int(device.index),peak_mb=int(torch.cuda.max_memory_allocated()/2**20))
    write(folder/'complete.json',metric)
    print('DONE',index,seed,metric['seconds'],metric['peak_mb'],flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('gpu',type=int,choices=(0,1))
    ap.add_argument('--smoke',action='store_true')
    args = ap.parse_args()
    if time.time() >= CUTOFF and not args.smoke:
        return
    import msvcrt
    with open(HERE/f'gpu{args.gpu}.lock','a+b') as lock:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        worker(args)


def worker(args):
    check_inputs()
    torch.set_num_threads(2)
    device = torch.device('cuda',args.gpu)
    torch.cuda.set_device(device)
    torch.backends.cuda.matmul.allow_tf32 = True
    root = HERE/'smoke' if args.smoke else RUNS
    panel = None
    for i in range(args.gpu,2 if args.smoke else len(SEEDS),2):
        folder = root/f'{i:03d}'
        folder.mkdir(parents=True,exist_ok=True)
        done = folder/'complete.json'
        if not args.smoke and done.exists():
            m = read(done)
            if (m['protocol'],m['index'],m['seed'],m['smoke']) != (PH,i,SEEDS[i],False):
                raise ValueError('different run in output directory')
            for name,value in m['hashes'].items():
                verify(folder/name,value)
            continue
        if not args.smoke and time.time() >= CUTOFF:
            break
        if panel is None:
            panel = Panel(device)
        print('START',datetime.now().isoformat(),i,SEEDS[i],flush=True)
        train_one(panel,i,folder,args.smoke)


if __name__ == '__main__':
    main()
