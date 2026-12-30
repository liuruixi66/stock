import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
import numpy as np
from scipy.stats import spearmanr
from capital import Account, Policy, ACTIONS, budget, stamp, ticket, affordable, historical
from prepare import HERE, read, sha, write
from series import row_ic, check_inputs, signals, SEEDS, budget_target, PH, SYMS
from review import select, control, combine, SIZES
import shadow


class StudyTests(unittest.TestCase):
    def test_mature_splits(self):
        check_inputs()
        self.assertEqual(len(set(SEEDS)),256)
        for k, n in zip(('train','stop','select','confirm','history'),(531,45,45,44,138)):
            self.assertEqual(len(signals(k)),n)

    def test_rank_ties_and_invalid(self):
        x = [[3.,3,1,2],[4,3,2,1]]
        y = [1.,1.,2.,3.]
        np.testing.assert_allclose(row_ic(x,y), [spearmanr(row,y).statistic for row in x])
        for bad in ([1]*4,[1.,np.inf,2,3],[1,2,np.nan,4]):
            with self.assertRaises(ValueError):
                row_ic([bad],y)
            with self.assertRaises(ValueError):
                row_ic(x,bad)

    def test_utility_lot_changes_label(self):
        target = budget_target([10.,50.,3.],[.02,.2,.05],[1500,12000])
        self.assertNotEqual(target[0,1],target[1,1])
        np.testing.assert_array_equal(np.isfinite(affordable([1.,2.],[10.,30.],1500)),[True,False])

    def test_deposits_and_assets(self):
        a = Account()
        a.state['cash'] = 8000000
        nav = a.unit()
        rng = np.random.default_rng(8)
        a.fund(2,'20261228','weekly',rng)
        a.fund(3,'20261229','weekly',rng)
        self.assertEqual(len(a.flows),1)
        self.assertAlmostEqual(nav,a.unit())
        self.assertAlmostEqual(budget(a,.9),a.equity()*.9/12)
        self.assertEqual(ticket(7500),4)
        state = a.context(3,[0,0],[0,0,.02,.03])
        self.assertEqual(len(state),14)
        self.assertGreater(state[3],0)
        self.assertAlmostEqual(state[7],-.2,places=6)
        self.assertIn(Policy()(state),ACTIONS)

    def test_selector(self):
        x = np.arange(45,dtype=float)/100
        self.assertEqual(select({k:x for k in SIZES})['chosen'],8)
        self.assertEqual(select({k:x+i*.01 for i,k in enumerate(SIZES)})['chosen'],256)
        with self.assertRaises(ValueError):
            select({16:x})
        with self.assertRaises(ValueError):
            select({8:x[:-1]})

    def test_uint32_nested_aggregation_and_ties(self):
        row = np.array([[1,11759,11759,0]],dtype=np.uint32)
        # artificially large valid ranks are also safe at 256 members
        out = combine(256*row,256,np.array([.1,.2,.2,np.nan]),.7)
        self.assertEqual(out[0,1],out[0,2])
        self.assertGreater(out[0,1],out[0,0])
        self.assertTrue(np.isnan(out[0,3]))

    def test_frozen_replay(self):
        result = control(historical(),Policy())
        self.assertEqual(result['original_no_flow']['trades'],344)
        self.assertAlmostEqual(result['original_no_flow']['net_return'],.91906976,places=6)
        self.assertEqual(result['old_with_budget']['deposits'],result['old_fixed90']['deposits'])

    def test_late_signal_rejected(self):
        p = {'day':'20261230','ready_at':stamp('20261231')}
        self.assertFalse(shadow.settles(p,p['day'],'20261231'))
        p['ready_at'] -= 1
        self.assertTrue(shadow.settles(p,p['day'],'20261231'))
        self.assertFalse(shadow.settles(p,'20261229','20261231'))

    @unittest.skipUnless((HERE/'results/scale_16.json').exists(),'needs 16 completed members')
    def test_isolated_release(self):
        import publish
        import report
        from contextlib import redirect_stdout
        import io
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            done = {i:read(HERE/f'runs/{i:03d}/complete.json') for i in range(16)}
            with patch.multiple(publish,LOCK=root/'selected.json',STATUS=root/'status.json',
                                STATE=root/'shadow.json',CUTOFF=0), \
                 patch.object(publish,'progress',return_value=(done,[8,16])), \
                 patch.object(report,'TARGET',root/'report.md'),redirect_stdout(io.StringIO()):
                publish.review_completed()
                chosen = read(root/'selected.json')
                self.assertEqual(chosen['sizes'],[8,16])
                self.assertFalse(chosen['all_scales'])
                self.assertEqual(len(chosen['weights']),chosen['chosen'])
                self.assertGreaterEqual(min(chosen['parity']['overlap12']),10)
                self.assertEqual(read(root/'status.json')['chosen'],chosen['chosen'])
                self.assertTrue((root/'report.md').is_file())
                publish.review_completed()
                self.assertEqual(read(root/'selected.json'),chosen)

    def test_isolated_two_day_shadow(self):
        # Synthetic clock and market. Never create orders in a control ledger.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cap = HERE/'capital.pt'
            (root/'capital.pt').write_bytes(cap.read_bytes())
            selection = dict(protocol=PH,chosen=8,manifest=sha(shadow.data.MANIFEST),capital=sha(cap))
            write(root/'selected.json',selection)
            n = len(SYMS)
            sample = np.zeros(n,bool)
            sample[:150] = True  # strongest decile must contain at least twelve names
            days = ['20261230','20261231']
            ext = {k:np.full((2,n),v) for k,v in dict(open=10.,close=10.2,high=10.5,low=9.8,
                   pre_close=10.,amount=1e8,adj_factor=1.,up_limit=11.,down_limit=9.,
                   suspended=False,risk_excluded=False).items()}
            ext['pool'] = np.stack([sample]*2)
            ext['name_risk'] = np.zeros(n,bool)
            panel = dict(market=np.zeros((2,2)),router_features=np.zeros((2,6)))
            raw = np.tile(np.linspace(.5,-.5,n),(8,1))
            worker = SimpleNamespace(symbols=SYMS,refresh_market=lambda _: (days[:i+1],ext,panel))
            with patch.multiple(shadow,HERE=root,STATE=root/'shadow.json',LOCK=root/'selected.json'), \
                 patch.object(shadow,'FullAWorker',return_value=worker), \
                 patch.object(shadow,'score',return_value=(raw,.35,'test')):
                for i,day in enumerate(days):
                    now = stamp(day)+7*3600000
                    ctl = dict(tick_status=dict(live=True,data_through=day,updated_at=now),
                               tf_deposits=[dict(week='20261228',timestamp=stamp(days[0]),amount_cents=167100)])
                    with patch.object(shadow,'baseline',return_value=ctl), \
                         patch.object(shadow,'milliseconds',return_value=now):
                        shadow.main()
                        shadow.main()
                    result = read(root/'shadow.json')
                    self.assertEqual(len(result['steps']),i)
                    self.assertEqual(len(result['credited']),1)
                self.assertEqual(len(result['account']['state']['positions']),12)
                self.assertGreaterEqual(result['account']['state']['cash'],0)
                for fill in result['steps'][0]['fills']['buys']:
                    self.assertGreaterEqual(result['steps'][0]['signal']['budget'],
                                            fill['quantity']*fill['price']+5)
                self.assertFalse(result['pending']['rebalance'])


if __name__ == '__main__':
    unittest.main()
