import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd

from research_backtest.qmt import etf_rotation_group_backtest as strategy


class HistoryContext:
    do_back_test = True
    period = '1d'
    dividend_type = 'front_ratio'
    barpos = 121

    def __init__(self, data):
        self.data = data
        self.query = None

    def get_bar_timetag(self, bar):
        dates = {120: datetime(2024, 6, 28, tzinfo=timezone.utc),
                 121: datetime(2024, 7, 1, tzinfo=timezone.utc)}
        return int(dates[bar].timestamp() * 1000)

    def set_universe(self, symbols):
        self.universe = symbols

    def get_market_data_ex(self, **kwargs):
        self.query = kwargs
        return self.data


def frame(dates, values):
    return pd.DataFrame({'close': values}, index=dates)


class ExpandedPoolTests(unittest.TestCase):
    def test_pool_is_unique_and_keeps_group_budget(self):
        strategy._validate_config()
        self.assertEqual(len(strategy.ETF_UNIVERSE), 100)
        self.assertEqual(
            {group: len(symbols) for group, symbols in strategy.ETF_GROUPS.items()},
            {'equity': 81, 'bond': 14, 'commodity': 5},
        )
        self.assertEqual(strategy.GROUP_BUDGETS,
                         {'equity': 0.2, 'bond': 0.2, 'commodity': 0.2})

    def test_history_is_dated_and_excludes_new_or_stale_funds(self):
        dates = pd.bdate_range(end='2024-06-28', periods=120).strftime('%Y%m%d')
        symbols = strategy.ETF_UNIVERSE[:3]
        context = HistoryContext({
            symbols[0]: frame(dates, [100 + i for i in range(120)]),
            symbols[1]: frame(dates[-30:], [100 + i for i in range(30)]),
            symbols[2]: frame(dates[:-1], [100 + i for i in range(119)]),
        })
        histories = strategy._history_before_current_bar(context)
        self.assertEqual(context.query['end_time'], '20240628235959')
        self.assertEqual(context.query['count'], 120)
        self.assertEqual(context.query['dividend_type'], 'front_ratio')
        self.assertFalse(context.query['fill_data'])
        self.assertFalse(context.query['subscribe'])
        self.assertEqual(len(histories[symbols[0]]), 120)
        self.assertEqual(len(histories[symbols[1]]), 30)
        self.assertEqual(histories[symbols[2]], [])
        result = strategy.calculate_targets(histories)
        self.assertEqual(result['details'][symbols[1]]['reason'], 'insufficient_history')
        self.assertEqual(result['details'][symbols[2]]['reason'], 'insufficient_history')
        self.assertNotIn(symbols[1], result['selected'])
        self.assertNotIn(symbols[2], result['selected'])

    def test_future_or_out_of_order_history_stops_the_backtest(self):
        symbol = strategy.ETF_UNIVERSE[0]
        for dates in (['20240628', '20240701'], ['20240628', '20240627']):
            with self.subTest(dates=dates):
                context = HistoryContext({symbol: frame(dates, [100, 101])})
                with self.assertRaisesRegex(RuntimeError, 'future-dated'):
                    strategy._history_before_current_bar(context)

    def test_expanded_pool_preserves_holdings_and_exposure_limits(self):
        closes = [100 * (1.001 ** i) * (1.002 if i % 2 else 1)
                  for i in range(120)]
        histories = {symbol: closes for symbol in strategy.ETF_UNIVERSE}
        result = strategy.calculate_targets(histories)
        self.assertEqual(len(result['selected']), 6)
        for group, symbols in strategy.ETF_GROUPS.items():
            self.assertEqual(len(set(symbols) & set(result['selected'])), 2)
            self.assertLessEqual(sum(result['weights'][s] for s in symbols),
                                 strategy.GROUP_BUDGETS[group] + 1e-9)
        self.assertAlmostEqual(result['cash_weight'], 0.4)

    def test_open_query_is_limited_to_needed_symbols_and_skips_missing_price(self):
        symbol = strategy.ETF_UNIVERSE[0]
        missing = strategy.ETF_UNIVERSE[1]
        data = {
            symbol: pd.DataFrame({'open': [2.0]}, index=['20240701']),
            missing: pd.DataFrame({'open': [float('nan')]}, index=['20240701']),
        }
        context = HistoryContext(data)
        with patch('builtins.print'):
            prices = strategy._open_prices(context, [symbol, missing])
        self.assertEqual(prices, {symbol: 2.0})
        self.assertEqual(context.query['stock_code'], [symbol, missing])
        self.assertEqual(strategy._open_prices(context, []), {})

    def test_missing_held_open_defers_all_orders(self):
        held = strategy.ETF_UNIVERSE[0]
        selected = strategy.ETF_UNIVERSE[1]
        result = {'weights': {symbol: 0.2 if symbol == selected else 0
                              for symbol in strategy.ETF_UNIVERSE},
                  'selected': [selected]}
        with patch.object(strategy, '_submit_backtest_order') as submit, \
                patch('builtins.print') as output:
            strategy._execute_targets(
                HistoryContext({}), result, {held: 100}, {selected: 2.0}, 10000)
        submit.assert_not_called()
        self.assertIn('ETF_ROTATION_REBALANCE_DEFERRED_MISSING_HELD_OPEN',
                      str(output.call_args))

    def test_daily_callback_uses_full_pool_and_submits_group_targets(self):
        dates = pd.bdate_range(end='2024-06-28', periods=120).strftime('%Y%m%d')
        closes = [100 * (1.001 ** i) * (1.002 if i % 2 else 1)
                  for i in range(120)]
        histories = {symbol: frame(dates, closes) for symbol in strategy.ETF_UNIVERSE}
        context = HistoryContext(histories)

        def market_data(**kwargs):
            if kwargs['fields'] == ['close']:
                return histories
            return {symbol: pd.DataFrame({'open': [2.0]}, index=['20240701'])
                    for symbol in kwargs['stock_code']}

        context.get_market_data_ex = market_data
        account = type('Account', (), {'m_dBalance': 1000000, 'm_dAvailable': 1000000})()
        def trade_data(account_id, account_type, data_type):
            return [account] if data_type == 'ACCOUNT' else []

        with patch.object(strategy, 'get_trade_detail_data', trade_data, create=True), \
                patch.object(strategy, 'order_shares', create=True) as order, \
                patch('builtins.print'):
            strategy.init(context)
            strategy.handlebar(context)

        self.assertEqual(len(context.universe), 100)
        self.assertEqual(order.call_count, 6)
        self.assertTrue(all(call.args[1] > 0 for call in order.call_args_list))


if __name__ == '__main__':
    unittest.main()
