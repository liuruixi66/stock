"""Account simulations and a trained budget head, exclusively on local paper accounts."""
from copy import deepcopy
from datetime import date, datetime
from functools import lru_cache
import math
import sys
import numpy as np
import torch
from torch import nn
from prepare import CACHE, HERE, PANEL, sha, write, read, verify
from series import PH, SYMS, DATES, matrix, signals

sys.path.insert(0, str(HERE.parents[2] / 'backend'))
from paper_trading.tfregime_full_a_execution import apply_session
from paper_trading.tfregime_full_a_data import BINS, CHINA

COL = {s:i for i,s in enumerate(SYMS)}
ACTIONS = (.5,.7,.9)
FEATURES = ('log_nav','cash_ratio','new_flow','flow_20','days_since_flow','held_slots',
            'free_slots','unit_drawdown','largest_weight','log_per_slot','breadth','trend',
            'market_vol','dispersion')
PATHS = ((20000,'none'),(50000,'sparse'),(100000,'none'),(100000,'weekly'),
         (100000,'weekly'),(100000,'sparse'),(200000,'weekly'),(500000,'sparse'),
         (30000,'weekly'),(100000,'weekly'),(200000,'none'),(500000,'weekly'))


@lru_cache(None)
def stamp(day):
    return int(datetime.strptime(day,'%Y%m%d').replace(hour=9,minute=30,tzinfo=CHINA).timestamp()*1000)


@lru_cache(None)
def iso(day):
    return date.fromisoformat(day).isocalendar()[:2]


def historical():
    ext = {k:matrix(k) for k in ('open','high','low','close','pre_close','amount','adj_factor',
                                 'up_limit','down_limit','suspended')}
    for name,filename in [('pool','eligible'),('risk_excluded','risk_excluded')]:
        ext[name] = np.load(PANEL/'universe'/(filename+'.npy'), mmap_mode='r')
    ext['market'] = np.load(CACHE/'market_features.npy')
    ext['router_features'] = np.load(CACHE/'router_features.npy')
    ext['base_rank'] = np.load(CACHE/'base_rank.npy',mmap_mode='r')
    return ext


class Account:
    def __init__(self, initial=100000):
        self.state = dict(cash=initial*100,positions={},marks={},orders=[],next_order=1,realized_pnl=0)
        self.initial = initial
        self.units = initial
        self.peak = 1.
        self.flows = []
        self.week = None
        self.last = None

    def event(self, *args):
        pass

    def values(self):
        return [p['quantity']*self.state['marks'][k]['raw'] for k,p in self.state['positions'].items()]

    def cash(self):
        return self.state['cash']/100+self.state.get('tf_cash_residual',0.)

    def equity(self):
        return self.cash()+sum(self.values())

    def unit(self):
        return self.equity()/self.units

    def deposit(self, t, amount):
        if amount < 0 or not math.isfinite(amount):
            raise ValueError('invalid simulated flow')
        if amount > 0:
            self.units += amount/self.unit()
            self.state['cash'] += int(amount*100)
            self.flows.append((int(t),int(amount)))

    def fund(self, t, day, mode, rng):
        if self.week == iso(day):
            return
        self.week = iso(day)
        if mode == 'weekly':
            self.deposit(t,int(rng.integers(1000,5001)))
        elif mode == 'sparse' and rng.random() < .17:
            self.deposit(t,int(rng.integers(500,15001)))

    def context(self, t, market, router):
        nav = self.equity()
        values = self.values()
        gap = t-self.flows[-1][0] if self.flows else 60
        new = self.flows[-1][1] if gap==0 else 0
        recent = sum(v for d,v in self.flows if 0<=t-d<20)
        return np.array([math.log(nav/1e5),self.cash()/nav,new/nav,recent/nav,min(60,gap)/60,
                         len(values)/12,1-len(values)/12,self.unit()/self.peak-1,max(values,default=0)/nav,
                         math.log(nav/12/6000),*market,router[2]*100,router[3]*100], dtype=np.float32)

    def step(self, t, day, ext, eligible, scores=None, budget=None):
        if self.last and day <= self.last:
            raise ValueError('repeated or backwards session')
        result = apply_session(self,SYMS,COL,ext,t,stamp(day),eligible,scores,new_slot_budget=budget)
        self.state['orders'].clear()
        self.peak = max(self.peak,self.unit())
        self.last = day
        return result


def budget(account, action):
    # Existing holdings may exit. Never count their proceeds as cash here.
    free = 12-len(account.state['positions'])
    target = account.equity()/12
    if free:
        target = min(target,account.cash()/free)
    return float(target*action)


def ticket(amount):
    return min(range(8),key=lambda k: abs(BINS[k]-amount))


def affordable(scores, price, amount):
    cost = np.asarray(price,dtype=np.float64)*100*1.001
    ok = (cost>0) & (cost+np.maximum(5,cost*.00015)<=amount)
    return np.where(ok,scores,np.nan)


def utility(trades, ret, nav):
    # Matched new purchases held to the label horizon. Exit slippage and costs
    # are estimated, not a claim that a future limit-down sale could fill.
    pnl = 0.
    for buy in trades['buys']:
        r = float(ret[COL[buy['symbol']]])
        if not math.isfinite(r):
            return np.nan
        paid = buy['quantity']*buy['price']
        sale = paid/1.001*(1+r)*.999
        pnl += sale*.999-max(5,sale*.00015)-paid-max(5,paid*.00015)
    return (pnl-.5*max(0.,-pnl))/nav


def examples(split, ext):
    if split not in ('train','stop'):
        raise ValueError('capital fit must end before 2022')
    forward = np.load(PANEL/'r3/forward20_selected_full_a.npy',mmap_mode='r')
    weekly = signals(split)
    for year in sorted({DATES[i][:4] for i in weekly}):
        days = [int(i) for i in weekly if DATES[i].startswith(year)]
        for path,(initial,mode) in enumerate(PATHS):
            rng = np.random.default_rng(int(year)*100+path)
            acct = Account(initial)
            for t in range(days[0],days[-1]+1):
                acct.fund(t,DATES[t],mode,rng)
                eligible = ext['pool'][t]
                if t not in days:
                    acct.step(t+1,DATES[t+1],ext,eligible)
                    continue
                x = acct.context(t,ext['market'][t],ext['router_features'][t])
                scores = ext['base_rank'][t]
                arms, target = [], []
                for a in ACTIONS:
                    b = budget(acct,a)
                    replica = deepcopy(acct)
                    fills = replica.step(t+1,DATES[t+1],ext,eligible,
                                         affordable(scores,ext['close'][t],b),b)
                    target.append(utility(fills,forward[t],acct.equity()))
                    arms.append(replica)
                # Fixed exploration independent of realized utility.
                acct = arms[int(rng.integers(3))]
                if np.isfinite(target).all() and np.ptp(target)>1e-9:
                    yield x,target,t,path
        print('budget examples through',year,flush=True)


def net():
    return nn.Sequential(nn.Linear(14,32),nn.Tanh(),nn.Linear(32,3))


def fit():
    torch.set_num_threads(2)
    torch.manual_seed(20261230)
    ext = historical()
    sets = []
    for split in ('train','stop'):
        rows = list(examples(split,ext))
        x,y,t,p = map(np.asarray,zip(*rows))
        if not np.isfinite(x).all() or len(rows)<40:
            raise ValueError('insufficient valid funding examples')
        np.savez(HERE/f'capital_{split}.npz',x=x,utility=y,t=t,path=p)
        sets.append((torch.tensor(x),torch.tensor(y,dtype=torch.float32)))
    (x,y),(v,w) = sets
    mean,std = x.mean(0),x.std(0).clamp_min(.001)
    def scale(z):
        return ((z-mean)/std).clamp(-4,4)
    def targets(r):
        return ((r-r.mean(dim=1,keepdim=True))*100).clamp(-5,5)
    model = net()
    opt = torch.optim.AdamW(model.parameters(),lr=.003,weight_decay=.01)
    loss = nn.SmoothL1Loss(beta=.1)
    best, history = float('inf'), []
    for ep in range(1,101):
        for ids in torch.randperm(len(x)).split(128):
            opt.zero_grad()
            l = loss(model(scale(x[ids])),targets(y[ids]))
            l.backward()
            opt.step()
        with torch.no_grad():
            val = float(loss(model(scale(v)),targets(w)))
        history.append(val)
        if val < best-1e-6:
            checkpoint = deepcopy(model.state_dict())
            best, best_epoch = val,ep
        if ep-best_epoch>=12:
            break
    model.load_state_dict(checkpoint)
    with torch.no_grad():
        choices = model(scale(v)).argmax(1)
        gain = w[torch.arange(len(w)),choices]-w[:,2]
    ck = HERE/'capital.pt'
    torch.save(dict(model=checkpoint,mean=mean,std=std),ck)
    info = dict(protocol=PH,features=FEATURES,actions=ACTIONS,train_rows=len(x),stop_rows=len(v),
                epochs=len(history),best_epoch=best_epoch,loss=history,
                stop_action_counts=torch.bincount(choices,minlength=3).tolist(),
                stop_gain_vs_90=float(gain.mean()),sha256=sha(ck))
    write(HERE/'capital.json',info)
    print(info,flush=True)


class Policy:
    def __init__(self):
        info = read(HERE/'capital.json')
        if info['protocol']!=PH or info['features']!=list(FEATURES):
            raise ValueError('wrong capital model')
        verify(HERE/'capital.pt',info['sha256'])
        w = torch.load(HERE/'capital.pt',weights_only=True,map_location='cpu')
        self.model = net()
        self.model.load_state_dict(w['model'])
        self.model.eval()
        self.mean,self.std = w['mean'],w['std']

    @torch.inference_mode()
    def __call__(self, state):
        z = ((torch.tensor(state)-self.mean)/self.std).clamp(-4,4)
        scores = self.model(z)
        if not torch.isfinite(scores).all():
            raise ValueError('invalid policy scores')
        return ACTIONS[int(scores.argmax())]


if __name__ == '__main__':
    fit()
