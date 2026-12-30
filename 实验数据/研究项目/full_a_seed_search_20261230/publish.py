"""Only release a complete nested prefix to a separate forward simulator."""
import msvcrt
from datetime import datetime, timedelta
import time
import numpy as np
from prepare import HERE, read, write, sha
from series import RUNS, PH, SEEDS, CUTOFF, check_inputs
from review import RESULTS, SIZES, aggregate, control, select
from capital import historical, Policy, CHINA
from shadow import LOCK, STATE, baseline, data

STATUS = HERE/'status.json'


def progress():
    completed = {}
    for path in RUNS.glob('*/complete.json'):
        m = read(path)
        i = int(path.parent.name)
        if m['protocol']!=PH or m['smoke'] or m['index']!=i or m['seed']!=SEEDS[i]:
            raise ValueError('invalid member status')
        completed[i] = m
    sizes = [k for k in SIZES if all(i in completed for i in range(k))]
    return completed,sizes


def summary(completed,results,selection):
    eta = []
    now = datetime.now(CHINA)
    for gpu in (0,1):
        elapsed = [m['seconds'] for m in completed.values() if m['gpu']==gpu]
        if elapsed:
            eta.append((128-len(elapsed))*float(np.mean(elapsed)))
    rows = []
    for k in SIZES:
        if k not in results:
            continue
        r = results[k]
        if r['protocol']!=PH or r['n']!=k or r['capital']!=sha(HERE/'capital.pt'):
            raise ValueError('stale result')
        a,b = r['history']['dynamic'],r['history']['fixed90']
        rows.append(dict(size=k,selection=r['select']['ic'],confirmation=r['confirm']['ic'],
                         net=a['net_return'],drawdown=a['drawdown'],fixed=b['net_return'],
                         fixed_drawdown=b['drawdown'],trades=a['trades']))
    state = read(STATE) if STATE.exists() else None
    forward = None
    if state:
        p = state['pending']
        forward = dict(day=state['through'],nav=state['nav'],equity=state['equity'],
                       held=len(state['account']['state']['positions']),ready=p['rebalance'],
                       budget=p.get('budget'),action=p.get('action'),candidates=p.get('candidates'))
    m = read(HERE/'capital.json')
    out = dict(updated=now.strftime('%Y-%m-%d %H:%M:%S'),done=len(completed),target=256,
               eta=(now+timedelta(seconds=max(eta))).strftime('%m-%d %H:%M') if len(eta)==2 and
               len(completed)<256 and not selection else None,trained_states=m['train_rows'],
               sizes=SIZES,rows=rows,chosen=selection.get('chosen') if selection else None,
               shadow=forward,protocol=PH)
    write(STATUS,out)
    from report import render
    render(out,results,selection)
    return out


def main():
    with open(HERE/'publish.lock','a+b') as lock:
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except PermissionError:
            print('Review already running')
            return
        review_completed()


def review_completed():
    done,sizes = progress()
    results = {k:read(RESULTS/f'scale_{k}.json') for k in sizes if (RESULTS/f'scale_{k}.json').exists()}
    chosen = read(LOCK) if LOCK.exists() else None
    summary(done,results,chosen)
    if not sizes or chosen:
        return
    if len(results)!=len(sizes):
        check_inputs()
        results = aggregate(sizes)
        if not (RESULTS/'control.json').exists():
            write(RESULTS/'control.json',control(historical(),Policy()))
    if len(done)==256 or time.time()>=CUTOFF:
        # Deliberately pass only the 2022 curves to the selector.
        decision = select({k:r['select']['daily_ic'] for k,r in results.items()})
        r = results[decision['chosen']]
        if r['weights']!=[done[i]['hashes']['best.pt'] for i in range(r['n'])]:
            raise ValueError('member list changed')
        data.verify_manifest()
        from parity import run as parity
        agreement = parity(r['n'])
        chosen = dict(**decision,weights=r['weights'],capital=r['capital'],manifest=sha(data.MANIFEST),
                      protocol=PH,all_scales=len(done)==256,parity=agreement,
                      locked=datetime.now(CHINA).isoformat())
        write(LOCK,chosen)
    print(summary(done,results,chosen))


if __name__ == '__main__':
    main()
