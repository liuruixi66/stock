"""Verify the v2 decision and rehearse live candidate inference without committing a decision."""
from datetime import datetime
from types import SimpleNamespace
import numpy as np
from prepare import HERE, read, write
from series import SYMS
from capital import Account, Policy, affordable, CHINA, stamp
from review import RESULTS, decision
from shadow import baseline, data, score, FullAWorker, milliseconds, fresh
from paper_trading.run_tfregime25a_full_a_paper import load_signal_artifact, unpack_mask


def check(n=16):
    state = baseline()
    now = milliseconds()
    day = '20261230'
    meta = state['tf_full_a']
    ctl = meta['pending_signal']
    if not fresh(state,now) or not ctl or ctl['signal_day']!=day:
        print('waiting for v2 verified signal',state['tick_status']['label'])
        return False
    data.verify_manifest()
    frozen = load_signal_artifact(ctl)
    if not 0 < ctl['generated_at'] < stamp('20261231') or meta['processed_through']!=day:
        raise ValueError('incorrect trade date')
    if state['positions'] or state['orders'] or not np.isfinite(frozen['scores']).any():
        raise ValueError('unexpected initial positions or scores')
    dates,ext,panel = FullAWorker(SimpleNamespace(),None).refresh_market(now)
    idx = len(dates)-1
    eligible = ext['pool'][idx]&~ext['name_risk']
    assert dates[-1]==day
    np.testing.assert_array_equal(eligible,unpack_mask(meta['decision']['pool'],len(SYMS)))
    np.testing.assert_array_equal(frozen['valid'],eligible & panel['valid'][idx])
    account = Account()
    for e in state['tf_deposits']:
        account.deposit(idx,e['amount_cents']//100)
    assert account.state['cash']==state['cash']
    sel = read(RESULTS/f'scale_{n}.json')
    sel['chosen'] = n
    action,b,k = decision(account,idx,panel,Policy())
    all_scores,w,dev = score(sel,panel,idx)
    row = affordable(all_scores[k],ext['close'][idx],b)
    count = int((np.isfinite(row)&eligible).sum())
    if not count or not np.isclose(w,ctl['router_weight'],atol=1e-6):
        raise ValueError('invalid candidate panel or route mismatch')
    evidence = dict(signal_day=day,v2_validated=True,v2_scores=int(frozen['valid'].sum()),
                    frozen_time=datetime.fromtimestamp(ctl['generated_at']/1000,CHINA).isoformat(),
                    capital=account.equity(),preview_scale=n,preview_candidates=count,device=dev,
                    preview_committed=False)
    print(evidence)
    write(RESULTS/f'readiness_{day}.json',evidence)
    return True


if __name__=='__main__':
    check()
