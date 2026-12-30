"""Offline unit tests for the full-A daily-bar TFRegime paper experiment."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import numpy as np

from . import tfregime_full_a_data as data
from .local_paper import CHINA, Ledger, unit_nav
from .run_tfregime25a_full_a_paper import (
    create_model, execute_pending, fund_weekly, save_signal_artifact, sim_ms, strategy_fingerprint,
    trade_flags,
)


class TradeFlagTests(unittest.TestCase):
    def test_normal_main_board_both_sides(self):
        f = trade_flags("600001.SH", 10.0, 10.2, 9.8, 10.0, 1e8)
        self.assertTrue(f["buy_tradable"] and f["sell_tradable"])
        self.assertEqual(f["buy_milli"], 10010)
        self.assertEqual(f["sell_milli"], 9990)

    def test_locked_price_blocks_only_the_locked_direction_like_research(self):
        f = trade_flags("600001.SH", 11.0, 11.0, 11.0, 10.0, 1e8)
        self.assertFalse(f["buy_tradable"])
        self.assertTrue(f["sell_tradable"])
        f = trade_flags("600001.SH", 9.0, 9.0, 9.0, 10.0, 1e8)
        self.assertFalse(f["sell_tradable"])
        self.assertTrue(f["buy_tradable"])

    def test_limit_up_open_blocks_buy_not_sell(self):
        f = trade_flags("600001.SH", 11.0, 11.0, 10.7, 10.0, 1e8)
        self.assertFalse(f["buy_tradable"])
        self.assertTrue(f["sell_tradable"])

    def test_limit_down_open_blocks_sell_not_buy(self):
        f = trade_flags("600001.SH", 9.0, 9.3, 9.0, 10.0, 1e8)
        self.assertTrue(f["buy_tradable"])
        self.assertFalse(f["sell_tradable"])

    def test_growth_board_uses_twenty_percent_limit(self):
        f = trade_flags("300001.SZ", 11.9, 12.0, 11.5, 10.0, 1e8)
        self.assertTrue(f["buy_tradable"])
        self.assertEqual(f["limit_up_milli"], 12000)

    def test_suspended_or_zero_amount_not_tradable(self):
        f = trade_flags("600001.SH", 10.0, 10.2, 9.8, 10.0, 0.0)
        self.assertFalse(f["buy_tradable"] or f["sell_tradable"])
        f = trade_flags("600001.SH", float("nan"), 10.2, 9.8, 10.0, 1e8)
        self.assertFalse(f["buy_tradable"] or f["sell_tradable"])


class FundingTests(unittest.TestCase):
    def test_weekly_deposit_is_simulated_cash_and_unit_nav_neutral(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.sqlite3"
            ledger = Ledger(path, create_model(), strategy_fingerprint("a" * 64))
            try:
                week1 = int(datetime(2026, 12, 28, 10, 0, tzinfo=CHINA).timestamp() * 1000)
                first = fund_weekly(ledger, week1, rng=mock.Mock(randint=mock.Mock(return_value=3000)))
                self.assertEqual(len(first), 1)
                self.assertEqual(first[0]["week"], "20261228")
                self.assertEqual(first[0]["amount_cents"], 300000)
                self.assertEqual(first[0]["equity_before_cents"], 10_000_000)
                self.assertEqual(ledger.state["cash"], 10_300_000)
                self.assertEqual(fund_weekly(ledger, week1 + 86_400_000, rng=mock.Mock()), [])
                week2 = int(datetime(2027, 1, 4, 9, 0, tzinfo=CHINA).timestamp() * 1000)
                second = fund_weekly(ledger, week2, rng=mock.Mock(randint=mock.Mock(return_value=1000)))
                self.assertEqual(len(second), 1)
                self.assertEqual(second[0]["week"], "20270104")
                self.assertEqual(second[0]["equity_before_cents"], 10_300_000)
                self.assertEqual(ledger.state["cash"], 10_400_000)
                self.assertEqual(len(ledger.state["tf_deposits"]), 2)
                equity = ledger.state["cash"]
                self.assertAlmostEqual(unit_nav(ledger.state, equity), 1.0, places=12)
                self.assertEqual(fund_weekly(ledger, week2 + 604_800_000, enabled=False), [])
            finally:
                ledger.close()


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix=".tmp_tf_full_a_test_", dir=data.HERE)
        self.root = Path(self.tmp.name)
        self.old_runtime = data.RUNTIME_DIR
        data.RUNTIME_DIR = self.root / "runtime"
        self.ledger = Ledger(self.root / "ledger.sqlite3", create_model(), strategy_fingerprint("b" * 64))
        self.symbols = [f"600{i:03d}.SH" for i in range(1, 16)]
        n = len(self.symbols)
        self.ledger._tf_symbol_index = {symbol:i for i,symbol in enumerate(self.symbols)}
        self.ext = {
            "adj_factor": np.ones((1,n)), "up_limit": np.full((1,n),11.0),
            "down_limit": np.full((1,n),9.0), "suspended": np.zeros((1,n),dtype=bool),
            "risk_excluded": np.zeros((1,n),dtype=bool),
            "open": np.full((1, n), 10.0, dtype=np.float32),
            "high": np.full((1, n), 10.2, dtype=np.float32),
            "low": np.full((1, n), 9.8, dtype=np.float32),
            "pre_close": np.full((1, n), 10.0, dtype=np.float32),
            "close": np.full((1, n), 10.05, dtype=np.float32),
            "amount": np.full((1, n), 1e8, dtype=np.float32),
        }

    def tearDown(self):
        self.ledger.close()
        data.RUNTIME_DIR = self.old_runtime
        self.tmp.cleanup()

    def _pending(self, day, score, valid):
        n = len(self.symbols)
        all_scores = np.tile(score.astype(np.float32), (8, 1))
        relative, digest = save_signal_artifact(
            day, 45000, all_scores, score, valid, np.zeros(n, dtype=np.float32),
            np.zeros(6, dtype=np.float32), 0.175, data.PROTOCOL_SHA256, sim_ms(day, "15:00:00"))
        return dict(signal_day=day, ticket_index=7, ticket=45000, artifact=relative,
                    artifact_sha256=digest, router_weight=0.175, eligible_count=int(valid.sum()),
                    capital_cents=10_000_000, generated_at=sim_ms(day, "15:00:00"), top_codes=[])

    def test_buys_top_strong_names_in_whole_lots_and_charges_fees(self):
        n = len(self.symbols)
        score = np.linspace(0.95, 0.05, n, dtype=np.float32)
        valid = np.ones(n, dtype=bool)
        pending = self._pending("20261229", score, valid)
        open_ts = sim_ms("20261230")
        self.ledger.heartbeat(open_ts, "20261230")
        with self.ledger.transaction():
            summary = execute_pending(self.ledger, pending, self.symbols, self.ext, 0, open_ts, eligible=valid)
        self.assertEqual(len(summary["buys"]), 2)
        self.assertEqual(summary["sells"], [])
        positions = self.ledger.state["positions"]
        self.assertEqual(set(positions), {self.symbols[0], self.symbols[1]})
        for code in positions:
            self.assertEqual(positions[code]["quantity"], 1900)
            self.assertEqual(positions[code]["available"], 0)  # T+1
        self.assertEqual(summary["buys"][0]["price_milli"], 10010)
        self.assertEqual(self.ledger.state["cash"], 10_000_000 - 2 * (1901900 + 500))
        self.assertEqual(len(self.ledger.state["orders"]), 2)
        self.assertTrue(all(o["status"] == "FILLED" for o in self.ledger.state["orders"]))
        self.assertEqual(self.ledger.state["plan"]["day"], "20261230")
        self.assertIn(self.symbols[0], self.ledger.state["marks"])

    def test_next_day_full_exit_and_replacement_after_t_plus_one_release(self):
        n = len(self.symbols)
        score = np.linspace(0.95, 0.05, n, dtype=np.float32)
        valid = np.ones(n, dtype=bool)
        p1 = self._pending("20261229", score, valid)
        t1 = sim_ms("20261230")
        self.ledger.heartbeat(t1, "20261230")
        with self.ledger.transaction():
            execute_pending(self.ledger, p1, self.symbols, self.ext, 0, t1, eligible=valid)
        self.assertEqual(set(self.ledger.state["positions"]), {self.symbols[0], self.symbols[1]})
        # Day 2: old names become ineligible, two new names are strongest.
        valid2 = np.ones(n, dtype=bool)
        valid2[:2] = False
        score2 = np.linspace(0.05, 0.95, n, dtype=np.float32)
        p2 = self._pending("20261230", score2, valid2)
        t2 = sim_ms("20261231")
        self.ledger.heartbeat(t2, "20261231")
        with self.ledger.transaction():
            summary2 = execute_pending(self.ledger, p2, self.symbols, self.ext, 0, t2, eligible=valid2)
        self.assertEqual(len(summary2["sells"]), 2)
        self.assertEqual(len(summary2["buys"]), 2)
        positions = self.ledger.state["positions"]
        self.assertEqual(set(positions), {self.symbols[-1], self.symbols[-2]})
        self.assertTrue(all(p["available"] == 0 for p in positions.values()))
        self.assertTrue(all(o["status"] == "FILLED" for o in self.ledger.state["orders"]))
        self.assertEqual(len(self.ledger.state["orders"]), 6)

    def test_tampered_artifact_is_refused_before_trading(self):
        n = len(self.symbols)
        pending = self._pending("20261229", np.linspace(0.95, 0.05, n, dtype=np.float32),
                                np.ones(n, dtype=bool))
        path = data.HERE / pending["artifact"]
        path.write_bytes(path.read_bytes() + b"tamper")
        open_ts = sim_ms("20261230")
        self.ledger.heartbeat(open_ts, "20261230")
        with self.assertRaisesRegex(ValueError, "artifact hash changed"):
            with self.ledger.transaction():
                execute_pending(self.ledger, pending, self.symbols, self.ext, 0, open_ts, eligible=np.ones(n, dtype=bool))
        self.assertEqual(self.ledger.state["positions"], {})
        self.assertEqual(self.ledger.state["orders"], [])


class DataReplayRegressionTests(unittest.TestCase):
    def test_panel_uses_extension_rows_for_every_ranked_feature(self):
        rng = np.random.default_rng(7)
        n, extra = 8, 3
        steps = rng.normal(0.0, 0.01, size=(data.WARM + extra, n))
        level = np.cumprod(1.0 + steps, axis=0).astype(np.float32)
        fields = {}
        for name in ("open", "high", "low", "close", "pre_close", "adj_factor",
                     "adj_close", "amount", "pb"):
            arr = np.ones((data.WARM + extra, n), dtype=np.float32)
            if name in ("open", "high", "low", "close", "adj_close"):
                arr *= level * np.float32(10.0)
            elif name == "pre_close":
                arr[1:] *= level[:-1] * np.float32(10.0)
                arr[0] = arr[1]
            elif name == "amount":
                arr *= np.float32(1.0e9)
            elif name == "pb":
                arr *= np.float32(2.0)
            fields[name] = arr
        tail = {k: v[:data.WARM] for k, v in fields.items()}
        ext = {k: v[data.WARM:] for k, v in fields.items()}
        panel = data.calculate_panel(tail, ext, np.full(n, 300, dtype=np.int32),
                                     np.full(n, 150, dtype=np.int32))
        self.assertEqual(panel["features"].shape, (14, n, extra))
        self.assertEqual(panel["valid"].shape, (extra, n))
        self.assertEqual(panel["base_rank"].shape, (extra, n))
        self.assertTrue(np.isfinite(panel["features"]).all())
        self.assertTrue(np.isfinite(panel["base_rank"]).all())
        self.assertEqual(panel["valid"].sum(axis=1).tolist(), [n] * extra)

    def test_factor_bridge_matches_anchor_and_preserves_forward_returns(self):
        anchor = np.array([1.0, 2.5, np.nan, 4.0], dtype=np.float32)
        frozen = np.array([5.0, 10.0, 3.0, 0.0], dtype=np.float32)
        scale = data.bridge_factor_scale(anchor, frozen)
        self.assertTrue(np.isfinite(scale).all() and (scale > 0).all())
        self.assertAlmostEqual(float(anchor[0] * scale[0]), 5.0)
        self.assertAlmostEqual(float(anchor[1] * scale[1]), 10.0)
        # Symbols without a valid anchor comparison stay at their own level.
        self.assertEqual(float(scale[2]), 1.0)
        self.assertEqual(float(scale[3]), 1.0)
        # Scaling both adjusted prices of a future return cancels exactly.
        f0, f1 = np.array([2.5, 4.0], dtype=np.float64)
        future = np.array([3.0, 4.4], dtype=np.float64)
        np.testing.assert_allclose((future * scale[1]) / (f0 * scale[1]) - 1.0,
                                   future / f0 - 1.0)


if __name__ == "__main__":
    unittest.main()
