import json
import tempfile
import unittest
from pathlib import Path

from tools.audit_qmt_dividends import audit


class DividendAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.log = self.root / 'log.txt'
        self.operations = self.root / 'trades.txt'
        self.operations.write_text(
            '\u64cd\u4f5c\u65f6\u95f4\t\u64cd\u4f5c\u7c7b\u578b\t'
            '\u64cd\u4f5c\u4ef7\u683c\t\u6570\u91cf\t\u4ea4\u6613\u8d39\u7528\n'
            '2020-01-02 15:00:00\t\u4e70\u5165\t100\t100\t5\n', encoding='gb18030')

    def write_log(self, final_cash=9990, extra=''):
        accounts = [
            {'date': '20200102', 'available_funds': 20000, 'held_shares': {}},
            {'date': '20200103', 'available_funds': final_cash,
             'held_shares': {'511880.SH': 100}},
        ]
        event = {'date': '20200103', 'query': 'dividend_factors:511880.SH',
                 'status': 'returned', 'raw_response': '{1: [2,0,0,0,0,0,1.02]}'}
        self.log.write_text(
            extra + 'start back test mode\n'
            + '\n'.join('ACCOUNT_AUDIT_V1: ' + json.dumps(a) for a in accounts)
            + '\nBROKER_DATA_AUDIT_V1: ' + json.dumps(event), encoding='utf-8')

    def test_exact_cash_reconciliation_and_indicative_not_corrected_dividends(self):
        self.write_log()
        result = audit(self.log, self.operations)
        self.assertTrue(result['all_cash_changes_explained_by_trades'])
        self.assertEqual(result['max_abs_cash_residual'], 0)
        self.assertEqual(result['indicative_dividend_total'], 200)
        self.assertFalse(result['dividend_events'][0]['entitlement_verified'])
        self.assertNotIn('corrected_nav', result)

    def test_non_trade_cash_change_is_not_silently_removed(self):
        self.write_log(final_cash=10190)
        result = audit(self.log, self.operations)
        self.assertFalse(result['all_cash_changes_explained_by_trades'])
        self.assertEqual(result['max_abs_cash_residual'], 200)

    def test_only_last_run_is_analyzed(self):
        self.write_log(extra='start back test mode\nACCOUNT_AUDIT_V1: bad old data\n')
        self.assertEqual(audit(self.log, self.operations)['log_run_count'], 2)

    def test_mismatched_export_dates_and_final_day_trades_fail(self):
        self.write_log()
        original = self.operations.read_text(encoding='gb18030')
        for date in ('2019-12-31', '2020-01-03'):
            with self.subTest(date=date):
                self.operations.write_text(original.replace('2020-01-02', date),
                                           encoding='gb18030')
                with self.assertRaises(ValueError):
                    audit(self.log, self.operations)

    def test_invalid_assumptions_fail(self):
        self.write_log()
        for slippage in (-1, float('nan'), 1):
            with self.assertRaises(ValueError):
                audit(self.log, self.operations, slippage=slippage)


if __name__ == '__main__':
    unittest.main()
