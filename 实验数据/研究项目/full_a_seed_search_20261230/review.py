"""Nested scale comparison. A historical result never chooses a model."""
from collections import Counter
import math
import numpy as np
from scipy.stats import rankdata
from prepare import HERE, CACHE, PANEL, TR, read, verify, sha, write
from series import PH, CFG, SEEDS, RUNS, SYMS, DATES, row_ic, signals
from capital import Account, Policy, historical, ticket, budget, affordable

RESULTS = HERE/'results'
SIZES = CFG['sizes']
SPLITS = ('select','confirm','history')


def check_member(i, root=RUNS, smoke=False):
    path = root/f'{i:03d}'
    m = read(path/'complete.json')
    if (m['protocol'],m['index'],m['seed'],m['smoke'])!=(PH,i,SEEDS[i],smoke):
        raise ValueError('unverified member metadata')
    if set(m['hashes']) != {'best.pt','select.npy','confirm.npy','history.npy'}:
        raise ValueError('missing rank or checkpoint file')
    for name, checksum in m['hashes'].items():
        verify(path/name,checksum)
    return m


def router(x):
    r = read(TR/'ensemble/router.json')
    if r['protocol_sha256']!=CFG['baseline_protocol'] or r['train_last']>'20201231':
        raise ValueError('Unexpected router')
    z = np.clip((x-np.array(r['mean']))/np.array(r['scale']),-3,3)-np.array(r['center'])
    u = z@np.array(r['beta'])+np.array(r['intercept'])
    prob = np.exp((u-u.max(axis=-1,keepdims=True))/r['temperature'])
    return prob@np.array(r['grid_w']) / prob.sum(axis=-1)


def combine(total, n, base, w):
    valid = np.isfinite(base)
    if np.any((total>0)!=valid[None,:]) or not valid.any():
        raise ValueError('rank and panel masks disagree')
    avg = total[:,valid].astype(np.float64)/(2*n*valid.sum())-.5
    score = (1.-w)*base[None,valid]+w*avg
    out = np.full(total.shape,np.nan,dtype=np.float32)
    out[:,valid] = rankdata(score,axis=1)/valid.sum()-.5
    return out


def predict(total, n, ext, split):
    days = signals(split)
    weights = router(ext['router_features'][days])
    scores = np.stack([combine(total[j],n,ext['base_rank'][t],weights[j]) for j,t in enumerate(days)])
    return scores


def ic_series(scores, pos, fwd):
    vals = []
    for row,t in zip(scores,pos,strict=True):
        if t+21 >= len(DATES):
            continue
        mask = np.isfinite(row[0]) & np.isfinite(fwd[t])
        vals.append(float(row_ic(row[4:6,mask],fwd[t,mask]).mean()))
    return vals


def select(curves):
    keys = sorted(curves)
    if not keys or keys != SIZES[:len(keys)]:
        raise ValueError('compare only complete nested prefixes')
    matrix = np.array([curves[k] for k in keys],float)
    if matrix.ndim!=2 or matrix.shape[1]!=len(signals('select')) or not np.isfinite(matrix).all():
        raise ValueError('missing validation week')
    best = int(matrix.mean(1).argmax())
    delta = matrix[best]-matrix
    blocks = delta.reshape(len(keys),-1,5).mean(axis=2)
    se = blocks.std(axis=1,ddof=1)/math.sqrt(blocks.shape[1])
    ix = int(np.flatnonzero(delta.mean(1)<=se+1e-12)[0])
    return dict(chosen=keys[ix],highest_ic=keys[best],mean_ic=matrix.mean(1).tolist(),
                paired_block_se=se.tolist(),sizes=keys)


def decision(acct,t,ext,policy):
    state = acct.context(t,ext['market'][t],ext['router_features'][t])
    action = policy(state) if policy else .9
    b = budget(acct,action)
    return action,b,ticket(b)


def replay(scores,split,ext,policy=None,legacy=False,mode='weekly',seed=202612309):
    pos = signals(split)
    last = len(DATES)-1 if split=='history' else DATES.index(CFG[split][1])
    lookup = {int(t):j for j,t in enumerate(pos)}
    rng = np.random.default_rng(seed)
    acct = Account()
    trades = 0
    curve = [1.]
    actions, tickets = Counter(),Counter()
    for t in range(int(pos[0]),last):
        acct.fund(t,DATES[t],mode,rng)
        row,b = None,None
        if t in lookup:
            if legacy:
                row = scores[lookup[t],7]
            else:
                a,b,k = decision(acct,t,ext,policy)
                actions[str(a)] += 1
                tickets[str(k)] += 1
                row = affordable(scores[lookup[t],k],ext['close'][t],b)
        fills = acct.step(t+1,DATES[t+1],ext,ext['pool'][t],row,b)
        trades += len(fills['buys'])+len(fills['sells'])
        curve.append(acct.unit())
    c = np.asarray(curve)
    return dict(net_return=acct.unit()-1,drawdown=float((c/np.maximum.accumulate(c)-1).min()),
                trades=trades,actions=dict(actions),tickets=dict(tickets),
                deposits=sum(a for _,a in acct.flows),end_equity=acct.equity(),
                start=DATES[pos[0]+1],end=DATES[last])


def control(ext,policy):
    report = read(TR/'ensemble/ensemble_metrics.json')
    path = TR/'ensemble/predictions_holdout_trade.npz'
    verify(path,report['files_sha256'][path.name])
    with np.load(path) as data:
        if not np.array_equal(data['positions'],signals('history')):
            raise ValueError('different control calendar')
        raw = data['scores'].transpose(1,0,2)
    return dict(original=replay(raw,'history',ext,legacy=True),
                old_with_budget=replay(raw,'history',ext,policy),
                old_fixed90=replay(raw,'history',ext),
                original_no_flow=replay(raw,'history',ext,legacy=True,mode='none'))


def aggregate(sizes,root=RUNS,smoke=False,save=True):
    if save and (smoke or sizes!=SIZES[:len(sizes)]):
        raise ValueError('unsafe output')
    from paper_trading.tfregime_full_a_data import verify_manifest
    verify_manifest()
    RESULTS.mkdir(exist_ok=True)
    ext = historical()
    # Retain the replay window in process memory. The Windows scheduler may
    # otherwise evict the same low-priority mapped bars between every replay.
    first = int(signals('select')[0])
    for key, raw in list(ext.items()):
        if isinstance(raw,np.memmap):
            buf = np.empty_like(raw,subok=False)
            buf[first:] = raw[first:]
            ext[key] = buf
    policy = Policy()
    fwd = np.load(PANEL/'r3/forward20_selected_full_a.npy')
    totals = {key:np.zeros((len(signals(key)),8,len(SYMS)),np.uint32) for key in SPLITS}
    results = {}
    hashes = []
    for i in range(max(sizes)):
        m = check_member(i,root,smoke)
        hashes.append(m['hashes']['best.pt'])
        for key in SPLITS:
            arr = np.load(root/f'{i:03d}'/(key+'.npy'))
            if arr.shape!=totals[key].shape or arr.dtype!=np.uint16 or arr.max()>2*len(SYMS):
                raise ValueError('invalid member rank file')
            totals[key] += arr
        if i+1 not in sizes:
            continue
        file = RESULTS/f'scale_{i+1}.json'
        if save and file.exists():
            previous = read(file)
            if (previous['weights']!=hashes or previous['capital']!=sha(HERE/'capital.pt')
                    or previous['protocol']!=PH):
                raise ValueError('earlier scale inputs changed')
            results[i+1] = previous
            continue
        print('evaluating scale',i+1,flush=True)
        result = dict(n=i+1,protocol=PH,weights=hashes.copy(),capital=sha(HERE/'capital.pt'))
        for split in SPLITS:
            scores = predict(totals[split],i+1,ext,split)
            ic = ic_series(scores,signals(split),fwd)
            result[split] = dict(daily_ic=ic,ic=float(np.mean(ic)),
                                 dynamic=replay(scores,split,ext,policy),
                                 fixed90=replay(scores,split,ext))
            if split=='history':
                result[split]['no_flow'] = replay(scores,split,ext,policy,mode='none')
                result[split]['sparse'] = replay(scores,split,ext,policy,mode='sparse')
                result[split]['weekly_extra'] = [replay(scores,split,ext,policy,seed=seed)
                                                 for seed in range(1810,1813)]
            del scores
        results[i+1] = result
        if save:
            write(RESULTS/f'scale_{i+1}.json',result)
        print('reviewed',i+1,result['select']['ic'],flush=True)
    return results
