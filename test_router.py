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


class ResumeAccountPickerTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_cfg()

    def quota_row(self, name, remaining=80, eligible=True, ok=True):
        return dict(
            account=name,
            display_name=app.display_account(name, self.cfg),
            fingerprint='fp-' + name,
            ok=ok,
            plan='team',
            windows=[dict(window='primary', remaining=remaining, duration_mins=300, resets_at=app.time.time() + 3600, reset_in_mins=60)],
            eligible=eligible,
            reason='可用' if eligible else '额度不足',
        )

    def test_pick_account_fzf_retries_ineligible_and_esc(self):
        quotas = [self.quota_row('acc1', 70), self.quota_row('acc2', 90), self.quota_row('acc3', 0, eligible=False)]
        replies = [
            SimpleNamespace(returncode=0, stdout='lbl-acc3 ...\tacc3\n'),
            SimpleNamespace(returncode=0, stdout='lbl-acc2 ...\tacc2\n'),
        ]
        with patch.object(app.subprocess, 'run', side_effect=replies) as run_mock:
            chosen = app.pick_account(quotas, self.cfg, {}, current_account='acc1', session_title='Demo', use_fzf=True)
        self.assertEqual(chosen, 'acc2')
        self.assertEqual(run_mock.call_count, 2)
        self.assertIn('不可用', ' '.join(run_mock.call_args_list[1].args[0]))

        with patch.object(app.subprocess, 'run', return_value=SimpleNamespace(returncode=130, stdout='')):
            self.assertIsNone(app.pick_account(quotas, self.cfg, {}, current_account='acc1', use_fzf=True))

    def test_pick_account_status_view(self):
        import io
        quotas = [self.quota_row('acc1', 70), self.quota_row('acc2', 90), self.quota_row('acc3', 0, eligible=False)]
        with patch.object(app.sys, 'stdin', io.StringIO('3\n2\n')), patch.object(app.sys, 'stderr', io.StringIO()):
            self.assertEqual(app.pick_account(quotas, self.cfg, {}, current_account='acc1', status_view=True), 'acc2')
        with patch.object(app.sys, 'stdin', io.StringIO('lbl-acc1\n')), patch.object(app.sys, 'stderr', io.StringIO()):
            self.assertEqual(app.pick_account(quotas, self.cfg, {}, current_account='acc2', status_view=True), 'acc1')
        with patch.object(app.sys, 'stdin', io.StringIO('\n')), patch.object(app.sys, 'stderr', io.StringIO()):
            self.assertIsNone(app.pick_account(quotas, self.cfg, {}, current_account='acc1', status_view=True))
        with patch.object(app.sys, 'stdin', io.StringIO('')), patch.object(app.sys, 'stderr', io.StringIO()):
            self.assertIs(app.pick_account(quotas, self.cfg, {}, current_account='acc1', status_view=True), app._PICK_EOF)

    def test_pick_session_ctrl_a_ctrl_s_and_fallback(self):
        import io
        sid = '11111111-1111-1111-1111-111111111111'
        dbrows = {sid: dict(id=sid, cwd='/tmp', model='gpt-6.1-sol', reasoning_effort='medium',
                            updated_at=1700000000, creator_account_id='a', creator_user_id='u', title='My Task')}
        tracked = {sid: dict(account='acc1')}
        quotas = [self.quota_row('acc1', 70), self.quota_row('acc2', 95), self.quota_row('acc3', 50)]
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(tmp)
            fake_tty = SimpleNamespace(isatty=lambda: True, fileno=lambda: 0, write=lambda _: None, flush=lambda: None)
            term_size = os.terminal_size((120, 30))

            fzf_calls = [
                SimpleNamespace(returncode=0, stdout=f'\nctrl-a\nline\tMy Task\tlbl-acc1\t/tmp\t{sid}\n'),
                SimpleNamespace(returncode=130, stdout=''),
                SimpleNamespace(returncode=0, stdout=f'\nctrl-a\nline\tMy Task\tlbl-acc1\t/tmp\t{sid}\n'),
                SimpleNamespace(returncode=0, stdout='lbl-acc2 ...\tacc2\n'),
            ]
            with (
                patch.object(app.sys, 'stdin', fake_tty),
                patch.object(app.sys, 'stderr', fake_tty),
                patch.object(os, 'get_terminal_size', return_value=term_size),
                patch.object(app.shutil, 'which', return_value='/usr/bin/fzf'),
                patch.dict(os.environ, {'TERM': 'xterm-256color'}),
                patch.object(app, 'identity', side_effect=ValueError),
                patch.object(app, 'query_all', AsyncMock(return_value=quotas)),
                patch.object(app.subprocess, 'run', side_effect=fzf_calls),
            ):
                choice = app.pick_session(dbrows, tracked, self.cfg, '/tmp', store=store)
            self.assertEqual(choice[:3], ('resume', sid, 'acc2'))
            self.assertIsNotNone(choice[3])

            fake_in = io.StringIO('lbl-acc2\n')
            fake_in.isatty = lambda: True
            fake_in.fileno = lambda: 0
            with (
                patch.object(app.sys, 'stdin', fake_in),
                patch.object(app.sys, 'stderr', fake_tty),
                patch.object(os, 'get_terminal_size', return_value=term_size),
                patch.object(app.shutil, 'which', return_value='/usr/bin/fzf'),
                patch.dict(os.environ, {'TERM': 'xterm-256color'}),
                patch.object(app, 'identity', side_effect=ValueError),
                patch.object(app, 'query_all', AsyncMock(return_value=quotas)),
                patch.object(app.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=f'\nctrl-s\nline\tMy Task\tlbl-acc1\t/tmp\t{sid}\n')),
            ):
                choice_s = app.pick_session(dbrows, tracked, self.cfg, '/tmp', store=store)
            self.assertEqual(choice_s[:3], ('resume', sid, 'acc2'))

            fake_in2 = io.StringIO('1@lbl-acc1\n')
            fake_in2.isatty = lambda: True
            fake_in2.fileno = lambda: 0
            with (
                patch.object(app.sys, 'stdin', fake_in2),
                patch.object(app.sys, 'stderr', io.StringIO()),
                patch.object(os, 'get_terminal_size', return_value=term_size),
                patch.object(app.shutil, 'which', return_value=None),
                patch.object(app, 'identity', side_effect=ValueError),
            ):
                choice_fb = app.pick_session(dbrows, tracked, self.cfg, '/tmp', store=store)
            self.assertEqual(choice_fb, ('resume', sid, 'acc1', None))

    def test_main_resume_reuses_prefetched_quotas_and_forces_account(self):
        import io
        sid = '11111111-1111-1111-1111-111111111111'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with sqlite3.connect(root / 'state_5.sqlite') as db:
                db.execute('CREATE TABLE threads (id,cwd,model,reasoning_effort,updated_at,creator_account_id,creator_user_id,archived,name,title)')
                db.execute("INSERT INTO threads VALUES (?,'/tmp','gpt-6.1-sol','medium',1700000000,'acc','usr',0,'','Demo')", (sid,))
            cfg = json.loads((app.ROOT / 'settings.example.json').read_text())
            cfg['sqlite_home'] = str(root)
            settings = root / 'settings.json'
            settings.write_text(json.dumps(cfg))
            store = app.Store(root / 'state')
            with store.transaction() as data:
                data['sessions'][sid] = dict(account='acc1', fingerprint='fp-acc1', cwd='/tmp', model='gpt-6.1-sol', effort='medium')
            quotas = [self.quota_row('acc1', 90), self.quota_row('acc2', 80), self.quota_row('acc3', 70)]
            prefetched = (quotas, app.time.monotonic())
            stdout = io.StringIO()
            with (
                patch.object(app.sys, 'argv', ['codex-auto', 'resume', '--dry-run', '--settings', str(settings), '--state-dir', str(store.path)]),
                patch.object(app.sys, 'stdout', stdout),
                patch.object(app.sys, 'stderr', io.StringIO()),
                patch.object(app, 'pick_session', return_value=('resume', sid, 'acc2', prefetched)),
                patch.object(app, 'query_all', AsyncMock()) as qmock,
            ):
                code = app.main()
            self.assertEqual(code, 0)
            qmock.assert_not_called()
            out = json.loads(stdout.getvalue())
            self.assertEqual(out['account'], 'acc2')
            self.assertIn('手动指定账号', out['reason'])


if __name__ == '__main__':
    unittest.main()
