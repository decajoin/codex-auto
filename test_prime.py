import contextlib
import copy
import io
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import codex_auto as app


class PrimeTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.row = dict(account='acc1', fingerprint='test-login', eligible=True, windows=[
            dict(duration_mins=300, remaining=100, resets_at=self.now + 18000)])
        self.cfg = app.load_settings(app.ROOT / 'settings.example.json')
        self.args = SimpleNamespace(account='acc1', session=None, last=False,
                                    exec_mode=False, cwd=None, dry_run=False,
                                    settings=str(app.ROOT / 'settings.example.json'), model=None, effort=None)

    def test_idle_can_start(self):
        self.assertTrue(app.prime_decision(self.row, self.now)[0])

    def test_active_and_rounded_full_windows_skip(self):
        for remaining in (99, 100):
            row = copy.deepcopy(self.row)
            row['windows'][0].update(remaining=remaining, resets_at=self.now + 10000)
            self.assertFalse(app.prime_decision(row, self.now)[0])

    def test_missing_quota_or_busy_skip(self):
        self.assertFalse(app.prime_decision(dict(eligible=False), self.now)[0])
        self.assertFalse(app.prime_decision(dict(eligible=True, windows=[]), self.now)[0])
        self.assertFalse(app.prime_decision(self.row, self.now, busy=True)[0])

    def test_previous_attempt_blocks_duplicate(self):
        self.assertFalse(app.prime_decision(self.row, self.now, dict(resets_at=self.now + 500))[0])
        self.assertTrue(app.prime_decision(self.row, self.now, dict(resets_at=self.now - 1))[0])

    def test_dry_run_never_sends_request(self):
        self.args.dry_run = True
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, 'query', AsyncMock(return_value=self.row)), \
                patch.object(app.subprocess, 'Popen') as popen, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app.prime(self.args, self.cfg, app.Store(directory), []), 0)
            popen.assert_not_called()

    def test_success_sends_pinned_exec_once_and_records(self):
        proc = Mock()
        proc.wait.return_value = 0
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, 'query', AsyncMock(return_value=self.row)), \
                patch.object(app.subprocess, 'Popen', return_value=proc) as popen, \
                contextlib.redirect_stdout(io.StringIO()):
            store = app.Store(directory)
            self.assertEqual(app.prime(self.args, self.cfg, store, []), 0)
            command = popen.call_args.args[0]
            self.assertIn('exec', command)
            self.assertEqual(command[command.index('--account') + 1], 'acc1')
            self.assertIn('--ignore-rules', command)
            self.assertEqual(app.prime(self.args, self.cfg, store, []), 2)
            self.assertEqual(popen.call_count, 1)
            with store.transaction() as data:
                self.assertEqual(data['primes']['test-login']['status'], 'request_completed')

    def test_failed_request_is_not_retried(self):
        proc = Mock()
        proc.wait.return_value = 2
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(app, 'query', AsyncMock(return_value=self.row)), \
                patch.object(app.subprocess, 'Popen', return_value=proc) as popen, \
                contextlib.redirect_stdout(io.StringIO()):
            store = app.Store(directory)
            self.assertEqual(app.prime(self.args, self.cfg, store, []), 2)
            self.assertEqual(app.prime(self.args, self.cfg, store, []), 2)
            self.assertEqual(popen.call_count, 1)


if __name__ == '__main__':
    unittest.main()
