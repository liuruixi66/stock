"""Full-A v2 lifecycle regressions. Synthetic data, temporary ledgers, no market access."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from . import run_tfregime25a_full_a_paper as w
from . import tfregime_full_a_data as data
from .dashboard.server import read_ledger
from .local_paper import Ledger, writer_lock


class ForwardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=data.HERE, prefix=".tmp_full_a_v2_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(data, "RUNTIME_DIR", self.root))
        self.syms = [f"600{j:03d}.SH" for j in range(120)]
        self.enterContext(patch.object(data, "read_research_index", return_value=([],self.syms)))
        self.path = self.root / "v2.sqlite3"
        self.fp = w.strategy_fingerprint("x")
        self.now = w.sim_ms("20261230", "16:45:00")
        self.start()
        self.dates = ["20261229","20261230","20261231","20270104","20270105","20270106",
                      "20270107","20270108","20270111"]
        sh = (len(self.dates),len(self.syms))
        self.ext = {k: np.full(sh,val,dtype=float) for k,val in
                    dict(open=10,high=10.5,low=9.8,close=10,pre_close=10,amount=1e8,adj_factor=1,
                         up_limit=11,down_limit=9).items()}
        self.ext.update(pool=np.ones(sh,bool),risk_excluded=np.zeros(sh,bool),
                        name_risk=np.zeros(sh[1],bool),suspended=np.zeros(sh,bool))
        self.score = np.broadcast_to(np.linspace(1.,.1,sh[1],dtype=np.float32),(8,*sh)).copy()
        self.model = Mock()
        self.model.predict_panel.return_value = {"scores": self.score, "router_weight": np.full(sh[0],.5)}
        self.panel = dict(base_rank=np.ones(sh),router_features=np.ones((sh[0],6)))

    def start(self):
        self.ledger = Ledger(self.path,w.create_model(),self.fp)
        self.addCleanup(self.ledger.close)

    def init(self):
        w.initialize(self.ledger,self.now,funding=False)

    def tick(self, i, *, now=None, calendar=None, funding=False):
        self.now = now or w.sim_ms(self.dates[i],"18:01:00")
        worker = w.FullAWorker(self.ledger,self.model,clock=lambda:self.now,
                               funding_enabled=funding,rng=Mock(randint=Mock(return_value=1671)))
        self.panel["features"] = np.zeros((14,len(self.syms),i+1))
        worker.calendar_end = calendar or self.dates[i]
        worker.refresh_market = Mock(return_value=(self.dates[:i+1],self.ext,self.panel))
        return worker.poll_once(self.now)

    def test_legacy_carry_does_not_copy_stale_signal_or_invent_returns(self):
        old = self.root/"old.sqlite3"
        legacy = Ledger(old,w.create_model(),"tfregime25a/full_a_daily_v1|old")
        with legacy.transaction():
            legacy.state["tf_full_a"] = {"pending_signal":{"signal_day":"20261229"}}
        w.fund_weekly(legacy,self.now-100,rng=Mock(randint=Mock(return_value=1671)))
        legacy.close()
        w.initialize(self.ledger,self.now,source=old)
        with self.assertRaises(ValueError):
            w.initialize(self.ledger,self.now,source=old)
        meta=self.tick(0,now=self.now,funding=True)
        self.assertIsNone(meta["pending_signal"])
        self.assertEqual(self.ledger.state["cash"],10167100)
        self.assertFalse(self.model.predict_panel.called)
        self.tick(1,funding=True)
        self.ext["suspended"][2] = True
        self.tick(2,funding=True)
        snap=read_ledger(self.path)
        self.assertEqual([x["day"] for x in snap["history"]],["20261230","20261231"])
        self.assertEqual([x["unit_nav"] for x in snap["history"]],[1.,1.])
        self.assertEqual(snap["funding"]["count"],1)
        self.assertFalse(snap["orders"])

    def test_reject_non_cash_transfer(self):
        old=self.root/"old.sqlite3"
        legacy=Ledger(old,w.create_model(),"tfregime25a/full_a_daily_v1|old")
        with legacy.transaction():
            legacy.state["orders"].append(dict(side="BUY",status="FILLED"))
        legacy.close()
        with self.assertRaisesRegex(ValueError,"cash-only"):
            w.initialize(self.ledger,self.now,source=old)

    def test_valid_signal_restart_and_no_double_settlement(self):
        self.init()
        pending=self.tick(1)["pending_signal"]
        self.assertEqual(pending["signal_day"],"20261230")
        self.ledger.close()
        w.check_restart(self.path,self.fp)
        with self.assertRaisesRegex(ValueError,"fingerprint"):
            w.check_restart(self.path,self.fp+"mismatch")
        self.start()
        self.tick(2)
        self.tick(2)
        self.assertEqual(len(self.ledger.state["orders"]),12)
        self.assertEqual(len(self.ledger.state["positions"]),12)
        self.assertEqual(self.ledger.state["orders"][0]["created"],w.sim_ms("20261231"))
        self.assertEqual(len(read_ledger(self.path)["history"]),2)
        self.assertEqual(self.model.predict_panel.call_count,1)

    def test_before_open_cutoff_is_strict_and_missed_signal_rearms(self):
        self.init()
        self.tick(1)
        self.ledger.state["tf_full_a"]["decision"]["ready_at"]=w.sim_ms("20261231")
        m=self.tick(2)
        self.assertFalse(self.ledger.state["orders"])
        self.assertEqual(m["pending_signal"]["signal_day"],"20261231")
        self.assertEqual(self.ledger.db.execute(
            "select count(*) from events where kind='TF_SIGNAL_EXPIRED'").fetchone()[0],1)

    def test_stale_calendar_does_not_generate_late_signal(self):
        self.init()
        self.tick(1,now=w.sim_ms("20261231","09:32:00"))
        self.assertFalse(self.model.predict_panel.called)
        meta=self.tick(2)
        self.assertFalse(self.ledger.state["orders"])
        self.assertEqual(meta["pending_signal"]["signal_day"],"20261231")

    def test_start_after_gap_never_predicts_in_the_past(self):
        self.init()
        m=self.tick(4)
        self.assertFalse(self.ledger.state["orders"])
        self.assertEqual(m["signal_days"],["20270105"])

    def test_coverage_before_first_signal_is_not_a_trade_plan(self):
        self.init()
        self.ext.update(listed_total=129, listed_in_model=118)
        self.ext["name_risk"][:2] = True
        self.panel["valid"] = np.ones_like(self.ext["pool"])
        self.panel["valid"][0,2] = False
        self.tick(0, now=self.now)
        snap = read_ledger(self.path)
        tick = snap["tick_status"]
        self.assertEqual((tick["listed_total"], tick["listed_in_model"], tick["screened_count"]), (129,118,117))
        self.assertNotIn("count",snap["pool"])
        self.assertFalse(self.model.predict_panel.called)
        self.assertFalse(snap["orders"])
        worker = w.FullAWorker(self.ledger,self.model,clock=lambda:self.now)
        worker._tick("等待完整日线","估值或限价未齐",False,self.now)
        delayed = read_ledger(self.path)["tick_status"]
        self.assertEqual(delayed["data_through"], "20261229")
        self.assertEqual(delayed["screened_count"],117)
        self.assertTrue(delayed["verification_pending"])
        self.assertNotIn("pending_signal_day",delayed)
        self.tick(1)
        self.assertNotIn("verification_pending",read_ledger(self.path)["tick_status"])

    def test_start_during_import_restores_only_verified_observations(self):
        self.init()
        with self.ledger.transaction():
            self.ledger.event(self.now,"DAILY_BAR_STATUS",dict(data_through="20261229",pending_signal_day="20261229"))
            self.ledger.event(self.now,"DAILY_BAR_STATUS",dict(label="等待完整日线"))
        worker = w.FullAWorker(self.ledger,self.model,clock=lambda:self.now)
        self.ext.update(listed_total=130,listed_in_model=118)
        self.panel["valid"] = np.ones_like(self.ext["pool"])
        worker.refresh_market = Mock(return_value=(self.dates[:1],self.ext,self.panel))
        worker._tick("等待完整日线","日线未齐",False,self.now)
        worker._tick("等待完整日线","日线未齐",False,self.now+30_000)
        worker.refresh_market.assert_called_once()
        self.assertFalse(self.model.predict_panel.called)
        snap = read_ledger(self.path)
        self.assertEqual(snap["tick_status"]["screened_count"],120)
        self.assertNotIn("pending_signal_day", snap["tick_status"])
        self.assertIsNone(self.ledger.state["tf_full_a"]["decision"])

    def test_named_risk_excluded_before_freeze(self):
        self.init()
        self.ext["name_risk"][0]=True
        pending=self.tick(1)["pending_signal"]
        self.assertNotIn(self.syms[0],pending["top_codes"])
        self.tick(2)
        self.assertNotIn(self.syms[0],self.ledger.state["positions"])

    def test_suspension_retries_risk_exit_outside_rebalance(self):
        self.init()
        self.tick(1)
        self.tick(2)
        self.ext["risk_excluded"][3,0]=True
        self.ext["suspended"][3,0]=True
        self.tick(3)
        self.assertTrue(self.ledger.state["positions"][self.syms[0]]["exit_pending"])
        self.tick(4)
        self.assertNotIn(self.syms[0],self.ledger.state["positions"])
        self.assertEqual(self.ledger.state["orders"][-1]["reason"],"eligibility_exit")

    def test_unscored_holding_is_not_implicitly_sold(self):
        self.init()
        self.tick(1)
        self.tick(2)
        for i in (3,4,5):
            self.tick(i)
        self.score[:,6,0]=np.nan
        self.tick(6)
        self.tick(7)
        self.assertIn(self.syms[0],self.ledger.state["positions"])
        self.assertEqual(len(self.ledger.state["orders"]),12)

    def test_partial_capacity_limits_new_buys(self):
        self.init()
        self.tick(1)
        self.ext["amount"][2,0]=150000.
        self.tick(2)
        self.assertEqual(self.ledger.state["positions"][self.syms[0]]["quantity"],100)

    def test_corporate_adjustment_roundtrips_on_dashboard(self):
        self.init()
        self.tick(1)
        self.tick(2)
        before=read_ledger(self.path)["account"]["equity"]
        self.ext["adj_factor"][3,0]=1.25
        self.ext["open"][3,0]=self.ext["close"][3,0]=8.
        self.tick(3)
        self.assertEqual(read_ledger(self.path)["account"]["equity"],before)
        self.assertEqual(self.ledger.state["positions"][self.syms[0]]["quantity"],1000.)

    def test_contribution_before_monday_open_does_not_edit_prior_history(self):
        self.init()
        self.tick(1,funding=True)
        self.tick(2,funding=True)
        before=read_ledger(self.path)["history"]
        self.tick(2,now=w.sim_ms("20270104","08:00:00"),calendar="20270103",funding=True)
        snap=read_ledger(self.path)
        self.assertEqual(snap["history"],before)
        self.assertEqual(snap["funding"]["count"],2)
        self.assertAlmostEqual(snap["funding"]["unit_nav"],before[-1]["unit_nav"])
        self.tick(3,funding=True)
        self.assertEqual(len(self.ledger.state["tf_deposits"]),2)

    def test_corrupt_signal_rolls_back_whole_day(self):
        self.init()
        m=self.tick(1)
        artifact=data.HERE/m["pending_signal"]["artifact"]
        artifact.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"hash changed"):
            self.tick(2)
        self.assertEqual(self.ledger.state["day"],"20261230")
        self.assertFalse(self.ledger.state["orders"])
        with self.assertRaisesRegex(ValueError,"hash changed"):
            w.check_restart(self.path,self.fp)

    def test_duplicate_writer_lock(self):
        with writer_lock(self.path):
            with self.assertRaises(RuntimeError):
                with writer_lock(self.path):
                    self.fail("second writer acquired lock")


class InputTests(unittest.TestCase):
    def test_band_invalid_inputs_and_5_percent(self):
        with np.errstate(all="raise"):
            risk=data.risk_band(np.array([10,10,0,np.nan]),np.array([10.5,11,1,1]),
                                np.array([9.5,9,.1,.1]))
        self.assertEqual(risk.tolist(),[True,False,False,False])

    def test_calendar_uses_only_closed_days_and_gaps_fail(self):
        cur=Mock()
        cur.fetchall.return_value=[("20261105",1,"20261104")]
        now=w.datetime.fromtimestamp(w.sim_ms("20261106","14:00:00")/1000,w.CHINA)
        dates,end=data.completed_dates(cur,now=now)
        self.assertEqual(dates,["20261105"])
        self.assertEqual(cur.execute.call_args.args[1][-1],"20261105")
        cur.fetchall.return_value=[("20261106",1,"20261105")]
        with self.assertRaises(data.MarketDataNotReady):
            data.completed_dates(cur,now=now)

    def test_manifest_format_does_not_change_identity_but_content_does(self):
        m={"files":{"x":{"sha256":"a","path":"old"}}}
        a=w.asset_identity(m)
        m["files"]["x"]["path"]="new"
        self.assertEqual(w.asset_identity(m),a)
        m["files"]["x"]["sha256"]="b"
        self.assertNotEqual(w.asset_identity(m),a)

    def test_missing_valuation_or_factor_never_publishes(self):
        cur=Mock()
        cur.fetchall.side_effect=[[("20261230","a",10,10,10,10,10,1e6,None,None,11,9,
                                    "2026-12-30T18:00:00",None,None)],[]]
        with self.assertRaisesRegex(data.MarketDataNotReady,"未齐"):
            data.load_extension(cur,["20261230"],["a"])


if __name__=="__main__":
    unittest.main()
