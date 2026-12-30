"""Isolated daily shadow. Read-only v2 funding and prices, no broker interface."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3
from types import SimpleNamespace
import numpy as np
import torch
from scipy.stats import rankdata
from prepare import HERE, TR, sha, read, verify, write
from series import PH, RUNS, SYMS, CFG
from capital import Account, Policy, stamp, affordable, CHINA, BINS
from review import combine, router, decision
from paper_trading import tfregime_full_a_data as data
from paper_trading.run_tfregime25a_full_a_paper import DB, FullAWorker, milliseconds
import train_tfregime_full_a as core

LOCK = HERE/'selected.json'
STATE = HERE/'shadow.json'


def baseline():
    with closing(sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        state = json.loads(db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
    if state['tf_full_a']['version']!=2 or state['settings']['model']['initial_cash_cents']!=10000000:
        raise ValueError('unrecognized control')
    return state


@torch.inference_mode()
def score(selection, panel, i, device=None):
    device = torch.device(device or ('cuda:0' if torch.cuda.is_available() else 'cpu'))
    valid = panel['valid'][i]
    ids = np.flatnonzero(valid)
    if not ids.size:
        raise ValueError('empty screen')
    with np.load(data.SEED_FILE,allow_pickle=False) as z:
        tail = z['frozen_tail_features']
    history = np.concatenate([tail, panel['features'][:,:,:i+1]],axis=2)[:,:,-120:]
    x = torch.tensor(history[:,ids,:].transpose(1,2,0).copy(),dtype=torch.float32,device=device)
    prices = torch.tensor(panel['close_raw'][i,ids],dtype=torch.float32,device=device)
    market = torch.tensor(panel['market'][i],dtype=torch.float32,device=device)
    bins = torch.tensor(BINS,dtype=torch.float32,device=device)
    cond = core.make_cond(prices,bins,market[0].expand(len(ids)),market[1].expand(len(ids)))
    model = core.Member().to(device).eval()
    n = selection['chosen']
    if n != len(selection['weights']):
        raise ValueError('incomplete model set')
    total = np.zeros((8,len(SYMS)),np.uint32)
    for j,checksum in enumerate(selection['weights']):
        path = RUNS/f'{j:03d}'/'best.pt'
        verify(path,checksum)
        model.load_state_dict(torch.load(path,map_location='cpu',weights_only=True),strict=True)
        with torch.autocast('cuda',dtype=torch.bfloat16,enabled=device.type=='cuda'):
            raw = torch.cat([model(x[k:k+1024],cond[:,k:k+1024],x[k:k+1024,-1,11])
                             for k in range(0,len(ids),1024)],1).cpu().numpy()
        if not np.isfinite(raw).all():
            raise ValueError('nonfinite forecasts')
        total[:,ids] += (2*rankdata(raw,axis=1)).astype(np.uint32)
    w = router(panel['router_features'][i])
    return combine(total,n,panel['base_rank'][i],w),float(w),str(device)


def fresh(state, now):
    status = state.get('tick_status',{})
    day = status.get('data_through')
    return (status.get('live') and day and not status.get('verification_pending')
            and 0 <= now-status['updated_at'] < 180000
            and (day==datetime.fromtimestamp(now/1000,CHINA).strftime('%Y%m%d')
                 or now<stamp(datetime.fromtimestamp(now/1000,CHINA).strftime('%Y%m%d'))))


def settles(pending, prior, day):
    return bool(pending and pending['day']==prior and 0<pending['ready_at']<stamp(day))


def main():
    if not LOCK.exists():
        print('waiting for selection')
        return
    torch.set_num_threads(4)
    selection = read(LOCK)
    verify(data.MANIFEST,selection['manifest'])
    verify(HERE/'capital.pt',selection['capital'])
    if selection['protocol']!=PH or selection['chosen'] not in CFG['sizes']:
        raise ValueError('invalid selection')
    control = baseline()
    now = milliseconds()
    if not fresh(control,now):
        print('waiting for verified closing bars')
        return
    day = control['tick_status']['data_through']
    old = read(STATE) if STATE.exists() else None
    if old and old['lock']!=sha(LOCK):
        raise ValueError('selection changed')
    if old and old['through']==day:
        return
    data.verify_manifest()
    worker = FullAWorker(SimpleNamespace(),None,funding_enabled=False)
    dates,ext,panel = worker.refresh_market(now)
    if dates[-1]!=day or worker.symbols!=SYMS or day<'20261230':
        raise ValueError('data or universe disagreement')
    account = Account()
    idx = len(dates)-1
    record = dict(lock=sha(LOCK),through=day,steps=[],next_index=idx,credited=[],pending=None)
    if old:
        record = old
        account.__dict__.update(old['account'])
        previous = dates.index(old['through'])
        if idx != previous+1:
            raise ValueError('session gap, no retroactive orders')
        pending = old['pending']
        if not settles(pending,dates[previous],day):
            raise ValueError('no pre-open decision, no retroactive orders')
        with np.load(HERE/pending['file'],allow_pickle=False) as z:
            verify(HERE/pending['file'],pending['sha256'])
            eligible = z['eligible']
            row = z['scores'] if pending['rebalance'] else None
        fills = account.step(idx,day,ext,eligible,row,pending['budget'])
        record['steps'].append(dict(day=day,nav=account.unit(),equity=account.equity(),
                                    signal=pending,fills=fills))
        if pending['rebalance']:
            record['next_index'] = previous+5
    if [e['week'] for e in control['tf_deposits'][:len(record['credited'])]] != record['credited']:
        raise ValueError('weekly deposit history changed')
    for e in control['tf_deposits'][len(record['credited']):]:
        if e['timestamp']>now or not 100000<=e['amount_cents']<=500000 or e['amount_cents']%100:
            raise ValueError('invalid deposit')
        account.deposit(idx,e['amount_cents']//100)
        record['credited'].append(e['week'])
    eligible = ext['pool'][idx]&~ext['name_risk']
    pending = dict(day=day,rebalance=idx>=record['next_index'],budget=None)
    scores = np.full(len(SYMS),np.nan,np.float32)
    if pending['rebalance']:
        a,b,k = decision(account,idx,panel,Policy())
        matrix,w,device = score(selection,panel,idx)
        scores = affordable(matrix[k],ext['close'][idx],b)
        scores[~eligible] = np.nan
        ids = np.flatnonzero(np.isfinite(scores))
        ordered = ids[np.argsort(-scores[ids],kind='stable')]
        pending.update(action=a,budget=b,ticket=BINS[k],weight=w,device=device,
                       candidates=len(ids),leaders=[SYMS[j] for j in ordered[:12]])
    ready = milliseconds()
    if not fresh(baseline(),ready):
        raise ValueError('data status changed during calculation')
    today = datetime.fromtimestamp(ready/1000,CHINA).strftime('%Y%m%d')
    if today!=day and ready>=stamp(today):
        raise ValueError('opening missed')
    path = HERE/f'shadow_{day}.npz'
    np.savez(path,eligible=eligible,scores=scores)
    pending.update(file=path.name,sha256=sha(path),ready_at=ready)
    record.update(account=account.__dict__,pending=pending,through=day,equity=account.equity(),nav=account.unit())
    write(STATE,record)
    print('shadow prepared',day,selection['chosen'],pending.get('candidates'))


if __name__ == '__main__':
    main()
