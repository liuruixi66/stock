import ast
import copy
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from paper_trading import qmt_etf_group_paper as strategy
from paper_trading import qmt_internal_feed as producer
from paper_trading.internal_feed import (
    LogFeed, MarketNotReady, feed_config, prepare_feed,
)
from paper_trading.local_paper import Ledger, Model
from paper_trading.run_local_paper import QmtMarket, Rotation
from paper_trading.test_local_paper import NOW, SYMBOL


class InternalContext:
    do_back_test = False
    trade_mode = 'simulation'
    period = '1m'

    def __init__(self):
        self.now = NOW
        self.volume = 100000
        self.subscriptions = {}
        self.history_queries = []
        self.history_subscriptions = []
        self.last = True
        self.actions = {}

    def set_universe(self, symbols):
        self.universe = symbols

    def is_last_bar(self):
        return self.last

    def get_trading_dates(self, stock_code, start_date, end_date, count, period):
        assert stock_code == '000300.SH' and period == '1d' and count == -1
        return ['20261118', '20261119', '20261120']

    def get_market_data_ex(self, *, fields, stock_code, period, start_time,
                           end_time, count, dividend_type, fill_data, subscribe):
        assert fields == ['close'] and period == '1d' and not fill_data
        assert end_time == '20261119235959' and dividend_type == 'front_ratio'
        self.history_queries.append(end_time)
        self.history_subscriptions.append(subscribe)
        dates = pd.bdate_range(end='20261119', periods=count).strftime('%Y%m%d')
        prices = [100 * 1.001 ** i * (1.002 if i % 2 else 1) for i in range(count)]
        return {symbol: pd.DataFrame({'close': prices}, index=dates) for symbol in stock_code}

    def get_instrument_detail(self, symbol):
        return {'IsTrading': True, 'DownStopPrice': 1.8,
                'UpStopPrice': 2.2, 'PriceTick': 0.001}

    def get_divid_factors(self, symbol):
        return self.actions.get(symbol, {})

    def subscribe_quote(self, symbol, *, period, dividend_type, callback):
        assert period == 'tick' and dividend_type == 'none'
        assert callback is not None
        callback({'ignored': True})
        self.subscriptions[symbol] = len(self.subscriptions) + 1
        return self.subscriptions[symbol]

    def unsubscribe_quote(self, subscription):
        key = next(symbol for symbol, value in self.subscriptions.items() if value == subscription)
        del self.subscriptions[key]

    def get_full_tick(self, symbols):
        return {symbol: {
            'time': self.now, 'lastPrice': 2.0, 'volume': self.volume,
            'bidPrice': [1.999, 0, 0, 0, 0], 'askPrice': [2.001, 0, 0, 0, 0],
            'bidVol': [10000, 0, 0, 0, 0], 'askVol': [10000, 0, 0, 0, 0],
            'openInt': 13, 'stockStatus': 13,
        } for symbol in symbols}


class InternalFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'XtClient_FormulaOutput_20261120.log'
        self.path.write_bytes(b'')
        self.config = feed_config(strategy)
        self.context = InternalContext()
        self.now = NOW
        self.model = Model(100000000, 100, 100)
        self.consumer = QmtMarket(self.path, clock=lambda: self.now)
        for name, value in (('FEED_CONFIG', self.config), ('_state', None)):
            patcher = patch.object(producer, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(producer.time, 'time', lambda: self.now / 1000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def output(self, operation, append=True):
        stream = io.StringIO()
        with redirect_stdout(stream):
            operation()
        text = stream.getvalue()
        if append:
            with self.path.open('ab') as log:
                # QMT adds its own prefix; the parser must not depend on it.
                log.write(('QMT OUTPUT: ' + text).encode('ascii'))
        return text

    def start(self):
        self.output(lambda: producer.init(self.context))
        return self.output(lambda: producer.handlebar(self.context))

    def tick(self, milliseconds, volume):
        self.now = NOW + milliseconds
        self.context.now = self.now
        self.context.volume = volume
        return self.output(lambda: producer.handlebar(self.context))

    def test_internal_context_to_log_to_local_partial_fills(self):
        self.start()
        self.assertEqual(self.consumer.calendar('20261120')[-1], '20261120')
        self.assertEqual(len(self.consumer.history('20261119')), len(strategy.ETF_UNIVERSE))
        self.consumer.check_actions([SYMBOL], '20261118', '20261120')
        quote = self.consumer.quotes([SYMBOL], self.model)[SYMBOL]
        self.assertEqual(quote.asks[0], (2001, 1000000))
        ledger = Ledger(Path(self.temp.name) / 'ledger.sqlite3', self.model, 'internal-integration')
        self.addCleanup(ledger.close)
        rotation = Rotation(ledger, self.consumer, clock=lambda: self.now)
        ledger.recover(self.now)
        rotation.step(self.now)
        self.assertEqual(len(ledger.open_orders()), 6)
        self.tick(3000, 101000)
        rotation.step(self.now)
        self.tick(6000, 102000)
        rotation.step(self.now)
        self.assertTrue(ledger.state['positions'])
        self.assertTrue(any(order['status'] == 'PARTIAL' for order in ledger.open_orders()))
        before = copy.deepcopy(ledger.state['positions'])
        rotation.step(self.now)
        self.assertEqual(before, ledger.state['positions'])
        self.assertEqual(self.context.history_queries, ['20261119235959'])
        self.assertEqual(self.context.history_subscriptions, [True])

    def test_missing_partial_and_stale_frames_never_become_quotes(self):
        text = self.output(lambda: producer.init(self.context), append=False)
        text = '\n'.join(line for line in text.splitlines() if line.startswith('LPF1|')) + '\n'
        self.path.write_text(text[:-10], encoding='ascii')
        with self.assertRaises(MarketNotReady):
            self.consumer.feed.get('ready', 10000)
        with self.path.open('a', encoding='ascii') as stream:
            stream.write(text[-10:])
        self.assertIn('mode', self.consumer.feed.get('ready', 10000))
        self.output(lambda: producer.handlebar(self.context))
        self.consumer.quotes([SYMBOL], self.model)
        self.now += 11000
        with self.assertRaises(MarketNotReady):
            self.consumer.quotes([SYMBOL], self.model)

    def test_corrupted_checksum_fails_closed(self):
        text = self.output(lambda: producer.init(self.context), append=False)
        pieces = text.split('|')
        pieces[5] = '0' * 64
        self.path.write_text('|'.join(pieces), encoding='ascii')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            self.consumer.feed.refresh()

    def test_qmt_logger_817_character_chunk_is_recovered_only_by_checksum(self):
        self.output(lambda: producer.init(self.context))
        text = self.output(lambda: producer.handlebar(self.context), append=False)
        metadata = []
        for line in text.splitlines():
            if '|2|0|' in line:
                pieces = line.split('|')
                pieces[6] = pieces[6][:77] + pieces[6][60:77] + pieces[6][77:]
                line = '|'.join(pieces)
            metadata.append(line)
        self.path.write_text('\n'.join(metadata) + '\n', encoding='ascii')
        self.assertEqual(self.consumer.calendar('20261120')[-1], '20261120')

        damaged = text
        lines = damaged.splitlines()
        for position, line in enumerate(lines):
            if '|2|0|' in line:
                pieces = line.split('|')
                pieces[6] = pieces[6][:77] + 'A' * 17 + pieces[6][77:]
                pieces[6] = 'B' + pieces[6][1:]
                lines[position] = '|'.join(pieces)
                break
        self.path.write_text('\n'.join(lines) + '\n', encoding='ascii')
        broken = LogFeed(self.path, self.config, clock=lambda: self.now)
        with self.assertRaisesRegex(RuntimeError, 'checksum/format mismatch'):
            broken.refresh()

    def test_out_of_order_chunks_and_duplicates_are_safe(self):
        self.output(lambda: producer.init(self.context))
        text = self.output(lambda: producer.handlebar(self.context), append=False)
        lines = text.splitlines()
        # Reverse chunk order within each record, preserving record ordering.
        groups = {}
        for line in lines:
            groups.setdefault(line.split('|')[2], []).append(line)
        with self.path.open('a', encoding='ascii') as log:
            for group in groups.values():
                log.write('\n'.join(reversed(group)) + '\n')
                log.write('\n'.join(group) + '\n')
        self.assertEqual(self.consumer.calendar('20261120')[-1], '20261120')
        self.assertEqual(self.consumer.quotes([SYMBOL], self.model)[SYMBOL].timestamp, NOW)

    def test_internal_error_and_stop_invalidate_cached_prices(self):
        self.start()
        self.consumer.quotes([SYMBOL], self.model)
        self.output(lambda: producer.stop(self.context))
        self.assertFalse(self.context.subscriptions)
        with self.assertRaisesRegex(RuntimeError, 'feed stop'):
            self.consumer.quotes([SYMBOL], self.model)

    def test_query_error_is_emitted_and_not_reported_as_empty_actions(self):
        self.output(lambda: producer.init(self.context))
        self.context.actions[SYMBOL] = None
        stream = io.StringIO()
        with redirect_stdout(stream):
            with self.assertRaisesRegex(RuntimeError, 'corporate-action'):
                producer.handlebar(self.context)
        self.path.write_text(stream.getvalue(), encoding='ascii')
        with self.assertRaisesRegex(RuntimeError, 'feed error'):
            self.consumer.feed.refresh()
        self.assertTrue(producer._state['stopped'])

    def test_dividend_filter_uses_internal_dict_dates(self):
        self.context.actions[SYMBOL] = {'20261119': [0.1], '20200101': [0.2]}
        self.start()
        self.consumer.check_actions([SYMBOL], '20261120', '20261120')
        with self.assertRaisesRegex(RuntimeError, 'CORPORATE_ACTION'):
            self.consumer.check_actions([SYMBOL], '20261119', '20261120')

    def test_backtest_and_historical_replay_cannot_export_live_quotes(self):
        self.context.do_back_test = True
        with self.assertRaisesRegex(RuntimeError, 'refuses backtests'):
            producer.init(self.context)
        self.context.do_back_test = False
        self.output(lambda: producer.init(self.context))
        self.context.last = False
        self.assertEqual(self.output(lambda: producer.handlebar(self.context)), '')
        with self.assertRaises(MarketNotReady):
            self.consumer.quotes([SYMBOL], self.model)

    def test_generated_script_is_standalone_read_only_and_compiles_for_python36(self):
        path = Path(self.temp.name) / 'qmt_readonly.py'
        prepare_feed(path, self.config)
        text = path.read_text(encoding='utf-8')
        tree = ast.parse(text, feature_version=(3, 6))
        self.assertNotIn('from paper_trading', text)
        self.assertNotIn('xtquant', text)
        calls = {node.func.attr if isinstance(node.func, ast.Attribute)
                 else node.func.id if isinstance(node.func, ast.Name) else ''
                 for node in ast.walk(tree) if isinstance(node, ast.Call)}
        self.assertFalse(calls & {'open', 'passorder', 'set_account', 'get_trade_detail_data',
                                 'order_stock', 'connect', 'exec', 'eval'})
        namespace = {}
        exec(compile(text, str(path), 'exec'), namespace)
        self.assertEqual(namespace['FEED_CONFIG'], self.config)

    def test_daily_file_rotation_and_current_metadata_republication(self):
        self.start()
        directory_consumer = LogFeed(self.temp.name, self.config, clock=lambda: self.now)
        self.assertIn(SYMBOL, directory_consumer.get('ticks', 10000))
        self.tick(61000, 110000)
        # Fresh consumer can join without having observed init.
        text = self.path.read_text(encoding='ascii')
        last_metadata = text.rfind('LPF1|' + producer._state['session'] + '|4|')
        self.assertGreater(last_metadata, 0)
        next_path = Path(self.temp.name) / 'XtClient_FormulaOutput_20261121.log'
        next_path.write_text(text[last_metadata:], encoding='ascii')
        self.assertIn(SYMBOL, directory_consumer.get('ticks', 10000))

    def test_configuration_mismatch_is_not_silently_accepted(self):
        self.start()
        bad = LogFeed(self.path, dict(self.config, history_count=1), clock=lambda: self.now)
        with self.assertRaisesRegex(RuntimeError, 'config/protocol mismatch'):
            bad.refresh()

    def test_start_trading_message_alone_identifies_missing_producer(self):
        self.path.write_text('[trade]start trading mode\n', encoding='ascii')
        with self.assertRaisesRegex(MarketNotReady, 'No LPF1 frames found') as error:
            self.consumer.calendar('20261120')
        self.assertIn('internal_market_feed.py', str(error.exception))
        self.assertIn('NOT internal_feed.py', str(error.exception))

    def test_init_without_latest_bar_identifies_callback_stage(self):
        text = self.output(lambda: producer.init(self.context))
        self.assertIn('QMT_LOCAL_FEED_INIT', text)
        self.assertIn('QMT_LOCAL_FEED_READY', text)
        with self.assertRaisesRegex(MarketNotReady, 'no metadata received'):
            self.consumer.calendar('20261120')

    def test_expired_old_configuration_does_not_block_new_producer(self):
        with patch.object(producer, 'FEED_CONFIG', dict(self.config, history_count=1)):
            self.output(lambda: producer.init(self.context))
        producer._state = None
        self.now += 130000
        self.context.now = self.now
        self.start()
        self.assertEqual(self.consumer.quotes([SYMBOL], self.model)[SYMBOL].timestamp, self.now)

    def test_current_ticks_do_not_rescue_expired_metadata(self):
        self.start()
        self.consumer.quotes([SYMBOL], self.model)
        self.now += 121000
        self.context.now = self.now
        self.output(lambda: producer._emit('ticks', self.context.get_full_tick([SYMBOL])))
        with self.assertRaisesRegex(MarketNotReady, 'metadata'):
            self.consumer.quotes([SYMBOL], self.model)

    def test_missing_one_metadata_chunk_is_not_accepted(self):
        self.output(lambda: producer.init(self.context))
        text = self.output(lambda: producer.handlebar(self.context), append=False)
        lines = text.splitlines()
        metadata = [line for line in lines if line.split('|')[2] == '2']
        self.assertGreater(len(metadata), 1)
        with self.path.open('a', encoding='ascii') as log:
            log.write('\n'.join(line for line in lines if line != metadata[0]) + '\n')
        with self.assertRaises(MarketNotReady):
            self.consumer.calendar('20261120')

    def test_two_active_producers_cannot_mix_metadata_and_ticks(self):
        self.start()
        self.consumer.quotes([SYMBOL], self.model)
        previous = copy.deepcopy(producer._state)
        producer._state = None
        self.now += 1000
        self.context.now = self.now
        self.start()
        self.consumer.quotes([SYMBOL], self.model)
        producer._state = previous
        self.now += 1000
        self.output(lambda: producer._emit('ticks', self.context.get_full_tick([SYMBOL])))
        with self.assertRaisesRegex(RuntimeError, 'Multiple internal feed sessions'):
            self.consumer.quotes([SYMBOL], self.model)


if __name__ == '__main__':
    unittest.main()
