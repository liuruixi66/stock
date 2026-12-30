"""Read-only inference check against the last historical GPU signal. No ledger writes."""
import numpy as np
import torch
from prepare import CACHE, HERE, read, write
from series import signals, RUNS, matrix, DATES
from review import RESULTS, combine, router
from shadow import score


def run(n=16):
    torch.set_num_threads(4)
    day = int(signals('history')[-1])
    feats = np.load(CACHE/'features_featuremajor_float16.npy',mmap_mode='r')
    panel = {'features':feats[:,:,day-119:day+1],
             'close_raw':matrix('close')[day-119:day+1]}
    for name,source in [('valid','valid'),('base_rank','base_rank'),('market','market_features'),
                        ('router_features','router_features')]:
        panel[name] = np.load(CACHE/(source+'.npy'),mmap_mode='r')[day-119:day+1]
    selection = read(RESULTS/f'scale_{n}.json')
    selection['chosen'] = n
    raw = np.stack([np.load(RUNS/f'{k:03d}/history.npy',mmap_mode='r')[-1] for k in range(n)])
    reference = combine(raw.sum(0,dtype=np.uint32),n,panel['base_rank'][-1],router(panel['router_features'][-1]))
    given,weight,dev = score(selection,panel,119)
    ok = np.isfinite(reference[0])
    np.testing.assert_array_equal(np.isfinite(reference),np.isfinite(given))
    ic,overlap = [],[]
    for old,new in zip(reference,given,strict=True):
        ic.append(float(np.corrcoef(old[ok],new[ok])[0,1]))
        overlap.append(len(set(np.argsort(-old[ok])[:12])&set(np.argsort(-new[ok])[:12])))
    results = dict(date=DATES[day],members=n,valid=int(ok.sum()),weight=weight,device=dev,
                   correlations=ic,overlap12=overlap,max_difference=float(np.nanmax(abs(given-reference))))
    print(results)
    if min(ic)<.999 or min(overlap)<10:
        raise ValueError('offline and forward ranks diverged')
    write(RESULTS/f'parity_{n}.json',results)
    return results


if __name__=='__main__':
    run()
