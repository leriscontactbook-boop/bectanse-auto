import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class SharedCalendarRecoveryTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).parents[1] / 'copy_trading' / 'economic_news.py'
        spec = importlib.util.spec_from_file_location('isolated_economic_news', path)
        self.news = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.news)
        self.news._next_retry_at = 2000
        self.news._cache = self.snapshot(600)

    @staticmethod
    def snapshot(observed_at, events=None):
        return dict(observed_at=observed_at, events=events or [], source='OTHER_WORKER')

    def read_shared(self, read, now=1000):
        with patch.dict('os.environ', {'BECTANSE_SHARED_SNAPSHOTS': '1'}), patch.dict(
            sys.modules, {'runtime_snapshots': SimpleNamespace(read=read)}
        ):
            return self.news.current(now)

    def test_stale_worker_recovers_from_fresh_shared_snapshot(self):
        result = self.read_shared(Mock(return_value=self.snapshot(990)))
        self.assertFalse(result['blocked'])
        self.assertEqual(result['observed_at'], 990)

    def test_shared_high_impact_event_still_blocks(self):
        event = dict(at=1000, currency='USD', title='Employment')
        result = self.read_shared(Mock(return_value=self.snapshot(990, [event])))
        self.assertEqual(result['reason'], 'NEWS_HIGH_IMPACT_WINDOW')

    def test_stale_shared_snapshot_is_not_retimed(self):
        result = self.read_shared(Mock(return_value=self.snapshot(650)))
        self.assertEqual(result['reason'], 'NEWS_CALENDAR_UNAVAILABLE')
        self.assertLessEqual(self.news._cache['observed_at'], 650)

    def test_fresh_memory_does_not_query_shared_store(self):
        self.news._cache = self.snapshot(990)
        read = Mock(side_effect=AssertionError('unnecessary read'))
        self.assertFalse(self.read_shared(read)['blocked'])
        read.assert_not_called()

    def test_shared_store_failure_is_bounded_and_fail_closed(self):
        read = Mock(side_effect=RuntimeError('database unavailable'))
        self.assertEqual(self.read_shared(read)['reason'], 'NEWS_CALENDAR_UNAVAILABLE')
        self.assertEqual(self.read_shared(read, 1001)['reason'], 'NEWS_CALENDAR_UNAVAILABLE')
        self.assertEqual(read.call_count, 1)
        read.side_effect = None
        read.return_value = self.snapshot(1004)
        self.assertFalse(self.read_shared(read, 1006)['blocked'])

    def test_malformed_shared_snapshot_remains_blocked(self):
        result = self.read_shared(Mock(return_value={'events': 'invalid'}))
        self.assertEqual(result['reason'], 'NEWS_CALENDAR_UNAVAILABLE')


if __name__ == '__main__':
    unittest.main()
