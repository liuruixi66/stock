import tempfile
import time
import unittest
import importlib
import importlib.util
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pandas as pd

from paper_trading.local_paper import CHINA, Ledger, Model, Quote
from paper_trading.run_k9_factor_paper import (
    XtDataMarket,
    K9Rotation,
    create_model,
    load_model,
    quote_is_actionable,
    read_report,
)


NOW = int(datetime(2026, 11, 20, 10, 0, tzinfo=CHINA).timestamp() * 1000)


def _stall_signal_download(*args):
    time.sleep(30)


def strategy_module(test_case):
    module_name = 'paper_trading.k9_factor_paper'
    test_case.assertIsNotNone(
        importlib.util.find_spec(module_name), 'K9 diagnostic strategy module is missing')
    return importlib.import_module(module_name)


class K9SignalTests(unittest.TestCase):
    def test_qmt_date_parser_accepts_exchange_dates_and_epoch_milliseconds(self):
        strategy = strategy_module(self)

        self.assertEqual(strategy.normalize_bar_date('20261130'), '20261130')
        self.assertEqual(strategy.normalize_bar_date('20261130150000'), '20261130')
        self.assertEqual(strategy.normalize_bar_date(1796022000000), '20261130')

    def test_robust_z_clips_extreme_cross_sectional_outlier(self):
        values = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0, 1000.0])

        result = strategy_module(self).robust_z(values)

        self.assertTrue(result.isna().equals(values.isna()))
        self.assertTrue((result.diff().dropna() > 0).all())
        self.assertLess(result.iloc[-1], 3.0)

    def test_k9_score_uses_fixed_factor_directions_and_equal_weights(self):
        strategy = strategy_module(self)
        raw = {
            factor: pd.Series([1.0, 2.0, 3.0, 4.0, 5.0], index=list('ABCDE'))
            * strategy.FACTOR_DIRECTIONS[factor]
            for factor in strategy.FACTORS
        }

        scores = strategy.cross_sectional_score(raw)

        self.assertEqual(list(scores.index), list('ABCDE'))
        self.assertTrue((scores.diff().dropna() > 0).all())

    def test_event_selection_limits_replacements_and_keeps_ranked_existing_holding(self):
        scores = {f'S{i:02d}': float(i) for i in range(10)}

        selected = strategy_module(self).choose_targets(
            scores, {'S00', 'S01'}, top_n=2)

        self.assertEqual(selected, {'S01', 'S09'})

    def test_allocation_respects_exposure_cash_and_whole_lots(self):
        selected = ['A', 'B', 'C', 'EXPENSIVE']
        prices = {'A': 10_000, 'B': 10_000, 'C': 10_000, 'EXPENSIVE': 200_000}

        targets = strategy_module(self).allocate_shares(
            selected, prices, equity_cents=10_000_000,
            budget_bps=5000, target_count=4)

        self.assertTrue(all(quantity % 100 == 0 for quantity in targets.values()))
        gross_cents = sum(prices[symbol] * quantity // 10
                          for symbol, quantity in targets.items())
        self.assertLessEqual(gross_cents, 5_000_000)
        self.assertEqual(targets['EXPENSIVE'], 0)

    def test_daily_bars_build_only_dynamic_non_st_risk_pool(self):
        strategy = strategy_module(self)
        dates = pd.bdate_range('2026-01-01', periods=strategy.HISTORY_COUNT).strftime('%Y%m%d')
        bars = {}
        names = {}
        for index in range(30):
            symbol = f'{index + 1:06d}.SZ'
            names[symbol] = 'ST sample' if index == 0 else 'sample'
            time_index = pd.Series(range(len(dates)), dtype='float64')
            close = (10 + index / 10) * (1 + 0.0002 * (index + 1)) ** time_index
            close *= 1 + 0.002 * (time_index % (index % 5 + 2))
            previous = close.shift(1).fillna(close.iloc[0])
            opening = previous * (1 + 0.001 * ((time_index % 3) - 1))
            bars[symbol] = pd.DataFrame({
                'open': opening.to_numpy(), 'high': (close * 1.01).to_numpy(),
                'low': (close * 0.99).to_numpy(), 'close': close.to_numpy(),
                'preClose': previous.to_numpy(), 'amount': [30_000_000 + index * 1000] * len(dates),
            }, index=dates)
        bars['688001.SH'] = bars['000030.SZ'].copy()
        names['688001.SH'] = 'excluded board'

        data, latest = strategy.assemble_factor_data(bars, names)
        scores, factor_values = strategy.score_latest(data, names)

        self.assertEqual(latest, dates[-1])
        self.assertEqual(len(data['pool'].iloc[-1][data['pool'].iloc[-1]]), 29)
        self.assertNotIn('000001.SZ', scores)
        self.assertNotIn('688001.SH', scores)
        self.assertGreaterEqual(len(scores), 25)
        self.assertEqual(set(factor_values), set(strategy.FACTORS))


class XtDataAdapterTests(unittest.TestCase):
    def test_partial_subscription_retries_failed_symbol_and_keeps_successes(self):
        fake = Mock()
        fake.subscribe_quote.side_effect = [-1, 42, 43]
        fake.get_full_tick.return_value = {}
        market = XtDataMarket(fake, partial_quotes=True)
        market.quotes(['A', 'B'], create_model(100_000))
        fake.get_full_tick.assert_called_once_with(['B'])
        market.quotes(['A', 'B'], create_model(100_000))
        fake.get_full_tick.assert_called_with(['A', 'B'])
        self.assertEqual(market.subscriptions, {'A': 43, 'B': 42})
        fake.subscribe_quote.side_effect = [-1]
        from paper_trading.internal_feed import MarketNotReady
        with self.assertRaises(MarketNotReady):
            XtDataMarket(fake).quotes(['A'], create_model(100_000))

    def test_k9_ledger_persists_separate_cost_model_and_report(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'k9_factor_diagnostic.sqlite3'
        model = create_model(100_000)
        ledger = Ledger(path, model, 'k9-ledger-test')
        self.addCleanup(ledger.close)

        restored = load_model(path)
        report = read_report(path)

        self.assertEqual(restored.initial_cash_cents, 10_000_000)
        self.assertEqual(restored.sell_tax_bps, 5)
        self.assertEqual(report['strategy'], 'equal_weight_k9_diagnostic')
        self.assertEqual(report['cash_cents'], 10_000_000)

    def test_xtdata_units_and_fresh_quote_gate_are_explicit(self):
        class FakeXtData:
            def __init__(self):
                self.subscribed = []
                self.unsubscribed = []

            def subscribe_quote(self, symbol, period):
                self.subscribed.append((symbol, period))
                return len(self.subscribed)

            def get_instrument_detail(self, symbol):
                return {'DownStopPrice': 9.0, 'UpStopPrice': 11.0, 'PriceTick': 0.01}

            def get_full_tick(self, symbols):
                return {symbol: {
                    'time': NOW, 'lastPrice': 10.0, 'volume': 12, 'pvolume': 1200,
                    'bidPrice': [9.99, 0, 0, 0, 0], 'askPrice': [10.01, 0, 0, 0, 0],
                    'bidVol': [10, 0, 0, 0, 0], 'askVol': [12, 0, 0, 0, 0],
                    'stockStatus': 13,
                } for symbol in symbols}

        fake = FakeXtData()
        market = XtDataMarket(fake)
        model = create_model(100_000)
        quotes = market.quotes(['000001.SZ'], model)

        quote = quotes['000001.SZ']
        self.assertEqual(quote.volume, 1200)
        self.assertEqual(quote.bids[0][1], 1000)
        self.assertTrue(quote_is_actionable(quote, NOW, model))
        self.assertEqual(fake.subscribed, [('000001.SZ', 'tick')])

    def test_xtdata_corporate_action_query_requires_a_valid_empty_result(self):
        class FakeXtData:
            def __init__(self):
                self.response = pd.DataFrame()
                self.calls = []

            def get_divid_factors(self, symbol, start_time='', end_time=''):
                self.calls.append((symbol, start_time, end_time))
                return self.response

        fake = FakeXtData()
        market = XtDataMarket(fake)
        market.check_actions(['000001.SZ'], '20261119', '20261120')
        self.assertEqual(fake.calls, [('000001.SZ', '20261119', '20261120')])

        fake.response = pd.DataFrame({'cash_dividend': [0.5]}, index=['20261120'])
        with self.assertRaisesRegex(RuntimeError, 'CORPORATE_ACTION_RECONCILIATION_REQUIRED'):
            market.check_actions(['000001.SZ'], '20261119', '20261120')

        fake.response = None
        with self.assertRaisesRegex(RuntimeError, 'corporate-action query failed'):
            market.check_actions(['000001.SZ'], '20261119', '20261120')


class K9RotationTests(unittest.TestCase):
    @staticmethod
    def _quote(symbol):
        return Quote(symbol, NOW, 10_000, 100_000, ((9_990, 100_000),),
                     ((10_010, 100_000),), 9_000, 11_000, 10)

    def _rotation(self, selected, positions=None, capital=100_000, rotation_type=K9Rotation):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.sqlite3'
        ledger = Ledger(self.path, create_model(capital), 'k9-partial-quotes-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        ledger.heartbeat(NOW, '20261120')
        with ledger.transaction():
            ledger.state['actions_checked'] = '20261120'
            for symbol, quantity in (positions or {}).items():
                ledger.state['cash'] -= quantity * 1000
                ledger.state['positions'][symbol] = {
                    'quantity': quantity, 'available': quantity, 'cost': quantity * 1000,
                }
                ledger.state['marks'][symbol] = {'price': 10_000, 'timestamp': NOW - 60_000}
        self.now = NOW
        self.quotes = {}
        self.market = Mock()
        self.market.calendar.return_value = ['20261119', '20261120']
        self.market.quotes.side_effect = lambda symbols, model: {
            s: self.quotes[s] for s in symbols if s in self.quotes}
        rotation = rotation_type(ledger, self.market, clock=lambda: self.now)
        rotation.day = '20261120'
        rotation.signal = {
            'day': '20261120', 'previous_day': '20261119', 'selected': selected,
        }
        return rotation, ledger

    def test_partial_quotes_keep_held_shares_and_skip_only_untradable_names(self):
        rotation, ledger = self._rotation(list('ABCDEFG'), {'C': 300, 'OLD': 400})
        self.quotes = {
            'B': replace(self._quote('B'), timestamp=NOW - 10_001),
            'C': replace(self._quote('C'), last=9_000, bids=(), asks=((9_000, 10000),)),
            'D': replace(self._quote('D'), halted=True),
            'E': replace(self._quote('E'), asks=()),
            'F': replace(self._quote('F'), last=9_000, bids=()),
        }
        rotation.step(NOW)
        self.assertIsNone(ledger.state['plan'])
        self.quotes['A'] = self._quote('A')
        rotation.step(NOW)
        self.assertEqual([(o['symbol'], o['side']) for o in ledger.open_orders()], [('A', 'BUY')])
        targets = ledger.state['plan']['targets']
        self.assertEqual(targets['C'], 300)
        self.assertTrue(all(targets[s] == 0 for s in 'BDEFG'))
        self.assertEqual(ledger.state['positions']['OLD']['quantity'], 400)
        self.now += 2_000
        self.quotes['OLD'] = replace(self._quote('OLD'), timestamp=self.now)
        rotation.step(self.now)
        self.assertEqual([(o['symbol'], o['side']) for o in ledger.open_orders()],
                         [('A', 'BUY'), ('OLD', 'SELL')])

    def test_late_quote_after_restart_uses_original_budget_once(self):
        rotation, ledger = self._rotation(['A', 'B'] + [str(i) for i in range(48)],
                                         capital=1_000_000)
        self.quotes = {'A': self._quote('A')}
        rotation.step(NOW)
        self.assertEqual(ledger.state['plan']['targets']['A'], 900)
        ledger.close()
        self.now += 2_000
        ledger = Ledger(self.path, create_model(1_000_000), 'k9-partial-quotes-test')
        self.addCleanup(ledger.close)
        ledger.recover(self.now)
        with ledger.transaction():
            ledger.state['cash'] += 10_000_000
        rotation = K9Rotation(ledger, self.market, clock=lambda: self.now)
        self.quotes = {'A': replace(self._quote('A'), timestamp=self.now, last=9_500),
                       'B': replace(self._quote('B'), timestamp=self.now)}
        rotation.step(self.now)
        rotation.step(self.now)
        self.assertEqual([ledger.state['plan']['targets'][s] for s in 'AB'], [900, 900])
        self.assertEqual([(o['symbol'], o['status']) for o in ledger.state['orders']],
                         [('A', 'CANCELLED'), ('A', 'OPEN'), ('B', 'OPEN')])
        self.assertEqual(ledger.db.execute(
            "SELECT count(*) FROM events WHERE kind='PLAN'").fetchone()[0], 1)

    def test_deferred_candidate_hitting_upper_limit_stays_excluded(self):
        rotation, ledger = self._rotation(['A', 'B'])
        self.quotes = {'A': self._quote('A')}
        rotation.step(NOW)
        self.quotes['B'] = replace(self._quote('B'), last=11_000, asks=())
        rotation.step(NOW)
        self.now += 2_000
        self.quotes['B'] = replace(self._quote('B'), timestamp=self.now)
        rotation.step(self.now)
        self.assertEqual(ledger.state['k9_limit_up']['symbols'], ['B'])
        self.assertEqual(ledger.state['plan']['targets']['B'], 0)
        self.assertEqual([o['symbol'] for o in ledger.state['orders']], ['A'])

    def test_locked_down_buy_cannot_match_even_if_asks_are_available(self):
        rotation, ledger = self._rotation(['A'])
        self.quotes = {'A': self._quote('A')}
        rotation.step(NOW)
        for i in range(1, 4):
            self.now = NOW + i * 2_000
            self.quotes['A'] = replace(self._quote('A'), timestamp=self.now, last=9_000,
                                       volume=100_000 * (1 + i), bids=(), asks=((9_000, 100_000),))
            rotation.step(self.now)
        self.assertFalse(ledger.state['positions'])

    def test_waiting_signal_is_not_carried_over_to_next_session(self):
        rotation, ledger = self._rotation(['A'])
        rotation.signal['day'] = rotation.day = '20261119'
        rotation.signal_worker = Mock()
        rotation.signal_worker.poll.return_value = None
        self.quotes = {'A': self._quote('A')}
        rotation.step(NOW)
        self.assertIsNone(ledger.state['plan'])
        self.assertFalse(ledger.state['orders'])

    def test_transformer_reference_cap_applies_to_late_candidates(self):
        from paper_trading.run_transformer_paper import TransformerRotation
        rotation, ledger = self._rotation(['A', 'B'], rotation_type=TransformerRotation)
        with ledger.transaction():
            ledger.state['transformer_reference'] = {
                'day': '20261120', 'prices': {'A': 10.0, 'B': 9.5}}
        self.quotes = {'A': self._quote('A')}
        rotation.step(NOW)
        self.assertEqual([o['symbol'] for o in ledger.open_orders()], ['A'])
        self.quotes['B'] = self._quote('B')
        rotation.step(NOW)
        self.assertGreater(ledger.state['plan']['targets']['B'], 0)
        self.assertEqual([o['symbol'] for o in ledger.open_orders()], ['A'])

    def test_restart_before_plan_keeps_only_a_matching_daily_selection(self):
        strategy = strategy_module(self)
        rotation, ledger = self._rotation(['A', 'B'])
        worker = Mock()
        worker.poll.return_value = None
        signal = dict(previous_day='20261119', strategy_version=strategy.STRATEGY_VERSION,
                      strategy=strategy.STRATEGY_LABEL, selected=['A', 'B'])
        for stamp, record in [
            (NOW - 86_400_000, signal), (NOW, dict(signal, previous_day='20261118')),
            (NOW, dict(signal, strategy_version='another-version')),
        ]:
            with ledger.transaction():
                ledger.event(stamp, 'SIGNAL', record)
            restarted = K9Rotation(ledger, self.market, clock=lambda: NOW, signal_worker=worker)
            restarted.step(NOW)
            self.assertIsNone(restarted.signal)
        worker.reset_mock()
        with ledger.transaction():
            ledger.event(NOW, 'SIGNAL', signal)
        ledger.recover(NOW)
        self.quotes['A'] = self._quote('A')
        restarted = K9Rotation(ledger, self.market, clock=lambda: NOW, signal_worker=worker)
        restarted.step(NOW)
        worker.poll.assert_not_called()
        self.assertEqual(ledger.state['plan']['targets'], {'A': 100, 'B': 0})

    def test_pending_cash_and_unavailable_exit_both_reduce_buying_power(self):
        # 50k exposure minus a 47k suspended position and a 2k pending slot
        # leaves just 1k, less than one lot including the limit-price buffer.
        rotation, ledger = self._rotation(['A', 'B'], {'OLD': 4700})
        self.quotes = {'A': self._quote('A')}
        rotation.step(NOW)
        self.assertGreater(ledger.state['plan']['targets']['A'], 0)
        self.assertFalse(ledger.open_orders())
        self.quotes['OLD'] = self._quote('OLD')
        rotation.step(NOW)
        self.assertEqual([(o['symbol'], o['side']) for o in ledger.open_orders()], [('OLD', 'SELL')])
        for i in range(1, 3):
            self.now = NOW + i * 2000
            self.quotes['OLD'] = replace(self._quote('OLD'), timestamp=self.now,
                                          volume=100_000 + i * 500_000)
            rotation.step(self.now)
        self.assertNotIn('OLD', ledger.state['positions'])
        self.assertEqual([(o['symbol'], o['side']) for o in ledger.open_orders()], [('A', 'BUY')])
        for i in range(3, 5):
            self.now = NOW + i * 2000
            self.quotes['A'] = replace(self._quote('A'), timestamp=self.now,
                                      volume=100_000 + i * 100_000)
            rotation.step(self.now)
        self.assertEqual(ledger.state['positions']['A']['quantity'], 100)
        self.assertEqual(ledger.available_shares('A'), 0)
        self.assertGreater(ledger.available_cash(), 200_000)

    def test_blocked_spread_does_not_release_pending_until_next_good_tick(self):
        rotation, ledger = self._rotation(['A', 'B'])
        self.quotes = {'A': self._quote('A'),
                       'B': replace(self._quote('B'), bids=((9_800, 100_000),))}
        rotation.step(NOW)
        self.assertEqual(ledger.state['plan']['targets']['B'], 0)
        self.quotes['B'] = self._quote('B')
        rotation.step(NOW)
        self.assertEqual([o['symbol'] for o in ledger.open_orders()], ['A'])
        self.now += 2_000
        self.quotes['B'] = replace(self._quote('B'), timestamp=self.now)
        rotation.step(self.now)
        self.assertEqual([o['symbol'] for o in ledger.open_orders()], ['A', 'B'])

    def test_limit_up_is_excluded_for_the_day_without_blocking_other_targets(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'ledger.sqlite3'
        model = create_model(100_000)
        fingerprint = 'k9-limit-up-test'
        with self.subTest('observe limit-up while waiting for another candidate'):
            ledger = Ledger(path, model, fingerprint)
            try:
                ledger.recover(NOW)
                ledger.heartbeat(NOW, '20261120')
                rotation = K9Rotation(ledger, object())
                rotation.signal = {
                    'day': '20261120', 'previous_day': '20261119', 'selected': ['A', 'B'],
                }
                limit_up = replace(self._quote('B'), last=11_000,
                                   bids=((11_000, 100_000),), asks=())
                rotation._prepare_plan(NOW, {'B': limit_up})
                self.assertIsNone(ledger.state['plan'])
            finally:
                ledger.close()

        ledger = Ledger(path, model, fingerprint)
        self.addCleanup(ledger.close)
        rotation = K9Rotation(ledger, object())
        rotation.signal = {
            'day': '20261120', 'previous_day': '20261119', 'selected': ['A', 'B'],
        }
        rotation._prepare_plan(NOW, {'A': self._quote('A'), 'B': self._quote('B')})

        expected = strategy_module(self).allocate_shares(
            ['A'], {'A': 10_000}, model.initial_cash_cents, target_count=2,
            minimum_fee_cents=model.minimum_fee_cents)
        self.assertEqual(ledger.state['plan']['targets'], expected)
        self.assertGreater(expected['A'], 0)

    def test_limit_up_tick_revokes_a_pending_buy_before_matching(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ledger = Ledger(Path(directory.name) / 'ledger.sqlite3', create_model(100_000),
                        'k9-limit-up-order-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        ledger.heartbeat(NOW, '20261120')
        ledger.set_plan(NOW, {'A': 100, 'B': 100}, {'A': 0.005, 'B': 0.005})
        ledger.submit(NOW, 'B', 'BUY', 100, 11_000, 10_000, 10)
        stamp = NOW + 2_000
        quotes_by_symbol = {
            'A': replace(self._quote('A'), timestamp=stamp),
            'B': replace(self._quote('B'), timestamp=stamp, last=11_000,
                         bids=((10_990, 100_000),), asks=((11_000, 100_000),)),
        }

        class Market:
            def calendar(self, today):
                return ['20261119', today]

            def check_actions(self, *args):
                return None

            def quotes(self, symbols, model):
                return quotes_by_symbol

        K9Rotation(ledger, Market(), clock=lambda: stamp).step(stamp)

        self.assertEqual(ledger.state['orders'][0]['status'], 'CANCELLED')
        self.assertEqual(ledger.state['plan']['targets']['B'], 0)
        self.assertEqual([o['symbol'] for o in ledger.open_orders()], ['A'])

    def test_uncompleted_liquidation_blocks_buys_and_exposure_includes_positions(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        model = create_model(100_000, child_order_notional_cny=100_000)
        ledger = Ledger(Path(directory.name) / 'ledger.sqlite3', model,
                        'k9-uncompleted-sell-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        ledger.heartbeat(NOW, '20261120')
        with ledger.transaction():
            ledger.state['cash'] = 5_000_000
            ledger.state['positions']['OLD'] = {
                'quantity': 5_000, 'available': 5_000, 'cost': 5_000_000,
            }
            ledger.state['marks']['OLD'] = {'price': 10_000, 'timestamp': NOW}
        ledger.set_plan(NOW, {'OLD': 0, 'NEW': 5_000}, {'OLD': 0.0, 'NEW': 0.005})

        K9Rotation(ledger, object(), clock=lambda: NOW)._orders(
            NOW, {'NEW': self._quote('NEW')})

        self.assertFalse([order for order in ledger.state['orders']
                          if order['side'] == 'BUY'])

    def test_open_buy_orders_reserve_the_shared_exposure_budget(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        model = create_model(100_000, child_order_notional_cny=100_000)
        ledger = Ledger(Path(directory.name) / 'ledger.sqlite3', model,
                        'k9-open-buy-exposure-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        ledger.heartbeat(NOW, '20261120')
        ledger.set_plan(NOW, {'A': 3_000, 'B': 3_000}, {'A': 0.3, 'B': 0.3})

        K9Rotation(ledger, object(), clock=lambda: NOW)._orders(
            NOW, {'A': self._quote('A'), 'B': self._quote('B')})

        buy_orders = [order for order in ledger.state['orders'] if order['side'] == 'BUY']
        reserved = sum(order['limit'] * order['remaining'] // 10 for order in buy_orders)
        self.assertLessEqual(reserved, model.initial_cash_cents * 5_000 // 10_000)

    def test_cancelled_sell_is_retried_and_then_releases_buy(self):
        rotation, ledger = self._rotation(['A'], {'OLD': 100})
        self.quotes = {'A': self._quote('A'), 'OLD': self._quote('OLD')}
        rotation.step(self.now)
        self.assertEqual([(o['symbol'], o['side'], o['status'])
                          for o in ledger.state['orders']], [('OLD', 'SELL', 'OPEN')])
        self.assertFalse([o for o in ledger.state['orders'] if o['side'] == 'BUY'])

        self.now += 300_001
        self.quotes = {s: replace(q, timestamp=self.now) for s, q in self.quotes.items()}
        rotation.step(self.now)
        # The 5-minute gap blocks matching, and the timed-out sell is cancelled.
        self.assertEqual([(o['symbol'], o['side'], o['status'])
                          for o in ledger.state['orders']], [('OLD', 'SELL', 'CANCELLED')])

        # The very next live quote retries the cancelled sell once.
        self.now += 2_000
        self.quotes = {s: replace(q, timestamp=self.now, volume=200_000)
                       for s, q in self.quotes.items()}
        rotation.step(self.now)
        self.assertEqual([(o['symbol'], o['side'], o['status'])
                          for o in ledger.state['orders']],
                         [('OLD', 'SELL', 'CANCELLED'), ('OLD', 'SELL', 'OPEN')])

        # A fill after the latency window releases the buy capacity.
        for volume in (300_000, 400_000):
            self.now += 2_000
            self.quotes = {s: replace(q, timestamp=self.now, volume=volume)
                           for s, q in self.quotes.items()}
            rotation.step(self.now)
        self.assertNotIn('OLD', ledger.state['positions'])
        self.assertEqual([(o['symbol'], o['side']) for o in ledger.open_orders()],
                         [('A', 'BUY')])

    def test_cancelled_buy_is_retried_while_plan_is_active(self):
        rotation, ledger = self._rotation(['A'])
        self.quotes = {'A': self._quote('A')}
        rotation.step(self.now)
        self.assertEqual([(o['side'], o['status']) for o in ledger.state['orders']],
                         [('BUY', 'OPEN')])

        self.now += 300_001
        self.quotes = {'A': replace(self._quote('A'), timestamp=self.now)}
        rotation.step(self.now)
        self.assertEqual([(o['side'], o['status']) for o in ledger.state['orders']],
                         [('BUY', 'CANCELLED')])

        self.now += 2_000
        self.quotes = {'A': replace(self._quote('A'), timestamp=self.now,
                                    volume=200_000)}
        rotation.step(self.now)
        self.assertEqual([(o['side'], o['status']) for o in ledger.state['orders']],
                         [('BUY', 'CANCELLED'), ('BUY', 'OPEN')])


    def test_corporate_action_reconciliation_stops_before_creating_a_signal(self):
        class ActionMarket:
            def calendar(self, today):
                return ['20261119', '20261120']

            def check_actions(self, symbols, start, end):
                raise RuntimeError('CORPORATE_ACTION_RECONCILIATION_REQUIRED: 000001.SZ')

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ledger = Ledger(Path(directory.name) / 'ledger.sqlite3', create_model(100_000),
                        'k9-action-stop-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        rotation = K9Rotation(ledger, ActionMarket(), clock=lambda: NOW)

        with self.assertRaisesRegex(RuntimeError, 'CORPORATE_ACTION_RECONCILIATION_REQUIRED'):
            rotation.step(NOW)

        self.assertIsNone(ledger.state['plan'])
        self.assertFalse(ledger.state['orders'])

    def test_corporate_action_checks_start_after_each_holding_was_opened(self):
        class FakeXtData:
            def __init__(self):
                self.calls = []
                self.response = pd.DataFrame({'cash_dividend': [0.5]}, index=['20261120'])

            def get_divid_factors(self, symbol, start_time='', end_time=''):
                self.calls.append((symbol, start_time, end_time))
                return self.response

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ledger = Ledger(Path(directory.name) / 'ledger.sqlite3', create_model(100_000),
                        'k9-action-window-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        ledger.heartbeat(NOW, '20261120')
        with ledger.transaction():
            ledger.state['cash'] = 9_900_000
            ledger.state['positions']['000001.SZ'] = {
                'quantity': 100, 'available': 100, 'cost': 100_000,
            }
            ledger.state['marks']['000001.SZ'] = {'price': 10_000, 'timestamp': NOW}
            ledger.event(NOW, 'FILL', {
                'symbol': '000001.SZ', 'side': 'BUY', 'quantity': 100,
            })
        fake = FakeXtData()
        rotation = K9Rotation(ledger, XtDataMarket(fake), clock=lambda: NOW)

        rotation._check_actions('20261120')

        self.assertEqual(fake.calls, [])
        fake.response = pd.DataFrame({'cash_dividend': [0.5]}, index=['20261123'])
        with self.assertRaisesRegex(RuntimeError, 'CORPORATE_ACTION_RECONCILIATION_REQUIRED'):
            rotation._check_actions('20261123')
        self.assertEqual(fake.calls, [('000001.SZ', '20261121', '20261123')])

    def test_stalled_signal_worker_times_out_and_can_restart(self):
        from unittest.mock import patch

        from paper_trading import run_k9_factor_paper as runner
        from paper_trading.internal_feed import MarketNotReady

        with tempfile.TemporaryDirectory() as directory:
            worker = runner.SignalWorker(Path(directory) / 'worker.log')
            try:
                with patch.object(runner, '_prepare_signal_in_child', _stall_signal_download), \
                        patch.object(runner, 'SIGNAL_TIMEOUT_SECONDS', 0):
                    self.assertIsNone(worker.poll('20261119', set()))
                    with self.assertRaisesRegex(MarketNotReady, 'timed out'):
                        worker.poll('20261119', set())
                    self.assertIsNone(worker.poll('20261119', set()))
            finally:
                worker.close()

    def test_missing_daily_history_still_marks_existing_holdings_from_ticks(self):
        from paper_trading.internal_feed import MarketNotReady

        symbol = '000001.SZ'
        quote = self._quote(symbol)

        class MarketWithoutHistory:
            def calendar(self, today):
                return ['20261119', '20261120']

            def check_actions(self, symbols, start, end):
                return None

            def history(self, previous_day):
                raise MarketNotReady('K9 daily history unavailable')

            def quotes(self, requested, _model):
                return {symbol: quote} if symbol in requested else {}

        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory) / 'ledger.sqlite3', create_model(100_000),
                            'k9-history-unavailable-test')
            try:
                ledger.recover(NOW)
                ledger.heartbeat(NOW, '20261120')
                with ledger.transaction():
                    ledger.state['positions'][symbol] = {
                        'quantity': 100, 'available': 100, 'cost': 100_000,
                    }
                    ledger.event(NOW, 'FILL', {'symbol': symbol, 'side': 'BUY', 'quantity': 100})
                rotation = K9Rotation(ledger, MarketWithoutHistory(), clock=lambda: NOW)
                rotation.step(NOW)
                rotation.step(NOW + 2_000)

                self.assertEqual(ledger.state['marks'].get(symbol),
                                 {'price': quote.last, 'timestamp': NOW})
                self.assertTrue(ledger.db.execute('SELECT 1 FROM daily_nav').fetchone())
                self.assertIsNone(ledger.state['plan'])
            finally:
                ledger.close()

    def test_one_signal_creates_a_funded_multi_stock_local_plan(self):
        import json
        from unittest.mock import patch

        from paper_trading import k9_factor_paper as strategy

        symbols = [f'{index + 1:06d}.SZ' for index in range(30)]
        dates = pd.bdate_range(end='2026-11-19', periods=strategy.HISTORY_COUNT).strftime('%Y%m%d')
        bars, names = {}, {symbol: 'sample' for symbol in symbols}
        timeline = pd.Series(range(len(dates)), dtype='float64')
        for index, symbol in enumerate(symbols):
            close = (10 + index / 10) * (1 + 0.0002 * (index + 1)) ** timeline
            close *= 1 + 0.002 * (timeline % (index % 5 + 2))
            previous = close.shift(1).fillna(close.iloc[0])
            opening = previous * (1 + 0.001 * ((timeline % 3) - 1))
            bars[symbol] = pd.DataFrame({
                'open': opening.to_numpy(), 'high': (close * 1.01).to_numpy(),
                'low': (close * 0.99).to_numpy(), 'close': close.to_numpy(),
                'preClose': previous.to_numpy(), 'amount': [30_000_000] * len(dates),
            }, index=dates)

        class FakeMarket:
            def __init__(self):
                self.names = dict(names)

            def calendar(self, today):
                return ['20261119', '20261120']

            def check_actions(self, symbols, start, end):
                return None

            def refresh_universe(self):
                return symbols, names

            def history(self, previous_day):
                return bars, dict(names)

            def quotes(self, requested, _model):
                return {symbol: Quote(
                    symbol, NOW, 10_000, 100_000, ((9_990, 100_000),),
                    ((10_010, 100_000),), 9_000, 11_000, 10,
                ) for symbol in requested}

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        model = create_model(100_000)
        ledger = Ledger(Path(directory.name) / 'ledger.sqlite3', model, 'k9-rotation-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        market = FakeMarket()
        rotation = K9Rotation(ledger, market, clock=lambda: NOW)

        with patch.object(strategy, 'TOP_N', 2):
            rotation.step(NOW)

        orders = [order for order in ledger.state['orders'] if order['side'] == 'BUY']
        self.assertEqual(len(orders), 2)
        self.assertTrue(all(order['quantity'] >= 100 and order['quantity'] % 100 == 0
                            for order in orders))
        self.assertTrue(all(order['quantity'] * order['limit'] // 10 <= 200_000
                            for order in orders))
        kinds = [row[0] for row in ledger.db.execute('SELECT kind FROM events')]
        self.assertIn('SIGNAL', kinds)
        self.assertIn('K9_TARGETS', kinds)
        self.assertEqual(ledger.state['plan']['day'], '20261120')


class CommissionRateTests(unittest.TestCase):
    def test_k9_commission_rate_and_rounding(self):
        model = create_model(100_000)
        self.assertEqual(model.fee(1_000_000), 500)
        self.assertEqual(model.fee(4_000_001), 601)
        self.assertEqual(model.fee(10_000_000), 1500)
        self.assertEqual(model.sell_tax(10_000_000), 5000)

    def test_existing_ledger_migrates_without_changing_holdings(self):
        from paper_trading.run_k9_factor_paper import migrate_commission
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite3'
            model = replace(create_model(100_000), commission_bps=2, sell_tax_bps=10)
            ledger = Ledger(path, model, 'test')
            cash = ledger.state['cash']
            with ledger.transaction():
                ledger.state['positions']['000001.SZ'] = {'quantity': 100, 'available': 100, 'cost': 100_000}
                ledger.event(NOW, 'FILL', {'fee_cents': 500, 'sell_tax_cents': 100})
            ledger.close()
            migrate_commission(path)
            updated = load_model(path)
            self.assertEqual(updated.commission_bps, 1.5)
            self.assertEqual(updated.sell_tax_bps, 5)
            ledger = Ledger(path, updated, 'test')
            try:
                self.assertEqual(ledger.state['cash'], cash)
                self.assertEqual(ledger.state['positions']['000001.SZ']['quantity'], 100)
                self.assertEqual(ledger.db.execute("SELECT body FROM events WHERE kind='FILL'").fetchone()[0], '{"fee_cents":500,"sell_tax_cents":100}')
                self.assertEqual(ledger.db.execute("SELECT count(*) FROM events WHERE kind='COMMISSION_CHANGE'").fetchone()[0], 1)
                self.assertEqual(ledger.db.execute("SELECT count(*) FROM events WHERE kind='SELL_TAX_CHANGE'").fetchone()[0], 1)
            finally:
                ledger.close()

    def test_tax_migration_is_atomic_and_rejects_open_orders(self):
        from paper_trading.run_k9_factor_paper import migrate_commission
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite3'
            model = replace(create_model(100_000), commission_bps=2, sell_tax_bps=10)
            ledger = Ledger(path, model, 'test')
            with ledger.transaction():
                ledger.state['orders'].append({'status': 'PARTIAL', 'side': 'SELL', 'symbol': '000001.SZ', 'remaining': 100})
            ledger.close()
            with self.assertRaisesRegex(RuntimeError, 'orders are open'):
                migrate_commission(path)
            unchanged = load_model(path)
            self.assertEqual((unchanged.commission_bps, unchanged.sell_tax_bps), (2, 10))

    def test_tax_only_migration_does_not_rewrite_historical_fills(self):
        from paper_trading.run_k9_factor_paper import migrate_commission
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'ledger.sqlite3'
            model = replace(create_model(100_000), sell_tax_bps=10)
            ledger = Ledger(path, model, 'test')
            ledger.close()
            migrate_commission(path)
            migrate_commission(path)
            updated = load_model(path)
            self.assertEqual(updated.sell_tax_bps, 5)
            ledger = Ledger(path, updated, 'test')
            try:
                self.assertEqual(ledger.db.execute("SELECT count(*) FROM events WHERE kind='SELL_TAX_CHANGE'").fetchone()[0], 1)
            finally:
                ledger.close()


class SellTaxTests(unittest.TestCase):
    def test_stock_sell_fill_records_and_deducts_sell_tax(self):
        self.assertIn('sell_tax_bps', Model.__dataclass_fields__)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'ledger.sqlite3'
        model = Model(
            initial_cash_cents=10_000_000, depth_unit=1, volume_unit=1,
            commission_bps=1.5, minimum_fee_cents=500, sell_tax_bps=5,
            slippage_bps=10, participation_bps=10000, depth_bps=10000,
            max_spread_bps=100, max_tick_jump_bps=1000,
        )
        ledger = Ledger(path, model, 'k9-tax-test')
        self.addCleanup(ledger.close)
        ledger.recover(NOW)
        ledger.heartbeat(NOW, '20261120')
        quote = Quote('000001.SZ', NOW, 10_000, 1_000, ((10_000, 10_000),),
                      ((10_001, 10_000),), 9_000, 11_000, 1)
        ledger.observe(quote, NOW)
        ledger.set_plan(NOW, {'000001.SZ': 100}, {'000001.SZ': 0.005})
        ledger.submit(NOW, '000001.SZ', 'BUY', 100, 10_050, 10_000)
        ledger.observe(replace(quote, timestamp=NOW + 2_000, volume=2_000), NOW + 2_000)
        ledger.observe(replace(quote, timestamp=NOW + 4_000, volume=3_000), NOW + 4_000)

        next_day = NOW + 3 * 24 * 60 * 60 * 1000
        ledger.heartbeat(next_day, '20261123')
        ledger.observe(replace(quote, timestamp=next_day), next_day)
        ledger.set_plan(next_day, {'000001.SZ': 0}, {'000001.SZ': 0.0})
        ledger.submit(next_day, '000001.SZ', 'SELL', 100, 9_990, 10_000)
        ledger.observe(replace(quote, timestamp=next_day + 2_000, volume=4_000), next_day + 2_000)
        ledger.observe(replace(quote, timestamp=next_day + 4_000, volume=5_000), next_day + 4_000)

        import json
        fills = [json.loads(row[0]) for row in ledger.db.execute(
            "SELECT body FROM events WHERE kind='FILL' ORDER BY id")]
        self.assertEqual(len(fills), 2)
        self.assertEqual(fills[0]['sell_tax_cents'], 0)
        self.assertEqual(fills[-1]['sell_tax_cents'], 50)
        self.assertNotIn('000001.SZ', ledger.state['positions'])


if __name__ == '__main__':
    unittest.main()
