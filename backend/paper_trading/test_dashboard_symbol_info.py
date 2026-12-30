from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from paper_trading.dashboard.benchmarks import BenchmarkFeed
from paper_trading.dashboard.server import Experiment, handler_for
from paper_trading.dashboard.symbol_info import SymbolDirectory
from paper_trading.local_paper import CHINA, Ledger
from paper_trading.run_k9_factor_paper import create_model
from paper_trading.run_transformer_small_paper import FINGERPRINT as SMALL_FINGERPRINT


class FakeDirectory:
    def __init__(self):
        self.requested = set()

    def labels(self, symbols):
        requested = set(symbols)
        self.requested = requested
        return {symbol: {'name': f'名称-{symbol}', 'industry': f'行业-{symbol}'} for symbol in requested}


class SymbolDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db_path = root / 'stocks.db'
        self.panel = root / 'industry_static.csv'
        self.write_database()
        self.write_panel({
            '600001.SH': 'Industrials',
            '600002.SZ': 'Technology',
            '600003.SH': 'Utilities',
            '510300.SH': 'Industrials',
        })

    def write_database(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS cn_info (symbol TEXT PRIMARY KEY, name TEXT, sector TEXT, industry TEXT);
                CREATE TABLE IF NOT EXISTS ts_stock_basic (ts_code TEXT PRIMARY KEY, name TEXT);
                CREATE TABLE IF NOT EXISTS ts_etf_basic (ts_code TEXT PRIMARY KEY, csname TEXT, cname TEXT, extname TEXT, index_name TEXT);
            ''')
            db.executemany('INSERT OR REPLACE INTO cn_info VALUES (?, ?, ?, ?)', [
                ('600001.SS', 'Ping An English', 'Financial Services', 'Banks - Regional'),
                ('600002.SZ', 'Energy English', 'Energy', 'Oil & Gas'),
                ('000001.SZ', 'Ping An Bank Co., Ltd.', 'Financial Services', None),
                ('300001.SZ', 'English Fallback Inc.', 'Technology', 'Software'),
            ])
            db.executemany('INSERT OR REPLACE INTO ts_stock_basic VALUES (?, ?)', [
                ('600001.SH', '平安测试'),
                ('600002.SZ', '能源测试'),
                ('600003.SH', '无行业测试'),
                ('000001.SZ', '平安银行'),
            ])
            db.executemany('INSERT OR REPLACE INTO ts_etf_basic VALUES (?, ?, ?, ?, ?)', [
                ('510300.SH', '沪深300ETF', '', '', '沪深300'),
                ('511100.SH', '', '国债ETF', '', ''),
            ])
            db.commit()

    def write_panel(self, rows):
        lines = ['ts_code,industry'] + [f'{code},{industry}' for code, industry in rows.items()]
        self.panel.write_text('\n'.join(lines) + '\n', encoding='utf-8-sig')

    def test_labels_prefer_chinese_names_and_map_sectors_or_etf_index(self):
        labels = SymbolDirectory(self.db_path, self.panel, industry_reader=lambda: {}).labels([
            '000001.SZ', '600001.SH', '600002.SZ', '600003.SH',
            '510300.SH', '511100.SH', '300001.SZ', '999999.SZ'])
        self.assertEqual(labels['000001.SZ'], {'name': '平安银行', 'industry': '金融'})
        self.assertEqual(labels['600001.SH'], {'name': '平安测试', 'industry': '金融'})
        self.assertEqual(labels['600002.SZ'], {'name': '能源测试', 'industry': '能源'})
        self.assertEqual(labels['600003.SH'], {'name': '无行业测试', 'industry': '公用事业'})
        self.assertEqual(labels['510300.SH'], {'name': '沪深300ETF', 'industry': '指数基金 · 沪深300'})
        self.assertEqual(labels['511100.SH'], {'name': '国债ETF', 'industry': '指数基金'})
        self.assertEqual(labels['300001.SZ'], {'name': 'English Fallback Inc.', 'industry': '科技'})
        self.assertEqual(labels['999999.SZ'], {'name': None, 'industry': None})

    def test_missing_reference_files_do_not_raise(self):
        missing = Path(self.tmp.name) / 'missing'
        directory = SymbolDirectory(missing / 'stocks.db', missing / 'industry_static.csv',
                                    industry_reader=lambda: {})
        with self.assertLogs('paper_trading.dashboard.symbol_info', level='WARNING'):
            labels = directory.labels(['600001.SH'])
        self.assertEqual(labels, {'600001.SH': {'name': None, 'industry': None}})

    def test_refreshes_labels_when_reference_data_changes(self):
        directory = SymbolDirectory(self.db_path, self.panel, industry_reader=lambda: {})
        self.assertEqual(directory.labels(['000001.SZ'])['000001.SZ']['name'], '平安银行')
        self.assertEqual(directory.labels(['600003.SH'])['600003.SH']['industry'], '公用事业')
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE ts_stock_basic SET name='平安银行新' WHERE ts_code='000001.SZ'")
            db.commit()
        self.write_panel({'600003.SH': 'Energy', '600001.SH': 'Industrials'})
        self.assertEqual(directory.labels(['000001.SZ'])['000001.SZ']['name'], '平安银行新')
        self.assertEqual(directory.labels(['600003.SH'])['600003.SH']['industry'], '能源')

    def test_unreadable_database_keeps_panel_industries(self):
        broken = Path(self.tmp.name) / 'broken.db'
        broken.write_bytes(b'not a sqlite database')
        directory = SymbolDirectory(broken, self.panel, industry_reader=lambda: {})
        with self.assertLogs('paper_trading.dashboard.symbol_info', level='WARNING'):
            labels = directory.labels(['600003.SH'])
        self.assertEqual(labels, {'600003.SH': {'name': None, 'industry': '公用事业'}})

    def test_mysql_industries_override_legacy_labels_and_refresh(self):
        mysql = {
            '600001.SH': '银行',
            '600003.SH': '电力设备',
            '510300.SH': '电力设备',
        }
        directory = SymbolDirectory(self.db_path, self.panel, industry_reader=lambda: mysql,
                                    mysql_refresh_seconds=0)
        labels = directory.labels(['600001.SH', '600002.SZ', '600003.SH', '510300.SH'])
        self.assertEqual(labels['600001.SH'], {'name': '平安测试', 'industry': '银行'})
        self.assertEqual(labels['600002.SZ'], {'name': '能源测试', 'industry': '能源'})
        self.assertEqual(labels['600003.SH'], {'name': '无行业测试', 'industry': '电力设备'})
        self.assertEqual(labels['510300.SH'],
                         {'name': '沪深300ETF', 'industry': '指数基金 · 沪深300'})

        mysql.clear()
        mysql['600002.SZ'] = '石油石化'
        labels = directory.labels(['600001.SH', '600002.SZ', '600003.SH'])
        self.assertEqual(labels['600001.SH'], {'name': '平安测试', 'industry': '金融'})
        self.assertEqual(labels['600002.SZ'], {'name': '能源测试', 'industry': '石油石化'})
        self.assertEqual(labels['600003.SH'], {'name': '无行业测试', 'industry': '公用事业'})

    def test_mysql_failure_keeps_legacy_labels_available(self):
        def unavailable():
            raise OSError('database offline')

        directory = SymbolDirectory(self.db_path, self.panel, industry_reader=unavailable,
                                    mysql_refresh_seconds=0)
        with self.assertLogs('paper_trading.dashboard.symbol_info', level='WARNING'):
            labels = directory.labels(['600001.SH'])
        self.assertEqual(labels, {'600001.SH': {'name': '平安测试', 'industry': '金融'}})


class SnapshotLabelTests(unittest.TestCase):
    def test_detail_rows_and_orders_receive_security_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'book.sqlite3'
            now = datetime.now(CHINA)
            stamp = int(now.timestamp() * 1000)
            day = now.strftime('%Y%m%d')
            with closing(Ledger(path, create_model(10000), SMALL_FINGERPRINT)) as ledger:
                ledger.heartbeat(stamp, day)
                ledger.set_plan(stamp, {'600001.SH': 100, '000926.SZ': 100}, {})
                with ledger.transaction():
                    ledger.state['positions']['600001.SH'] = {'quantity': 100, 'available': 100, 'cost': 90_000}
                    ledger.state['marks']['600001.SH'] = {'price': 10000, 'timestamp': stamp}
                    ledger.state['orders'].append({
                        'id': ledger.state['next_order'], 'symbol': '600001.SH', 'side': 'BUY',
                        'quantity': 100, 'remaining': 0, 'limit': 10000, 'reference': 10000,
                        'tax': 0, 'plan_day': day, 'status': 'FILLED', 'turnover': 100000,
                        'fee': 0, 'reason': None, 'created': stamp,
                    })
                    ledger.state['next_order'] += 1
            entries = {'book': Experiment('book', '实验', path)}
            directory = FakeDirectory()
            with patch.object(BenchmarkFeed, 'snapshot_quotes', return_value={}), \
                    ThreadingHTTPServer(('127.0.0.1', 0), handler_for(entries, directory)) as server:
                thread = Thread(target=server.handle_request)
                thread.start()
                with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=3)) as client:
                    client.request('GET', '/api/experiments/book/snapshot')
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    data = json.load(response)
                thread.join(3)
            self.assertEqual(directory.requested, {'600001.SH', '000926.SZ'})
            self.assertEqual([row['symbol'] for row in data['positions']], ['600001.SH'])
            self.assertEqual([row['symbol'] for row in data['targets']], ['000926.SZ', '600001.SH'])
            self.assertEqual([row['symbol'] for row in data['orders']], ['600001.SH'])
            for section in ('positions', 'targets', 'orders'):
                for row in data[section]:
                    self.assertEqual(row['name'], f"名称-{row['symbol']}")
                    self.assertEqual(row['industry'], f"行业-{row['symbol']}")


if __name__ == '__main__':
    unittest.main()
