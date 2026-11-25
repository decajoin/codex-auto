import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import codex_update as app


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.args = SimpleNamespace(dry_run=False, version='0.167.2', account=None,
                                    session=None, last=False, exec_mode=False,
                                    model=None, effort=None, cwd=None, json=False)
        self.cfg = dict(accounts={})
        self.make_install('shared', ['acc1', 'acc2', 'acc3'])
        self.cfg['binary'] = str(self.root / 'acc3/packages/standalone/current/bin/codex')

    def make_install(self, label, accounts):
        install = self.root / label
        release = install / 'releases/old'
        (release / 'bin').mkdir(parents=True, exist_ok=True)
        self.write_binary(release / 'bin/codex', '0.167.1')
        (release / 'codex-package.json').write_text(json.dumps(dict(
            version='0.167.1', target='x86_64-unknown-linux-musl', entrypoint='bin/codex')))
        (install / 'current').symlink_to(release)
        for name in accounts:
            home = self.root / name
            selector = home / 'packages/standalone/current'
            if selector.is_symlink():
                selector.unlink()
            selector.parent.mkdir(parents=True, exist_ok=True)
            selector.symlink_to(install / 'current')
            self.cfg['accounts'][name] = dict(home=str(home))
        return install / 'current'

    def write_binary(self, path, version):
        path.write_text(f'#!/bin/sh\nprintf "codex-cli {version}\\n"\n')
        path.chmod(0o755)

    def download(self, url, destination, version='0.167.2'):
        with tarfile.open(destination, 'w:gz') as archive:
            manifest = dict(version=version, target='x86_64-unknown-linux-musl', entrypoint='bin/codex')
            for name, data, mode in [
                ('bin/codex', f'#!/bin/sh\nprintf "codex-cli {version}\\n"\n'.encode(), 0o755),
                ('codex-package.json', json.dumps(manifest).encode(), 0o644),
                ('codex-resources/test.txt', b'resource', 0o644),
            ]:
                member = tarfile.TarInfo(name)
                member.size, member.mode = len(data), mode
                archive.addfile(member, io.BytesIO(data))

    def test_shared_install_downloaded_once_and_accounts_preserved(self):
        for account in self.cfg['accounts'].values():
            (Path(account['home']) / 'auth.json').write_text('untouched')
        old = (self.root / 'shared/current').resolve()
        with patch.object(app, 'download_package', side_effect=self.download) as download:
            self.assertEqual(app.update(self.args, self.cfg, []), 0)
        self.assertEqual(download.call_count, 1)
        for account in self.cfg['accounts'].values():
            self.assertEqual(app.version_of(app.selector_for(account['home']) / 'bin/codex'), '0.167.2')
            self.assertEqual((Path(account['home']) / 'auth.json').read_text(), 'untouched')
        self.assertTrue((old / 'bin/codex').exists())
        self.assertTrue((self.root / 'shared/current/codex-resources/test.txt').exists())

    def test_independent_install_also_updated(self):
        self.make_install('separate', ['acc3'])
        with patch.object(app, 'download_package', side_effect=self.download) as download:
            self.assertEqual(app.update(self.args, self.cfg, []), 0)
        self.assertEqual(download.call_count, 2)
        self.assertEqual(app.version_of(self.cfg['binary']), '0.167.2')

    def test_prepare_failure_does_not_switch_any_install(self):
        self.make_install('separate', ['acc3'])
        calls = 0

        def download(url, destination):
            nonlocal calls
            calls += 1
            self.download(url, destination, '0.167.2' if calls == 1 else '0.1.0')

        with patch.object(app, 'download_package', side_effect=download):
            with self.assertRaises(ValueError):
                app.update(self.args, self.cfg, [])
        self.assertEqual(app.version_of(self.root / 'shared/current/bin/codex'), '0.167.1')
        self.assertEqual(app.version_of(self.cfg['binary']), '0.167.1')

    def test_switch_failure_rolls_back(self):
        self.make_install('separate', ['acc3'])
        replace = app.replace_link
        calls = 0

        def fail_second(selector, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('simulated switch failure')
            replace(selector, target)

        with patch.object(app, 'download_package', side_effect=self.download), \
                patch.object(app, 'replace_link', side_effect=fail_second):
            with self.assertRaises(OSError):
                app.update(self.args, self.cfg, [])
        self.assertEqual(app.version_of(self.root / 'shared/current/bin/codex'), '0.167.1')
        self.assertEqual(app.version_of(self.cfg['binary']), '0.167.1')

    def test_dry_run_offline_and_no_install_changes(self):
        self.args.dry_run, self.args.version = True, None
        before = (self.root / 'shared/current').readlink()
        with patch.object(app.urllib.request, 'urlopen', side_effect=AssertionError('network')):
            self.assertEqual(app.update(self.args, self.cfg, []), 0)
        self.assertEqual((self.root / 'shared/current').readlink(), before)
        self.assertFalse((self.root / 'shared/install.lock').exists())

    def test_archive_cannot_write_outside_staging(self):
        archive = self.root / 'bad.tar.gz'
        with tarfile.open(archive, 'w:gz') as package:
            entry = tarfile.TarInfo('../../escaped')
            package.addfile(entry, io.BytesIO(b''))
        with self.assertRaises(tarfile.TarError):
            app.prepare_package(archive, self.root / 'unpacked', '0.167.2', 'target')
        self.assertFalse((self.root.parent / 'escaped').exists())

    def test_bad_version_and_incompatible_options_rejected(self):
        self.args.version = '../../other'
        with self.assertRaises(ValueError):
            app.update(self.args, self.cfg, [])
        self.args.account = 'acc3'
        with self.assertRaises(ValueError):
            app.update(self.args, self.cfg, [])


if __name__ == '__main__':
    unittest.main()
