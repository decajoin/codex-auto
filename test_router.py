import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import codex_auto as app


def make_cfg(account_names=('acc1', 'acc2', 'acc3')):
    return app.normalize_config({
        'binary': '/usr/local/bin/codex',
        'sqlite_home': '/tmp/codex-shared-sqlite',
        'model': 'gpt-6.1-sol',
        'effort': 'medium',
        'min_remaining_percent': 5,
        'refresh_priority_minutes': 60,
        'busy_penalty': 20,
        'query_timeout_seconds': 30,
        'accounts': {
            name: {'home': f'/tmp/codex-test-{name}', 'weight': 1.0, 'label': f'lbl-{name}', 'aliases': [str(i + 1)]}
            for i, name in enumerate(account_names)
        },
    })


class RouterTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()

    def row(self, name, left=80, minutes=240):
        return dict(account=name, eligible=True, windows=[
            dict(remaining=left, reset_in_mins=minutes),
            dict(remaining=90, reset_in_mins=6000)])

    def select(self, rows, cfg=None, **kw):
        return app.choose(rows, cfg or self.cfg, kw.pop('active', {}), **kw)[0]['account']

    def test_example_settings_loads_cleanly(self):
        cfg = app.load_settings(app.ROOT / 'settings.example.json')
        self.assertGreaterEqual(len(cfg['accounts']), 2)
        self.assertEqual(app.resolve_account_name('private', cfg), 'acc1')
        self.assertEqual(app.resolve_account_name('2', cfg), 'acc2')

    def test_dynamic_account_counts_one_to_five(self):
        cfg1 = make_cfg(('solo',))
        self.assertEqual(self.select([self.row('solo', 75)], cfg=cfg1), 'solo')
        with self.assertRaises(ValueError):
            self.select([self.row('solo', 75)], cfg=cfg1, exclude='solo')

        names = ('a1', 'a2', 'a3', 'a4', 'a5')
        cfg5 = make_cfg(names)
        cfg5['accounts']['a4']['weight'] = 1.5
        self.assertEqual(app.resolve_account_name('4', cfg5), 'a4')
        self.assertEqual(app.resolve_account_name('lbl-a5', cfg5), 'a5')
        rows5 = [self.row(n, 70 + i * 2) for i, n in enumerate(names)]
        self.assertEqual(self.select(rows5, cfg=cfg5), 'a4')

    def test_headroom(self):
        self.assertEqual(self.select([self.row('acc1', 70), self.row('acc3', 90)]), 'acc3')

    def test_urgent(self):
        self.assertEqual(self.select([self.row('acc1', 70, 10), self.row('acc3', 90)]), 'acc1')

    def test_keep_original(self):
        self.assertEqual(self.select([self.row('acc1', 70), self.row('acc3', 90)], preferred='acc1'), 'acc1')

    def test_switch(self):
        self.assertEqual(self.select([self.row('acc1'), self.row('acc3')], exclude='acc1'), 'acc3')

    def test_force(self):
        self.assertEqual(self.select([self.row('acc1'), self.row('acc3')], forced='acc3'), 'acc3')

    def test_force_excluded(self):
        with self.assertRaises(ValueError):
            self.select([self.row('acc1')], forced='acc1', exclude='acc1')

    def test_unavailable(self):
        row = self.row('acc1')
        row['eligible'] = False
        with self.assertRaises(ValueError):
            self.select([row])

    def test_busy(self):
        self.assertEqual(self.select([self.row('acc1', 90), self.row('acc3', 80)], active={'a': dict(account='acc1')}), 'acc3')

    def test_weight(self):
        self.cfg['accounts']['acc3']['weight'] = 1.5
        self.assertEqual(self.select([self.row('acc1', 90), self.row('acc3', 80)]), 'acc3')

    def test_identities_same_workspace(self):
        self.assertNotEqual(app.fingerprint('workspace', 'u1'), app.fingerprint('workspace', 'u2'))

    def test_no_route_override(self):
        for extra in [['--remote=x'], ['-m', 'other'], ['sqlite_home = "foo"'], ['model_reasoning_effort="high"']]:
            with self.assertRaises(ValueError):
                app.validate_extra(extra)

    def test_passthrough(self):
        app.validate_extra(['--skip-git-repo-check', '--ignore-user-config', 'Do not use tools.'])

    def test_lock_contention(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(tmp)
            holders = []
            app.acquire_session_lock(store, 'test', holders)
            with self.assertRaises(ValueError):
                app.acquire_session_lock(store, 'test', [])
            holders[0].close()
            holders = []
            app.acquire_session_lock(store, 'test', holders)
            holders[0].close()

    def test_state_cleanup_and_session_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(tmp)
            with store.transaction() as data:
                data['sessions']['test'] = dict(account='acc1')
                data['active']['dead'] = dict(pid=99999999, process_key='bad')
                data['active']['alive'] = dict(pid=os.getpid(), process_key=app.process_key(os.getpid()))
            with store.transaction() as data:
                self.assertNotIn('dead', data['active'])
                self.assertIn('alive', data['active'])
                self.assertIn('test', data['sessions'])
            self.assertEqual((Path(tmp) / 'state.json').stat().st_mode & 0o777, 0o600)

    def test_exec_threads_need_not_have_user_event_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            with sqlite3.connect(Path(tmp) / 'state_5.sqlite') as db:
                db.execute('CREATE TABLE threads (id,cwd,model,reasoning_effort,updated_at,creator_account_id,creator_user_id,archived,has_user_event)')
                db.execute("INSERT INTO threads VALUES ('test','/tmp','model','medium',1,'account','user',0,0)")
            self.assertIn('test', app.threads(dict(sqlite_home=tmp)))

    def query_fixture(self, primary=80, secondary=90, stale=False, reached=None, missing=False):
        bucket = dict(primary=dict(usedPercent=100 - primary, windowDurationMins=300, resetsAt=app.time.time() + (-100 if stale else 1000)),
                      secondary=dict(usedPercent=100 - secondary, windowDurationMins=10080, resetsAt=app.time.time() + 6000),
                      rateLimitReachedType=reached)
        replies = [json.dumps(dict(id=1, result={})).encode() + b'\n',
                   json.dumps(dict(id=2, result={} if missing else dict(rateLimits=bucket))).encode() + b'\n']
        proc = SimpleNamespace(returncode=None, stdin=SimpleNamespace(write=lambda _: None, drain=AsyncMock()),
                               stdout=SimpleNamespace(readline=AsyncMock(side_effect=replies)), wait=AsyncMock())
        proc.terminate = lambda: setattr(proc, 'returncode', 0)
        with patch.object(app, 'identity', return_value='test'), patch.object(app.asyncio, 'create_subprocess_exec', AsyncMock(return_value=proc)):
            return app.asyncio.run(app.query('acc1', self.cfg['accounts']['acc1'], self.cfg))

    def test_query_exhausted_primary(self):
        self.assertFalse(self.query_fixture(primary=0)['eligible'])

    def test_query_exhausted_week(self):
        self.assertFalse(self.query_fixture(secondary=0)['eligible'])

    def test_query_stale(self):
        self.assertFalse(self.query_fixture(stale=True)['eligible'])

    def test_query_missing(self):
        self.assertFalse(self.query_fixture(missing=True)['eligible'])

    def test_query_server_limit(self):
        self.assertFalse(self.query_fixture(reached='test')['eligible'])

    def test_query_healthy(self):
        row = self.query_fixture()
        self.assertTrue(row['eligible'])
        self.assertEqual(row['windows'][0]['remaining'], 80)


if __name__ == '__main__':
    unittest.main()
