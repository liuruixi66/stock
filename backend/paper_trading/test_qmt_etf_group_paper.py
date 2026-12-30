import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from paper_trading import qmt_etf_group_paper as paper
from research_backtest.qmt import etf_rotation_group_backtest as backtest


CHINA = timezone(timedelta(hours=8))


class FakeBroker:
    def __init__(self):
        self.now = datetime(2026, 11, 19, 10, 0, tzinfo=CHINA)
        self.clock = 100000.0
        self.cash = 1000000.0
        self.balance = 1000000.0
        self.positions = {}
        self.sellable = {}
        self.orders = []
        self.submissions = []
        self.quote_delay = 0
        self.last_history_query = None

    def advance(self, seconds=31):
        self.now += timedelta(seconds=seconds)
        self.clock += seconds

    def records(self, account_id, account_type, kind):
        if account_id != 'paper-account' or account_type != 'STOCK':
            raise AssertionError('unexpected account')
        if kind == 'ACCOUNT':
            return [SimpleNamespace(m_dBalance=self.balance, m_dAvailable=self.cash)]
        if kind == 'POSITION':
            return [
                SimpleNamespace(m_strInstrumentID=symbol.split('.')[0],
                                m_strExchangeID=symbol.split('.')[1],
                                m_nVolume=shares,
                                m_nCanUseVolume=self.sellable.get(symbol, shares))
                for symbol, shares in self.positions.items() if shares
            ]
        if kind == 'ORDER':
            return self.orders
        raise AssertionError('unexpected record type: ' + kind)

    def submit(self, op, order_type, account_id, symbol, price_type, limit,
               shares, strategy_name, quick_trade, tag, context):
        self.submissions.append((op, order_type, account_id, symbol, price_type,
                                 limit, shares, strategy_name, quick_trade, tag))
        code, exchange = symbol.split('.')
        order = SimpleNamespace(
            m_strRemark=tag, m_strInstrumentID=code, m_strExchangeID=exchange,
            m_nVolumeTotalOriginal=shares, m_nVolumeTraded=0, m_nOrderStatus=50,
            symbol=symbol, op=op, limit=limit,
        )
        self.orders.append(order)
        return 0

    def fill(self, index=-1, shares=None):
        order = self.orders[index]
        remaining = order.m_nVolumeTotalOriginal - order.m_nVolumeTraded
        quantity = remaining if shares is None else shares
        if not 0 < quantity <= remaining:
            raise AssertionError('invalid test fill')
        symbol = order.symbol
        direction = 1 if order.op == 23 else -1
        self.positions[symbol] = self.positions.get(symbol, 0) + direction * quantity
        self.sellable[symbol] = self.positions[symbol]
        self.cash -= direction * quantity * order.limit
        order.m_nVolumeTraded += quantity
        order.m_nOrderStatus = 56 if order.m_nVolumeTraded == order.m_nVolumeTotalOriginal else 55


class FakeContext:
    do_back_test = False
    trade_mode = 'simulation'
    period = '1m'
    barpos = 1

    def __init__(self, broker):
        self.broker = broker
        self.universe = None
        self.accountID = None
        self.quote_subscriptions = {}

    def set_account(self, account_id):
        self.accountID = account_id

    def set_universe(self, symbols):
        self.universe = symbols

    def is_last_bar(self):
        return True

    def get_bar_timetag(self, _bar):
        return int(self.broker.now.replace(second=0, microsecond=0).timestamp() * 1000)

    def get_market_data_ex(self, **kwargs):
        if kwargs['stock_code'] == [paper.REFERENCE_INDEX]:
            dates = pd.bdate_range(start=kwargs['start_time'], end=kwargs['end_time'][:8])
            return {paper.REFERENCE_INDEX: pd.DataFrame(
                {'close': [4000.0] * len(dates)}, index=dates.strftime('%Y%m%d'))}
        self.broker.last_history_query = kwargs
        dates = pd.bdate_range(end=kwargs['end_time'][:8], periods=120)
        closes = [100 * (1.001 ** i) * (1.002 if i % 2 else 1) for i in range(120)]
        return {symbol: pd.DataFrame({'close': closes}, index=dates.strftime('%Y%m%d'))
                for symbol in kwargs['stock_code']}

    def subscribe_quote(self, symbol, period, dividend_type):
        if period != 'tick' or dividend_type != 'none':
            raise AssertionError('unexpected quote subscription')
        self.quote_subscriptions[symbol] = len(self.quote_subscriptions) + 1
        return self.quote_subscriptions[symbol]

    def unsubscribe_quote(self, subscription):
        symbol = next(symbol for symbol, value in self.quote_subscriptions.items()
                      if value == subscription)
        del self.quote_subscriptions[symbol]

    def get_full_tick(self, symbols):
        timestamp = int((self.broker.now - timedelta(seconds=self.broker.quote_delay))
                        .timestamp() * 1000)
        return {symbol: {'lastPrice': 2.0, 'time': timestamp} for symbol in symbols
                if symbol in self.quote_subscriptions}


class PaperRotationTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.broker = FakeBroker()
        self.context = FakeContext(self.broker)
        broker = self.broker

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return broker.now.astimezone(tz) if tz else broker.now.replace(tzinfo=None)

        for name, value in {
            'PAPER_ACCOUNT_ID': 'paper-account',
            'PAPER_CLIENT_ROOT': os.path.dirname(sys.executable),
            'PAPER_LOCK_FILE': os.path.join(self.temp, 'paper.lock'),
            'PAPER_STATE_FILE': os.path.join(self.temp, 'paper.json'),
            'REBALANCE_ANCHOR_DATE': '',
            'STARTUP_WAIT_SECONDS': 0,
            'ENABLE_PAPER_ORDERS': True,
            '_paper_state': None,
            'datetime': FakeDatetime,
            'time': lambda: broker.clock,
            'get_trade_detail_data': broker.records,
            'passorder': broker.submit,
        }.items():
            self.stack.enter_context(patch.object(paper, name, value, create=True))
        self.stack.enter_context(patch('builtins.print'))

    def start(self):
        paper.init(self.context)

    def tick(self):
        paper.handlebar(self.context)
        self.broker.advance()

    def test_signal_matches_backtest_and_history_is_completed(self):
        self.assertEqual(paper.ETF_GROUPS, backtest.ETF_GROUPS)
        self.assertEqual(paper.GROUP_BUDGETS, backtest.GROUP_BUDGETS)
        dates = pd.bdate_range(end='2026-11-18', periods=120)
        data = self.context.get_market_data_ex(
            stock_code=list(paper.ETF_UNIVERSE), end_time='20261118235959')
        histories = {symbol: list(value['close']) for symbol, value in data.items()}
        histories[paper.ETF_UNIVERSE[3]] = list(range(20))
        self.assertEqual(paper.calculate_targets(histories), backtest.calculate_targets(histories))
        self.start()
        self.tick()
        query = self.broker.last_history_query
        self.assertEqual(query['end_time'], '20261118235959')
        self.assertEqual(query['dividend_type'], 'front_ratio')
        self.assertEqual(query['count'], 120)
        self.assertFalse(query['fill_data'])
        self.assertFalse(query['subscribe'])
        self.assertEqual(dates[-1].strftime('%Y%m%d'), '20261118')

    def test_rejects_wrong_client_account_backtest_and_unmanaged_orders(self):
        self.assertTrue(paper.ENABLE_PAPER_ORDERS)
        with patch.object(paper, 'PAPER_CLIENT_ROOT', os.path.join(self.temp, 'other')):
            with self.assertRaisesRegex(RuntimeError, 'outside'):
                self.start()
        with patch.object(paper, 'account', 'another-account', create=True):
            with self.assertRaisesRegex(RuntimeError, 'does not match'):
                self.start()
        with patch.object(self.context, 'do_back_test', True):
            with self.assertRaisesRegex(RuntimeError, 'backtests'):
                self.start()
        self.broker.orders.append(SimpleNamespace(m_nOrderStatus=50))
        with self.assertRaisesRegex(RuntimeError, 'unfinished'):
            self.start()
        self.assertFalse(os.path.exists(paper.PAPER_LOCK_FILE))
        self.assertEqual(self.broker.submissions, [])

    def test_daily_chart_error_identifies_current_and_required_periods(self):
        with patch.object(self.context, 'period', '1d'):
            with self.assertRaisesRegex(RuntimeError, r'1m.*1d'):
                self.start()
        self.assertFalse(os.path.exists(paper.PAPER_LOCK_FILE))
        self.assertEqual(self.broker.submissions, [])

    def test_before_0935_waits_and_then_can_submit(self):
        self.broker.now = self.broker.now.replace(hour=9, minute=34, second=30)
        self.start()
        paper.handlebar(self.context)
        self.assertEqual(self.broker.submissions, [])
        self.assertIn('outside trading window', paper._paper_state['wait_reason'])
        self.broker.advance(31)
        paper.handlebar(self.context)
        self.assertEqual(len(self.broker.submissions), 1)

    def test_startup_delay_precedes_first_order(self):
        self.broker.now = self.broker.now.replace(hour=9, minute=35)
        with patch.object(paper, 'STARTUP_WAIT_SECONDS', 60):
            self.start()
            paper.handlebar(self.context)
            self.broker.advance(59)
            paper.handlebar(self.context)
            self.assertEqual(self.broker.submissions, [])
            self.broker.advance(1)
            paper.handlebar(self.context)
        self.assertEqual(len(self.broker.submissions), 1)

    def test_selected_qmt_account_is_used_if_no_account_was_configured(self):
        with patch.object(paper, 'PAPER_ACCOUNT_ID', ''), \
                patch.object(paper, 'account', 'paper-account', create=True):
            self.start()
            self.tick()
        self.assertEqual(self.broker.submissions[0][2], 'paper-account')

    def test_submits_full_portfolio_and_does_not_duplicate_pending_order(self):
        self.start()
        self.assertEqual(len(self.context.universe), 101)
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        first = self.broker.submissions[0]
        self.assertEqual((first[0], first[1], first[2], first[4], first[8]),
                         (23, 1101, 'paper-account', 11, 2))
        self.assertGreater(first[6], 0)
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        self.broker.fill(shares=100)
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        self.broker.fill()
        for _ in range(12):
            self.tick()
            if paper._paper_state['pending'] is not None:
                self.broker.fill()
            if paper._paper_state['journal']['active_plan'] is None:
                break
        self.assertEqual(len(self.broker.submissions), 6)
        self.assertIsNone(paper._paper_state['journal']['active_plan'])
        self.assertEqual(len(self.broker.positions), 6)
        paper.stop(self.context)
        self.start()
        self.tick()
        self.assertEqual(len(self.broker.submissions), 6)

    def test_order_remark_survives_broker_field_length_limit(self):
        original = self.broker.submit

        def truncated_remark(*args):
            result = original(*args)
            self.broker.orders[-1].m_strRemark = self.broker.orders[-1].m_strRemark[:23]
            return result

        with patch.object(paper, 'passorder', side_effect=truncated_remark):
            self.start()
            self.tick()
            self.broker.fill()
            self.tick()
        self.assertEqual(len(self.broker.submissions), 2)

    def test_clean_restart_retains_targets_and_cash_reservations(self):
        self.start()
        self.tick()
        original_plan = paper._paper_state['journal']['active_plan']
        self.broker.fill()
        self.assertTrue(paper._pending_finished(self.context, paper._positions(self.context)[0]))
        ceiling = paper._paper_state['journal']['cash_cap']
        self.assertLess(ceiling, self.broker.balance)
        paper.stop(self.context)
        self.assertEqual(self.context.quote_subscriptions, {})
        self.start()
        self.assertEqual(paper._paper_state['journal']['active_plan'], original_plan)
        self.assertEqual(paper._paper_state['journal']['cash_cap'], ceiling)
        self.tick()
        self.assertEqual(len(self.broker.submissions), 2)

    def test_uncertain_order_retains_lock_and_blocks_restart(self):
        self.start()
        self.tick()
        paper.stop(self.context)
        self.assertTrue(os.path.exists(paper.PAPER_LOCK_FILE))
        paper._paper_state = None
        with self.assertRaisesRegex(RuntimeError, 'lock exists'):
            self.start()
        self.assertEqual(len(self.broker.submissions), 1)

    def test_clean_stop_does_not_query_disconnected_broker(self):
        self.start()
        with patch.object(paper, 'get_trade_detail_data',
                          side_effect=RuntimeError('trading disconnected')):
            paper.stop(self.context)
        self.assertFalse(os.path.exists(paper.PAPER_LOCK_FILE))
        self.assertIsNone(paper._paper_state)

    def test_cycle_is_five_trading_days_and_survives_restart(self):
        self.start()
        for _ in range(10):
            self.tick()
            if paper._paper_state['pending'] is not None:
                self.broker.fill()
            if paper._paper_state['journal']['active_plan'] is None:
                break
        self.assertEqual(paper._paper_state['journal']['last_signal_day'], '20261119')
        self.assertEqual(len(self.broker.submissions), 6)
        paper.stop(self.context)
        self.start()
        for day in (20, 23, 24, 25):
            self.broker.now = datetime(2026, 11, day, 10, 0, tzinfo=CHINA)
            self.broker.advance()
            self.tick()
            self.assertEqual(paper._paper_state['journal']['last_signal_day'], '20261119')
            self.assertEqual(len(self.broker.submissions), 6)
        self.broker.now = datetime(2026, 11, 26, 10, 0, tzinfo=CHINA)
        self.broker.advance()
        self.tick()
        self.assertEqual(paper._paper_state['journal']['last_signal_day'], '20261126')
        self.assertEqual(paper._paper_state['journal']['anchor_date'], '20261119')

    def test_incomplete_plan_continues_on_next_non_signal_day(self):
        self.start()
        self.tick()
        self.broker.fill()
        self.assertTrue(paper._pending_finished(self.context, paper._positions(self.context)[0]))
        plan = paper._paper_state['journal']['active_plan']
        paper.stop(self.context)
        self.broker.now = datetime(2026, 11, 20, 10, 0, tzinfo=CHINA)
        self.broker.advance()
        self.start()
        self.tick()
        self.assertEqual(paper._paper_state['journal']['active_plan'], plan)
        self.assertEqual(paper._paper_state['journal']['last_signal_day'], '20261119')
        self.assertEqual(len(self.broker.submissions), 2)

    def test_first_cycle_is_not_anchored_until_a_plan_is_created(self):
        self.broker.quote_delay = 60
        self.start()
        self.tick()
        self.assertIsNone(paper._paper_state['journal']['anchor_date'])
        paper.stop(self.context)
        self.broker.now = datetime(2026, 11, 20, 10, 0, tzinfo=CHINA)
        self.broker.quote_delay = 0
        self.broker.advance()
        self.start()
        self.tick()
        self.assertEqual(paper._paper_state['journal']['anchor_date'], '20261120')
        self.assertEqual(len(self.broker.submissions), 1)

    def test_cancelled_partial_order_stops_and_never_resubmits(self):
        self.start()
        self.tick()
        self.broker.fill(shares=100)
        self.broker.orders[-1].m_nOrderStatus = 53
        with self.assertRaisesRegex(RuntimeError, 'cancelled or rejected'):
            self.tick()
        self.assertTrue(paper._paper_state['stopped'])
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        paper.stop(self.context)
        self.assertTrue(os.path.exists(paper.PAPER_LOCK_FILE))

    def test_rejected_order_reports_instrument_and_broker_reason(self):
        self.start()
        self.tick()
        order = self.broker.orders[-1]
        order.m_nOrderStatus = 57
        order.m_strCancelInfo = 'broker rejected simulated order'
        with self.assertRaisesRegex(RuntimeError, 'broker rejected simulated order') as error:
            self.tick()
        self.assertIn(order.m_strInstrumentID, str(error.exception))
        self.assertTrue(paper._paper_state['stopped'])
        self.assertEqual(len(self.broker.submissions), 1)

    def test_order_callbacks_report_broker_details(self):
        self.start()
        record = SimpleNamespace(m_strInstrumentID='510300', m_nOrderStatus=57,
                                 m_strCancelInfo='invalid order price')
        with patch('builtins.print') as output:
            paper.order_callback(self.context, record)
            paper.orderError_callback(self.context, record, 'rejected')
        messages = ' '.join(str(call) for call in output.call_args_list)
        self.assertIn('510300', messages)
        self.assertIn('invalid order price', messages)
        self.assertTrue(paper._paper_state['stopped'])

    def test_timeout_without_acknowledgement_never_retries(self):
        self.start()
        self.tick()
        self.broker.orders.clear()
        self.broker.advance(121)
        with self.assertRaisesRegex(RuntimeError, 'acknowledgement timeout'):
            self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertTrue(paper._paper_state['stopped'])

    def test_unavailable_sellable_position_blocks_buys_and_sells_first(self):
        held = paper.ETF_GROUPS['equity'][3]
        self.broker.positions[held] = 500
        self.broker.sellable[held] = 0
        self.start()
        self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.broker.sellable[held] = 300
        self.tick()
        self.assertEqual((self.broker.submissions[-1][0], self.broker.submissions[-1][6]),
                         (24, 300))
        self.broker.fill()
        self.tick()
        self.assertEqual((self.broker.submissions[-1][0], self.broker.submissions[-1][6]),
                         (24, 200))
        self.broker.fill()
        self.tick()
        self.assertEqual(self.broker.submissions[-1][0], 23)

    def test_stale_quote_waits_then_recovers(self):
        self.broker.quote_delay = 60
        self.start()
        self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.assertFalse(paper._paper_state['stopped'])
        self.broker.quote_delay = 0
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)

    def test_stale_quote_timeout_stops_without_an_order(self):
        self.broker.quote_delay = 60
        self.start()
        self.tick()
        self.broker.advance(301)
        with self.assertRaisesRegex(RuntimeError, 'Realtime quote timeout'):
            self.tick()
        self.assertTrue(paper._paper_state['stopped'])
        self.assertEqual(self.broker.submissions, [])

    def test_fast_callbacks_do_not_reset_quote_timeout(self):
        self.broker.quote_delay = 60
        self.start()
        paper.handlebar(self.context)
        wait_started = paper._paper_state['quote_wait_started']
        self.broker.advance(1)
        paper.handlebar(self.context)
        self.assertEqual(paper._paper_state['quote_wait_started'], wait_started)
        self.broker.advance(300)
        with self.assertRaisesRegex(RuntimeError, 'Realtime quote timeout'):
            paper.handlebar(self.context)
        self.assertEqual(self.broker.submissions, [])

    def test_subscribes_to_needed_ticks_once_before_ordering(self):
        self.start()
        self.tick()
        subscriptions = dict(self.context.quote_subscriptions)
        self.assertEqual(set(subscriptions),
                         set(paper._paper_state['journal']['active_plan']['selected']))
        self.broker.fill()
        self.tick()
        self.assertEqual(self.context.quote_subscriptions, subscriptions)
        self.assertEqual(len(self.broker.submissions), 2)

    def test_failed_tick_subscription_waits_then_stops_without_ordering(self):
        with patch.object(self.context, 'subscribe_quote', return_value=-1):
            self.start()
            self.tick()
            self.assertEqual(self.broker.submissions, [])
            self.assertFalse(paper._paper_state['stopped'])
            self.broker.advance(301)
            with self.assertRaisesRegex(RuntimeError, 'Tick subscription failed'):
                self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.assertTrue(paper._paper_state['stopped'])

    def test_rechecks_quote_immediately_before_submitting(self):
        original = self.context.get_full_tick
        calls = []

        def moved_market(symbols):
            result = original(symbols)
            calls.append(symbols)
            if len(calls) >= 3:
                for tick in result.values():
                    tick['lastPrice'] = 2.10
            return result

        self.context.get_full_tick = moved_market
        self.start()
        self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.assertIsNone(paper._paper_state['pending'])
        self.assertFalse(paper._paper_state['stopped'])
        self.context.get_full_tick = original
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)

    def test_accepts_qmt_string_tick_timestamps(self):
        original = self.context.get_full_tick

        def qmt_ticks(symbols):
            ticks = original(symbols)
            for tick in ticks.values():
                tick['timetag'] = self.broker.now.strftime('%Y%m%d %H:%M:%S')
                del tick['time']
            return ticks

        self.context.get_full_tick = qmt_ticks
        self.start()
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)

    def test_suspended_symbol_is_not_ordered_even_with_fresh_price(self):
        original = self.context.get_full_tick

        def suspended_quote(symbols):
            ticks = original(symbols)
            ticks[symbols[0]]['openInt'] = 1
            return ticks

        self.context.get_full_tick = suspended_quote
        self.start()
        self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.assertFalse(paper._paper_state['stopped'])

    def test_does_not_submit_if_order_window_closes_during_quote(self):
        self.broker.now = self.broker.now.replace(hour=11, minute=24, second=59)
        original = self.context.get_full_tick
        calls = []

        def closing_market(symbols):
            calls.append(symbols)
            if len(calls) == 3:
                self.broker.advance(2)
            return original(symbols)

        self.context.get_full_tick = closing_market
        self.start()
        self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.assertIsNone(paper._paper_state['pending'])

    def test_large_target_is_split_without_duplicate_orders(self):
        self.broker.cash = self.broker.balance = 10000000.0
        self.start()
        self.tick()
        first = self.broker.submissions[-1]
        self.assertEqual(first[6], paper.MAX_ORDER_SHARES)
        self.broker.fill()
        self.tick()
        second = self.broker.submissions[-1]
        self.assertEqual(second[3], first[3])
        self.assertEqual(second[6], paper.MAX_ORDER_SHARES)
        self.tick()
        self.assertEqual(len(self.broker.submissions), 2)

    def test_missing_current_reference_bar_waits_before_planning(self):
        original = self.context.get_market_data_ex

        def previous_reference_only(**kwargs):
            result = original(**kwargs)
            if kwargs['stock_code'] == [paper.REFERENCE_INDEX]:
                result[paper.REFERENCE_INDEX] = result[paper.REFERENCE_INDEX].iloc[:-1]
            return result

        self.context.get_market_data_ex = previous_reference_only
        self.start()
        self.tick()
        self.assertEqual(self.broker.submissions, [])
        self.assertFalse(paper._paper_state['stopped'])
        self.context.get_market_data_ex = original
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)

    def test_unavailable_history_and_unmanaged_position_stop(self):
        held = '600000.SH'
        self.broker.positions[held] = 100
        with self.assertRaisesRegex(RuntimeError, 'Unmanaged'):
            self.start()
        self.broker.positions.clear()
        self.start()
        with patch.object(paper, '_completed_history', return_value={}):
            with self.assertRaisesRegex(RuntimeError, 'Insufficient signal coverage'):
                self.tick()
        self.assertEqual(self.broker.submissions, [])

    def test_history_coverage_error_identifies_missing_symbols(self):
        self.start()
        with patch.object(paper, '_completed_history', return_value={}):
            with self.assertRaisesRegex(RuntimeError, 'Insufficient signal coverage') as error:
                self.tick()
        self.assertIn(paper.ETF_UNIVERSE[0], str(error.exception))
        self.assertEqual(self.broker.submissions, [])

    def test_state_changes_and_unknown_orders_fail_closed(self):
        self.start()
        self.tick()
        self.broker.fill()
        order = self.broker.orders[-1]
        order.m_strInstrumentID = 'wrong'
        with self.assertRaisesRegex(RuntimeError, 'acknowledgement mismatch'):
            self.tick()
        self.assertEqual(len(self.broker.submissions), 1)


if __name__ == '__main__':
    unittest.main()
