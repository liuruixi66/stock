import unittest
from datetime import datetime

import pandas as pd

from paper_trading import qmt_etf_group_paper as strategy
from paper_trading.local_paper import CHINA, Model
from paper_trading.run_local_paper import DEFAULT_DB, DIRECT_FEED_VERSION, execution_fingerprint
from paper_trading.xtdata_etf_market import XtDataETFMarket


NOW = int(datetime(2026, 11, 20, 10, 0, tzinfo=CHINA).timestamp() * 1000)
PREVIOUS_DAY = '20261119'
SYMBOL = '510300.SH'


class FakeXtData:
    def __init__(self):
        self.calls = []
        self.action_data = pd.DataFrame()
        self.subscriptions = {}
        self.ticks = {}

    def get_trading_dates(self, market, start, end, count):
        self.calls.append(('calendar', market, start, end, count))
        return ['20261118', '20261119', '20261120']

    def download_history_data2(self, symbols, period, start, end, incrementally):
        self.calls.append(('download', symbols, period, start, end, incrementally))

    def get_market_data_ex(self, fields, symbols, period, start, end, count, dividend_type, fill_data):
        self.calls.append(('history', fields, symbols, period, start, end, count,
                           dividend_type, fill_data))
        return {
            symbol: pd.DataFrame({'close': [2.0, 2.1]}, index=['20261118', PREVIOUS_DAY])
            for symbol in symbols
        }

    def get_divid_factors(self, symbol, start_time='', end_time=''):
        self.calls.append(('actions', symbol, start_time, end_time))
        return self.action_data

    def subscribe_quote(self, symbol, period='tick'):
        self.calls.append(('subscribe', symbol, period))
        self.subscriptions[symbol] = len(self.subscriptions) + 1
        return self.subscriptions[symbol]

    def get_instrument_detail(self, symbol):
        return {'DownStopPrice': 1.8, 'UpStopPrice': 2.2, 'PriceTick': 0.001}

    def get_full_tick(self, symbols):
        self.calls.append(('ticks', tuple(symbols)))
        return {
            symbol: {
                'time': NOW, 'lastPrice': 2.0, 'volume': 1000,
                'askPrice': [2.001, 0, 0], 'askVol': [10, 0, 0],
                'bidPrice': [1.999, 0, 0], 'bidVol': [20, 0, 0],
                'stockStatus': 13,
            }
            for symbol in symbols
        }

    def unsubscribe_quote(self, subscription):
        self.calls.append(('unsubscribe', subscription))


class XtDataETFMarketTests(unittest.TestCase):
    def test_direct_xtdata_uses_a_new_default_ledger_and_fingerprint(self):
        self.assertEqual(DEFAULT_DB.name, 'etf_group_xtdata.sqlite3')
        self.assertEqual(DIRECT_FEED_VERSION, 'xtdata_direct_v1')
        self.assertNotEqual(execution_fingerprint(2), execution_fingerprint(2.1))

    def setUp(self):
        self.xtdata = FakeXtData()
        self.market = XtDataETFMarket(self.xtdata)

    def tearDown(self):
        self.market.close()

    def test_uses_xtdata_calendar_and_front_adjusted_completed_etf_history(self):
        dates = self.market.calendar('20261120')
        history = self.market.history(PREVIOUS_DAY)

        self.assertEqual(dates[-1], '20261120')
        self.assertEqual(history[SYMBOL], [2.0, 2.1])
        self.assertEqual(self.xtdata.calls[0], ('calendar', 'SH', '20200101', '20261120', -1))
        history_call = next(call for call in self.xtdata.calls if call[0] == 'history')
        self.assertEqual(history_call[1], ['close'])
        self.assertEqual(history_call[2], list(strategy.ETF_UNIVERSE))
        self.assertEqual(history_call[6:], (strategy.HISTORY_COUNT - 1, 'front_ratio', False))

    def test_rejects_future_history_and_does_not_use_a_missing_final_bar(self):
        original = self.xtdata.get_market_data_ex

        def missing_final(fields, symbols, *args):
            result = original(fields, symbols, *args)
            result[SYMBOL] = pd.DataFrame({'close': [2.0]}, index=['20261118'])
            return result

        self.xtdata.get_market_data_ex = missing_final
        self.assertEqual(self.market.history(PREVIOUS_DAY)[SYMBOL], [])

        def future_bar(fields, symbols, *args):
            result = original(fields, symbols, *args)
            result[SYMBOL] = pd.DataFrame({'close': [2.1]}, index=['20261120'])
            return result

        self.xtdata.get_market_data_ex = future_bar
        with self.assertRaisesRegex(RuntimeError, 'Future/duplicate history'):
            self.market.history(PREVIOUS_DAY)

    def test_xtdata_ticks_share_existing_explicit_units_and_unsubscribe(self):
        model = Model(100_000, depth_unit=100, volume_unit=100)
        quote = self.market.quotes([SYMBOL], model)[SYMBOL]

        self.assertEqual(quote.volume, 100_000)
        self.assertEqual(quote.asks[0], (2001, 1000))
        self.assertEqual(quote.bids[0], (1999, 2000))
        self.assertTrue(self.market.subscriptions)
        self.market.close()
        self.assertIn(('unsubscribe', 1), self.xtdata.calls)

    def test_missing_tick_fails_closed_for_requested_symbol(self):
        self.xtdata.get_full_tick = lambda symbols: {}
        with self.assertRaisesRegex(RuntimeError, 'timestamped price'):
            self.market.quotes([SYMBOL], Model(100_000, 100, 100))

    def test_corporate_action_query_fails_closed_and_rejects_actions(self):
        self.market.check_actions([SYMBOL], '20261118', PREVIOUS_DAY)
        self.assertIn(('actions', SYMBOL, '20261118', PREVIOUS_DAY), self.xtdata.calls)

        self.xtdata.action_data = pd.DataFrame({'cash_dividend': [0.5]}, index=['20261119'])
        with self.assertRaisesRegex(RuntimeError, 'CORPORATE_ACTION_RECONCILIATION_REQUIRED'):
            self.market.check_actions([SYMBOL], '20261118', PREVIOUS_DAY)

        self.xtdata.get_divid_factors = lambda *args, **kwargs: None
        with self.assertRaisesRegex(RuntimeError, 'corporate-action query failed'):
            self.market.check_actions([SYMBOL], '20261118', PREVIOUS_DAY)


if __name__ == '__main__':
    unittest.main()
