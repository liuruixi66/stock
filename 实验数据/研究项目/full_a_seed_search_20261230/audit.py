"""Validate v2 assets, quantify rank diversity, and contrast matched funded paths."""
import numpy as np
from scipy.stats import rankdata
from prepare import HERE, TR, read, verify, write
from series import RUNS, signals, CFG
from review import RESULTS, check_member, predict, replay
from capital import historical, Policy, Account, budget
from paper_trading.tfregime_full_a_data import verify_manifest


def diversity(values):
    corrs = []
    overlap = []
    ix = np.triu_indices(len(values),1)
    for j in range(values.shape[1]):
        row = values[:,j]
        if not np.array_equal(np.isfinite(row),np.broadcast_to(np.isfinite(row[0]),row.shape)):
            raise ValueError('different universes')
        row = row[:,np.isfinite(row[0])]
        ranks = rankdata(row,axis=1)
        corrs.extend(np.corrcoef(ranks)[ix].tolist())
        top = [set(np.argsort(-r,kind='stable')[:12]) for r in ranks]
        overlap.extend(len(top[i]&top[k]) for i,k in zip(*ix))
    return dict(mean_spearman=float(np.mean(corrs)),top12_mean_common=float(np.mean(overlap)))


def run():
    v2 = verify_manifest()
    proto = read(TR/'protocol.json')
    old = []
    new = []
    accum = None
    for i,seed in enumerate(proto['architecture']['members_seeds']):
        member = TR/'runs'/f'member_{i}'
        m = read(member/'metrics.json')
        if (m['seed']!=seed or m['protocol_sha256']!=CFG['baseline_protocol'] or
            m['checkpoint_sha256']!=v2['files'][f'member_{i}']['sha256']):
            raise ValueError('v2 training record changed')
        path = member/'pred_holdout_trade.npz'
        verify(path,m['prediction_files']['holdout_trade']['sha256'])
        with np.load(path) as z:
            np.testing.assert_equal(z['positions'],signals('history'))
            old.append(z['scores'][4])
        check_member(i)
        a = np.load(RUNS/f'{i:03d}/history.npy')
        new.append(np.where(a[:,4]>0,a[:,4],np.nan))
        if accum is None:
            accum = a.astype(np.uint32)
        else:
            accum += a
    ext = historical()
    scores = predict(accum,8,ext,'history')
    comparisons = []
    policy = Policy()
    for seed in (202612309,1810,1811,1812):
        fixed = replay(scores,'history',ext,seed=seed)
        dynamic = replay(scores,'history',ext,policy,seed=seed)
        if fixed['deposits']!=dynamic['deposits']:
            raise ValueError('different contribution paths')
        comparisons.append(dict(seed=seed,flow=dynamic['deposits'],
                                fixed=fixed['net_return'],dynamic=dynamic['net_return'],
                                dd_fixed=fixed['drawdown'],dd_dynamic=dynamic['drawdown']))
    info = dict(v2_seeds=proto['architecture']['members_seeds'],signals=len(old[0]),ticket=6000,
                v2=diversity(np.array(old)),new8=diversity(np.array(new)),weekly_comparisons=comparisons)
    write(RESULTS/'audit.json',info)
    print(info)


if __name__ == '__main__':
    run()
