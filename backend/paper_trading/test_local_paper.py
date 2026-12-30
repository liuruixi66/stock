import copy
import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from paper_trading import qmt_etf_group_paper as strategy
from paper_trading.local_paper import (
    CHINA, Ledger, Model, Quote, import_qmt_log, writer_lock,
)
from paper_trading.run_local_paper import (
    MarketNotReady, QmtMarket, Rotation, execution_fingerprint, main, normalize_date,
    quote_from_tick, read_report,
)

SYMBOL = '510300.SH'
OTHER = '510500.SH'
NOW = int(datetime(2026, 11, 20, 10, 0, tzinfo=CHINA).timestamp() * 1000)


def quote(stamp=NOW, volume=100000, symbol=SYMBOL, **changes):
    base = Quote(symbol, stamp, 2000, volume, ((1999, 100000),),
                 ((2001, 100000),), 1800, 2200, 1)
    return replace(base, **changes)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'paper.sqlite3'
        self.model = Model(10000000, 100, 100, participation_bps=1000, depth_bps=1000)
        self.ledger = Ledger(self.path, self.model, 'strategy-v1')
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.recover(NOW)
        self.ledger.heartbeat(NOW, '20261120')
        self.ledger.observe(quote(), NOW)
        self.ledger.set_plan(NOW, {SYMBOL: 1000}, {SYMBOL: 0.2})

    def order(self, quantity=1000, side='BUY', limit=2010, stamp=NOW):
        return self.ledger.submit(stamp, SYMBOL, side, quantity, limit, 2000)

    def tick(self, offset, volume, **changes):
        self.ledger.observe(quote(NOW + offset, volume, **changes), NOW + offset)

    def events(self, kind):
        return [json.loads(row[0]) for row in self.ledger.db.execute(
            'SELECT body FROM events WHERE kind=? ORDER BY id', (kind,))]

    def fill_buy(self, quantity=1000):
        self.order(quantity)
        self.tick(2000, 110000)
        self.tick(4000, 120000)

    def test_partial_fill_latency_slippage_and_fee_per_order(self):
        self.order()
        reserved = self.ledger.available_cash()
        self.assertEqual(reserved, 10000000 - 201000 - 500)
        self.tick(500, 101000)
        self.tick(2000, 102000)
        self.assertEqual(self.events('FILL'), [])
        self.tick(4000, 104000)
        fills = self.events('FILL')
        self.assertEqual([(f['quantity'], f['price_milli']) for f in fills], [(200, 2003)])
        self.assertEqual(fills[0]['fee_cents'], 500)
        self.assertEqual(self.ledger.open_orders()[0]['remaining'], 800)
        self.tick(6000, 114000)
        self.assertEqual(sum(f['quantity'] for f in self.events('FILL')), 1000)
        self.assertEqual(sum(f['fee_cents'] for f in self.events('FILL')), 500)
        self.assertEqual(self.ledger.state['cash'], 10000000 - 200300 - 500)
        self.assertEqual(self.ledger.state['positions'][SYMBOL]['available'], 0)
        self.assertEqual(self.ledger.open_orders(), [])

    def test_same_tick_and_backwards_ticks_cannot_refill(self):
        self.order()
        self.tick(2000, 102000)
        self.tick(4000, 104000)
        before = copy.deepcopy(self.ledger.state)
        self.tick(4000, 999999)
        self.tick(3000, 999999)
        self.assertEqual(self.ledger.state, before)

    def test_stale_future_and_gap_do_not_backfill(self):
        self.order()
        self.tick(2000, 102000)
        self.ledger.observe(quote(NOW + 4000, 200000), NOW + 30000)
        self.assertEqual(self.events('FILL'), [])
        self.ledger.observe(quote(NOW + 50000, 300000), NOW + 30000)
        self.assertEqual(self.events('FILL'), [])
        self.tick(32000, 310000)
        self.tick(50000, 410000)
        self.assertEqual(self.events('FILL'), [])
        self.tick(52000, 411000)
        self.assertEqual(self.events('FILL')[0]['quantity'], 100)

    def test_limit_no_volume_and_halt_prevent_fills(self):
        self.order(limit=2002)
        self.tick(2000, 102000)
        self.tick(4000, 104000)
        self.assertEqual(self.events('FILL'), [])
        self.tick(6000, 104000, asks=((1999, 100000),), bids=((1998, 100000),))
        self.tick(8000, 106000, halted=True, asks=((1999, 100000),), bids=((1998, 100000),))
        self.assertEqual(self.events('FILL'), [])

    def test_book_depth_and_price_limit_bound_fill(self):
        self.order()
        self.tick(2000, 120000)
        self.tick(4000, 140000, asks=((2001, 1000), (2005, 2000), (2010, 5000)))
        self.assertEqual(self.events('FILL'), [])
        self.assertEqual(self.events('QUOTE_BLOCKED')[-1]['reason'], 'depth_collapse')
        self.tick(6000, 160000, asks=())
        self.assertEqual(len(self.events('FILL')), 0)

    def test_volume_reset_starts_new_baseline(self):
        self.order()
        self.tick(2000, 102000)
        self.tick(4000, 100)
        self.assertEqual(self.events('FILL'), [])
        self.tick(6000, 1100)
        self.assertEqual(self.events('FILL')[0]['quantity'], 100)

    def test_fractional_participation_accumulates_without_losing_small_intervals(self):
        self.order()
        self.tick(2000, 100500)
        self.tick(4000, 101000)
        self.assertEqual(self.events('FILL'), [])
        self.tick(6000, 101500)
        self.assertEqual(self.events('FILL')[0]['quantity'], 100)
        self.tick(8000, 101500)
        self.assertEqual(len(self.events('FILL')), 1)

    def test_unmarketable_interval_does_not_bank_volume_for_later(self):
        self.order()
        self.tick(2000, 100500)
        self.tick(4000, 101000)
        self.tick(6000, 901000, asks=((2100, 100000),))
        self.tick(8000, 901500)
        self.assertEqual(self.events('FILL'), [])
        self.tick(10000, 902000)
        self.assertEqual(self.events('FILL')[0]['quantity'], 100)

    def test_wide_spread_pauses_fills_and_records_guard_reason(self):
        self.order()
        self.tick(2000, 110000, bids=((1990, 100000),), asks=((2010, 100000),))
        self.assertEqual(self.events('FILL'), [])
        blocked = self.events('QUOTE_BLOCKED')[-1]
        self.assertEqual(blocked['reason'], 'spread_limit')

    def test_price_jump_and_depth_collapse_pause_fills(self):
        self.order()
        self.tick(2000, 110000, last=2100)
        self.assertEqual(self.events('FILL'), [])
        self.assertEqual(self.events('QUOTE_BLOCKED')[-1]['reason'], 'price_jump')

        self.ledger.state['previous_ticks'][SYMBOL] = {
            'timestamp': NOW + 2000, 'volume': 110000, 'credit': 0,
            'last': 2000, 'bid_depth': 100000, 'ask_depth': 100000,
        }
        self.tick(4000, 120000, asks=((2001, 1000),))
        self.assertEqual(self.events('FILL'), [])
        self.assertEqual(self.events('QUOTE_BLOCKED')[-1]['reason'], 'depth_collapse')

    def test_fill_markouts_record_one_and_five_minute_adverse_selection(self):
        self.fill_buy()
        self.tick(64000, 120000)
        self.tick(304000, 130000, last=1990,
                  bids=((1989, 100000),), asks=((1991, 100000),))
        markouts = self.events('MARKOUT')
        self.assertEqual([row['horizon_ms'] for row in markouts], [60000, 300000])
        self.assertLess(markouts[0]['markout_bps'], 0)
        self.assertLess(markouts[1]['markout_bps'], 0)

    def test_no_fill_outside_window_or_after_expiry(self):
        self.order()
        self.tick(2000, 120000)
        self.tick(301000, 900000)
        self.assertEqual(self.events('FILL'), [])
        self.ledger.heartbeat(NOW + 301000)
        self.assertEqual(self.ledger.open_orders(), [])
        self.assertEqual(self.ledger.available_cash(), 10000000)
        self.assertIn('timeout', self.events('CANCEL')[0]['reason'])
        with self.assertRaisesRegex(ValueError, 'No automatic retries'):
            self.order(stamp=NOW + 302000)

    def test_t1_settlement_sell_and_pnl(self):
        self.fill_buy()
        with self.assertRaisesRegex(ValueError, 'settled'):
            self.order(quantity=100, side='SELL', limit=1900, stamp=NOW + 5000)
        monday = NOW + 3 * 86400000
        self.ledger.heartbeat(monday, '20261123')
        self.ledger.set_plan(monday, {SYMBOL: 0}, {})
        self.order(side='SELL', limit=1900, stamp=monday)
        for offset, volume in ((0, 100000), (2000, 102000), (4000, 112000)):
            self.ledger.observe(quote(monday + offset, volume), monday + offset)
        self.assertNotIn(SYMBOL, self.ledger.state['positions'])
        self.assertEqual(self.ledger.state['realized_pnl'], -1500)
        self.assertEqual(self.ledger.state['cash'], 10000000 - 1500)

    def test_explicit_t0_allows_sale_on_same_day(self):
        self.ledger.close()
        self.path = Path(self.temp.name) / 't0.sqlite3'
        self.ledger = Ledger(self.path, replace(self.model, t0_symbols=(SYMBOL,)), 'strategy-v1')
        self.ledger.heartbeat(NOW, '20261120')
        self.ledger.set_plan(NOW, {SYMBOL: 1000}, {})
        self.ledger.observe(quote(), NOW)
        self.fill_buy()
        self.assertEqual(self.ledger.available_shares(SYMBOL), 1000)
        self.order(quantity=100, side='SELL', limit=1900, stamp=NOW + 5000)
        self.assertEqual(self.ledger.available_shares(SYMBOL), 900)

    def test_restart_retains_balances_cancels_remainder_and_requires_new_ticks(self):
        self.order()
        self.tick(2000, 102000)
        self.tick(4000, 104000)
        cash = self.ledger.state['cash']
        self.ledger.close()
        self.ledger = Ledger(self.path, self.model, 'strategy-v1')
        self.ledger.recover(NOW + 5000)
        self.assertEqual(self.ledger.state['cash'], cash)
        self.assertEqual(self.ledger.state['positions'][SYMBOL]['quantity'], 200)
        self.assertEqual(self.ledger.open_orders(), [])
        self.assertEqual(self.ledger.state['previous_ticks'], {})
        self.assertEqual(self.ledger.state['anchor'], '20261120')
        self.assertEqual(self.ledger.state['last_signal_day'], '20261120')

    def test_model_change_refuses_existing_ledger(self):
        with self.assertRaisesRegex(ValueError, 'Model/strategy changed'):
            Ledger(self.path, replace(self.model, slippage_bps=10), 'strategy-v1')

    def test_insufficient_cash_and_duplicate_order_leave_ledger_unchanged(self):
        self.ledger.model = replace(self.ledger.model, child_order_notional_cents=30000000)
        before = copy.deepcopy(self.ledger.state)
        with self.assertRaisesRegex(ValueError, 'cash'):
            self.order(quantity=100000)
        self.assertEqual(before, self.ledger.state)
        self.order()
        with self.assertRaisesRegex(ValueError, 'retries'):
            self.order()
        self.assertEqual(len(self.events('ORDER')), 1)

    def test_fill_failure_rolls_back_state_cash_and_events(self):
        self.order()
        self.tick(2000, 102000)
        before = copy.deepcopy(self.ledger.state)
        event = self.ledger.event

        def fail(now, kind, body):
            if kind == 'FILL':
                raise sqlite3.OperationalError('simulated disk failure')
            return event(now, kind, body)

        with patch.object(self.ledger, 'event', side_effect=fail):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'disk failure'):
                self.tick(4000, 104000)
        self.assertEqual(before, self.ledger.state)
        persisted = json.loads(self.ledger.db.execute('SELECT body FROM state').fetchone()[0])
        self.assertEqual(before, persisted)
        self.assertEqual(self.events('FILL'), [])

    def test_broker_logs_are_deduplicated_evidence_not_virtual_trades(self):
        path = Path(self.temp.name) / 'qmt.log'
        path.write_text("ETF100_PAPER_DEAL_CALLBACK: {'m_nVolume':100}\n"
                        "ETF100_PAPER_STOPPED: reconcile orders\n", encoding='utf-8')
        before = copy.deepcopy(self.ledger.state)
        self.assertEqual(import_qmt_log(self.ledger, path), 2)
        self.assertEqual(import_qmt_log(self.ledger, path), 0)
        self.assertEqual(before, self.ledger.state)
        self.assertEqual(self.events('FILL'), [])

    def test_stale_nav_and_report_expose_partial_and_unfilled_orders(self):
        self.order()
        self.tick(2000, 102000)
        self.tick(4000, 104000)
        self.ledger.record_nav(NOW + 4000)
        report = read_report(self.path)
        self.assertEqual(report['filled_shares'], 200)
        self.assertEqual(report['share_fill_ratio'], 0.2)
        self.assertEqual(report['unfilled_orders'][0]['remaining'], 800)
        self.assertEqual(report['target_shortfalls'][SYMBOL], 800)
        self.assertLess(report['observed_return'], 0)
        self.assertEqual(self.ledger.snapshot(NOW + 20000)['stale_marks'], [SYMBOL])

    def test_os_writer_lock_prevents_second_writer(self):
        with writer_lock(self.path):
            with self.assertRaises((RuntimeError, OSError)):
                with writer_lock(self.path):
                    self.fail('second writer acquired lock')
        with writer_lock(self.path):
            pass


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.model = Model(100000, 100, 100)
        self.raw = {'time': NOW, 'lastPrice': 2.0, 'volume': 1000,
                    'askPrice': [2.001, 0, 0], 'askVol': [10, 0, 0],
                    'bidPrice': [1.999, 0, 0], 'bidVol': [20, 0, 0],
                    'stockStatus': 13, 'openInt': 13}
        self.detail = {'IsTrading': True, 'DownStopPrice': 1.8,
                       'UpStopPrice': 2.2, 'PriceTick': 0.001}

    def test_execution_fingerprint_normalizes_integral_poll_seconds(self):
        self.assertEqual(execution_fingerprint(2), execution_fingerprint(2.0))

    def test_normalizes_units_and_rejects_bad_book(self):
        result = quote_from_tick(SYMBOL, self.raw, self.detail, self.model)
        self.assertEqual(result.volume, 100000)
        self.assertEqual(result.asks, ((2001, 1000),))
        self.assertEqual(result.bids, ((1999, 2000),))
        bad = dict(self.raw, askVol=[10])
        with self.assertRaises(ValueError):
            quote_from_tick(SYMBOL, bad, self.detail, self.model)
        with self.assertRaises(ValueError):
            quote_from_tick(SYMBOL, dict(self.raw, bidPrice=[2.002, 0, 0]),
                            self.detail, self.model)
        with self.assertRaises(ValueError):
            quote_from_tick(SYMBOL, dict(self.raw, stockStatus=None), self.detail, self.model)

    def test_live_continuous_trading_status_overrides_stale_static_tradability_flag(self):
        result = quote_from_tick(SYMBOL, self.raw, dict(self.detail, IsTrading=False), self.model)
        self.assertFalse(result.halted)
        qmt_status_three = quote_from_tick(
            SYMBOL, dict(self.raw, stockStatus=3), self.detail, self.model)
        self.assertFalse(qmt_status_three.halted)
        halted = quote_from_tick(SYMBOL, dict(self.raw, stockStatus=17), self.detail, self.model)
        self.assertTrue(halted.halted)

    def test_normalizes_binary_float_noise_without_accepting_off_grid_prices(self):
        raw = dict(self.raw, lastPrice=4.0360000000000005,
                   askPrice=[4.0360000000000005, 0, 0],
                   bidPrice=[4.035000000000001, 0, 0])
        result = quote_from_tick(SYMBOL, raw, dict(self.detail, UpStopPrice=4.2), self.model)
        self.assertEqual(result.last, 4036)
        self.assertEqual(result.asks, ((4036, 1000),))
        self.assertEqual(result.bids, ((4035, 2000),))
        with self.assertRaises(ValueError):
            quote_from_tick(SYMBOL, dict(raw, lastPrice=4.0364),
                            dict(self.detail, UpStopPrice=4.2), self.model)

    def test_price_limit_and_empty_side_are_not_invented_liquidity(self):
        result = quote_from_tick(SYMBOL, dict(self.raw, askPrice=[0, 0, 0], askVol=[0, 0, 0]),
                                 self.detail, self.model)
        self.assertEqual(result.asks, ())
        with self.assertRaises(ValueError):
            quote_from_tick(SYMBOL, dict(self.raw, askPrice=[2.3, 0, 0]), self.detail, self.model)

    def test_history_excludes_future_and_missing_final_day(self):
        market = QmtMarket.__new__(QmtMarket)
        data = {'previous_day': '20261119', 'histories': {
            symbol: {'dates': [], 'close': []} for symbol in strategy.ETF_UNIVERSE}}
        frame = {'dates': ['20261120'], 'close': [2.0]}
        data['histories'][SYMBOL] = frame
        with patch.object(market, '_metadata', return_value=data):
            with self.assertRaisesRegex(RuntimeError, 'Future'):
                market.history('20261119')
            frame['dates'] = ['20261118']
            self.assertEqual(market.history('20261119')[SYMBOL], [])

    def test_corporate_action_is_not_silently_ignored(self):
        market = QmtMarket.__new__(QmtMarket)
        with patch.object(market, '_metadata', return_value={'actions': {SYMBOL: ['20261120']}}):
            with self.assertRaisesRegex(RuntimeError, 'CORPORATE_ACTION'):
                market.check_actions([SYMBOL], '20261119', '20261120')

    def test_date_formats_and_explicit_units(self):
        self.assertEqual(normalize_date(NOW), '20261120')
        self.assertEqual(normalize_date('20261120'), '20261120')
        with self.assertRaises(ValueError):
            normalize_date('20260230')
        with self.assertRaises(ValueError):
            Model(100000, 0, 100)


class FakeMarket:
    def __init__(self):
        self.details = {}
        self.now = NOW
        self.volume = 100000
        self.history_calls = []
        self.action_calls = []

    def calendar(self, today):
        days = ['20261119', '20261120', '20261123', '20261124',
                '20261125', '20261126', '20261127']
        return [day for day in days if day <= today]

    def history(self, previous_day):
        self.history_calls.append(previous_day)
        prices = [100 * 1.001 ** i * (1.002 if i % 2 else 1) for i in range(120)]
        return {symbol: prices for symbol in strategy.ETF_UNIVERSE}

    def check_actions(self, symbols, start, end):
        self.action_calls.append((symbols, start, end))

    def quotes(self, symbols, model):
        return {symbol: quote(self.now, self.volume, symbol=symbol,
                              bids=((1999, 1000000),), asks=((2001, 1000000),))
                for symbol in symbols}


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'paper.sqlite3'
        self.model = Model(100000000, 100, 100, participation_bps=1000)
        self.ledger = Ledger(self.path, self.model, strategy._strategy_fingerprint())
        self.addCleanup(lambda: self.ledger.close())
        self.market = FakeMarket()
        self.rotation = Rotation(self.ledger, self.market)
        self.ledger.recover(NOW)

    def step(self, stamp, volume):
        self.market.now, self.market.volume = stamp, volume
        self.rotation.step(stamp)

    def test_full_workflow_survives_weekend_and_preserves_five_day_cycle(self):
        self.step(NOW, 100000)
        self.assertEqual(self.market.history_calls, ['20261119'])
        self.assertEqual(self.ledger.state['last_signal_day'], '20261120')
        self.step(NOW + 2000, 1100000)
        self.step(NOW + 4000, 2100000)
        self.assertTrue(self.ledger.state['positions'])
        positions = copy.deepcopy(self.ledger.state['positions'])
        cash = self.ledger.state['cash']
        self.ledger.close()
        self.ledger = Ledger(self.path, self.model, strategy._strategy_fingerprint())
        monday = NOW + 3 * 86400000
        self.ledger.recover(monday)
        self.rotation = Rotation(self.ledger, self.market)
        self.step(monday, 100000)
        self.assertEqual(self.ledger.state['cash'], cash)
        for symbol, position in positions.items():
            self.assertEqual(self.ledger.state['positions'][symbol]['quantity'], position['quantity'])
            self.assertEqual(self.ledger.state['positions'][symbol]['available'], position['quantity'])
        self.assertEqual(self.ledger.state['last_signal_day'], '20261120')
        self.step(NOW + 7 * 86400000, 100000)
        self.assertEqual(self.ledger.state['last_signal_day'], '20261127')
        self.assertEqual(self.market.history_calls, ['20261119', '20261126'])
        self.assertEqual(self.ledger.state['anchor'], '20261120')

    def test_stale_data_never_places_orders(self):
        self.market.now = NOW - 20000
        self.rotation.step(NOW)
        self.assertEqual(self.ledger.state['orders'], [])
        self.assertIsNone(self.ledger.state['plan'])

    def test_receive_clock_is_used_after_slow_market_queries(self):
        self.rotation.clock = lambda: NOW + 20000
        self.step(NOW, 100000)
        self.assertEqual(self.ledger.state['orders'], [])
        self.assertIsNone(self.ledger.state['plan'])

    def test_subscription_warmup_waits_without_orders_then_recovers(self):
        with patch.object(self.market, 'quotes', side_effect=MarketNotReady('waiting for subscription')):
            self.step(NOW, 100000)
        self.assertEqual(self.ledger.state['orders'], [])
        self.step(NOW + 2000, 100000)
        self.assertTrue(self.ledger.open_orders())
        self.assertIsNone(self.rotation.quote_wait_since)

    def test_missing_quotes_timeout_does_not_create_orders(self):
        with patch.object(self.market, 'quotes', side_effect=MarketNotReady('no quote')):
            self.step(NOW, 100000)
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                self.step(NOW + 301000, 100000)
        self.assertEqual(self.ledger.state['orders'], [])

    def test_no_trade_on_weekend_or_outside_window(self):
        self.step(NOW + 86400000, 100000)
        self.step(NOW + 7 * 3600000, 100000)
        self.assertEqual(self.ledger.state['orders'], [])
        self.assertEqual(self.market.history_calls, [])

    def test_failed_history_does_not_create_plan(self):
        with patch.object(self.market, 'history', return_value={}):
            with self.assertRaisesRegex(RuntimeError, 'history'):
                self.step(NOW, 100000)
        self.assertIsNone(self.ledger.state['plan'])
        self.assertEqual(self.ledger.state['orders'], [])

    def test_no_overspending_or_group_overallocation(self):
        self.ledger.model = replace(self.ledger.model, child_order_notional_cents=2500000)
        self.step(NOW, 100000)
        orders = self.ledger.open_orders()
        self.assertTrue(orders)
        self.assertTrue(all(order['quantity'] * order['limit'] // 10
                            <= self.model.child_order_notional_cents for order in orders))
        self.step(NOW + 2000, 1100000)
        self.step(NOW + 4000, 2100000)
        self.step(NOW + 6000, 3100000)
        self.assertTrue(any(order['status'] == 'FILLED' for order in self.ledger.state['orders']))
        self.assertTrue(any(order['status'] == 'OPEN' for order in self.ledger.state['orders']))
        exposures = {group: 0 for group in strategy.GROUP_BUDGETS}
        for order in orders:
            exposures[strategy.SYMBOL_TO_GROUP[order['symbol']]] += order['limit'] * order['quantity'] // 10
        for group, value in exposures.items():
            self.assertLessEqual(value, int(self.model.initial_cash_cents * strategy.GROUP_BUDGETS[group]))
        self.assertGreaterEqual(self.ledger.available_cash(), 0)

    def test_wide_spread_pauses_new_orders(self):
        self.market.quotes = lambda symbols, model: {
            symbol: quote(self.market.now, self.market.volume, symbol=symbol,
                          bids=((1990, 1000000),), asks=((2010, 1000000),))
            for symbol in symbols}
        self.step(NOW, 100000)
        self.assertEqual(self.ledger.state['orders'], [])
        self.assertIsNone(self.ledger.state['plan'])
        self.assertEqual(self.ledger.db.execute(
            "SELECT json_extract(body, '$.reason') FROM events WHERE kind='QUOTE_BLOCKED' "
            "ORDER BY id DESC LIMIT 1").fetchone()[0], 'spread_limit')

    def test_cli_init_and_report_need_no_qmt_or_trader(self):
        path = Path(self.temp.name) / 'cli.sqlite3'
        log = Path(self.temp.name) / 'qmt.log'
        log.write_text("ETF100_PAPER_DEAL_CALLBACK: {'m_nVolume':100}\n", encoding='utf-8')
        with patch('builtins.print') as output, patch(
                'paper_trading.run_local_paper.QmtMarket',
                side_effect=AssertionError('QMT must not be accessed')):
            main(['--init', '--db', str(path), '--capital', '100000',
                  '--depth-unit', '100', '--volume-unit', '100'])
            main(['--report', '--db', str(path)])
            main(['--import-qmt-log', str(log), '--db', str(path)])
        self.assertTrue(path.exists())
        self.assertIn('LOCAL_SIMULATION_ONLY', str(output.call_args_list))
        report = read_report(path)
        self.assertEqual(report['broker_log_rows'], 1)
        self.assertEqual(report['cash_cents'], 10000000)
        self.assertEqual(report['filled_shares'], 0)


if __name__ == '__main__':
    unittest.main()
