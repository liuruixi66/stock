from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from paper_trading.dashboard import supervisor
from paper_trading.dashboard.server import read_ledger
from paper_trading.local_paper import Ledger
from paper_trading.run_k9_factor_paper import create_model


class PoolTests(TestCase):
    def test_signal_date_and_count_follow_the_latest_decision(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'book.sqlite3'
            with closing(Ledger(path, create_model(10000), 'factor_combo_20261209_v1|example')) as ledger:
                self.assertNotIn('count', read_ledger(path)['pool'])
                for day, size in [('20261228', 4010), ('20261229', 4120)]:
                    with ledger.transaction():
                        ledger.event(1000, 'SIGNAL', dict(previous_day=day, candidate_count=size))
                        ledger.event(1001, 'QUOTE', {})
                    pool = read_ledger(path)['pool']
                    self.assertEqual((pool['day'], pool['count']), (day, size))
                    self.assertEqual(read_ledger(path, summary_only=True)['pool'], pool)
                    self.assertIn('创业板', pool['scope'])

    def test_v2_does_not_treat_retention_mask_as_candidate_count(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'book.sqlite3'
            with closing(Ledger(path, create_model(100000), 'tfregime25a/full_a_daily_v2|test')) as ledger:
                with ledger.transaction():
                    ledger.event(1000, 'TF_DECISION_FROZEN', {'day': '20261229', 'eligible': 4910})
                self.assertNotIn('count', read_ledger(path)['pool'])
                with ledger.transaction():
                    ledger.event(1001, 'TF_FULL_A_SIGNAL', {'signal_day': '20261230', 'eligible_count': 3012})
                self.assertEqual(read_ledger(path)['pool']['count'], 3012)


class MonitorTests(TestCase):
    def test_probe_requires_both_ui_and_experiments(self):
        with patch.object(supervisor.http.client, 'HTTPConnection') as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 200
            html = b'<h1 id="experiment-title"></h1><script src="/app.js"></script>'
            response.read.side_effect = [html, b'[]', html, b'[{"id":"k9","name":"K9"}]']
            self.assertEqual(supervisor.probe(), 'unhealthy')
            self.assertEqual(supervisor.probe(), 'ok')
            conn.return_value.connect.side_effect = ConnectionRefusedError()
            self.assertEqual(supervisor.probe(), 'offline')

    def monitor(self, states, procs):
        with patch.object(supervisor, 'PAUSE') as pause, patch.object(supervisor, 'probe', side_effect=states), \
                patch.object(supervisor, 'launch', side_effect=procs) as launch, patch.object(supervisor.time, 'sleep'):
            pause.exists.side_effect = [False] * len(states) + [True]
            supervisor.supervise()
            return launch.call_count

    def test_never_kill_or_replace_an_unowned_listener(self):
        self.assertEqual(self.monitor(['ok', 'unhealthy', 'unhealthy', 'unhealthy'], []), 0)

    def test_exited_server_is_restarted_and_pause_closes_only_owned_process(self):
        old, new = Mock(), Mock()
        old.poll.return_value = 1
        new.poll.return_value = None
        self.assertEqual(self.monitor(['offline', 'offline'], [old, new]), 2)
        old.terminate.assert_not_called()
        new.terminate.assert_called_once()

    def test_consecutive_failures_required_for_restart(self):
        old, new = Mock(), Mock()
        old.poll.return_value = new.poll.return_value = None
        states = ['offline', 'unhealthy', 'unhealthy', 'ok', 'unhealthy', 'unhealthy', 'unhealthy', 'offline']
        self.assertEqual(self.monitor(states, [old, new]), 2)
        old.terminate.assert_called_once()
        new.terminate.assert_called_once()
