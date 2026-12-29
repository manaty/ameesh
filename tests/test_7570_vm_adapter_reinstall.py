# SPDX-License-Identifier: AGPL-3.0-only
"""R3 boundaries and publication on a fake /opt; no root, sudo or network."""
import datetime as dt
import fcntl
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from ameesh import vm_adapter


ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / 'deploy/vm-adapter/remote'
SPEC = importlib.util.spec_from_file_location('r3', REMOTE / 'adapter-reinstall.py')
r3 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(r3)
TAG = 'v1.58.0'
SHA = '02dff619c640' + 'a' * 28
NOW = dt.datetime(2026, 11, 16, tzinfo=dt.timezone.utc)


class AlertDeadlineTest(unittest.TestCase):
    def test_alert_and_helper_share_the_r3_deadline(self):
        # #10000 : l'alerte et le courrier de staging ne doivent pas
        # prescrire le helper après son refus ; les deux échéances sont
        # écrites séparément (le helper root n'importe pas le cœur).
        self.assertEqual(vm_adapter.R3_EXPIRES, r3.EXPIRES)


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "real root-owned paths: /etc is a symlink on macOS")
class BoundariesTest(unittest.TestCase):
    def test_one_strict_tag_and_expiry(self):
        self.assertEqual(r3.request([TAG], NOW), TAG)
        for args in ([], [TAG, 'extra'], ['1.58.0'], ['v01.58.0'],
                     ['v1.58.0\n'], ['v1.58.0;id'], ['v1.58.0 --help'],
                     ['--help'], ['../../root'], ['v1.58.0-rc1'], ['v1.58.0$(id)']):
            with self.subTest(args=args), self.assertRaises(r3.Refused):
                r3.request(args, NOW)
        self.assertEqual(r3.request([TAG], r3.EXPIRES - dt.timedelta(seconds=1)), TAG)
        with self.assertRaisesRegex(r3.Refused, 'expired'):
            r3.request([TAG], r3.EXPIRES)

    def test_timer_active_or_unknown_refuses_even_with_inactive_service(self):
        for state in (b'active\n', b'activating\n', b'failed\n', b'\n'):
            with mock.patch.object(r3, 'run', return_value=state), \
                    self.subTest(state=state), self.assertRaises(r3.Refused):
                r3.idle()
        with mock.patch.object(r3, 'run', side_effect=[b'inactive\n', b'active\n']), \
                self.assertRaises(r3.Refused):
            r3.idle()
        with mock.patch.object(r3, 'run', side_effect=[b'inactive\n', b'failed\n']):
            r3.idle()

    def test_commands_scrub_environment_stdin_cwd_and_hide_child_stderr(self):
        child = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b'inactive\n', b''))
        with mock.patch.dict(os.environ, {'PATH': '/hostile', 'PYTHONPATH': '/hostile',
                                         'GIT_CONFIG_COUNT': '9', 'PIP_INDEX_URL': 'secret'}), \
                mock.patch.object(r3.subprocess, 'run', child):
            r3.run(['/usr/bin/systemctl', 'show'])
        kwargs = child.call_args.kwargs
        self.assertEqual(kwargs['env'], r3.ENV)
        self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(kwargs['cwd'], r3.BASE)
        self.assertNotIn('shell', kwargs)
        child.return_value = subprocess.CompletedProcess([], 1, b'', b'SECRET')
        with mock.patch.object(r3.subprocess, 'run', child), \
                self.assertRaises(r3.Refused) as error:
            r3.run(['/usr/bin/git'])
        self.assertNotIn('SECRET', str(error.exception))

    def test_real_root_ownership_and_parent_checks(self):
        # No root mutation: /etc is a real root-controlled directory.
        r3.trusted('/etc', directory=True)
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as directory:
            path = Path(directory) / 'file'
            path.write_text('not root enrolled')
            with self.assertRaises(r3.Refused):
                r3.trusted(path)
            link = Path(directory) / 'link'
            link.symlink_to('/etc/passwd')
            with self.assertRaises(r3.Refused):
                r3.trusted(link)


class FakeInstallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / 'opt'
        self.base.mkdir()
        self.proc = Path(self.temp.name) / 'proc'
        self.proc.mkdir()
        self.old = self.base / ('venv-' + 'b' * 12)
        self.old.mkdir()
        (self.base / 'venv').symlink_to(self.old.name)
        # Only trust ownership is substituted; all paths, files, locks and
        # atomic replaces below are real in this fake /opt.
        for name, value in [('BASE', self.base), ('PROC', self.proc),
                            ('trusted', mock.Mock()), ('EXPIRES', dt.datetime(2099, 1, 1, tzinfo=dt.timezone.utc))]:
            patch = mock.patch.object(r3, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        def read_file(path, limit=r3.MAX_JSON):
            return Path(path).read_bytes()

        patch = mock.patch.object(r3, 'read_file', side_effect=read_file)
        patch.start()
        self.addCleanup(patch.stop)

    def processus(self, pid, args, *, maps=()):
        dossier = self.proc / str(pid)
        dossier.mkdir()
        (dossier / 'cmdline').write_bytes(
            b''.join(os.fsencode(a) + b'\0' for a in args))
        (dossier / 'cwd').symlink_to('/')
        (dossier / 'exe').symlink_to('/usr/bin/python3')
        (dossier / 'maps').write_text(''.join(
            '00400000-00401000 r-xp 00000000 08:01 1 %s\n' % chemin
            for chemin in maps))

    def versions(self, suffixe):
        return (self.base / ('src-' + suffixe), self.base / ('venv-' + suffixe))

    @staticmethod
    def extract(sha, git, source, work):
        (source / 'vm_adapter.py').write_text('reviewed source')

    @staticmethod
    def build(source, venv):
        venv.mkdir()
        (venv / 'installed').write_text('from ' + str(source))

    def install(self, **overrides):
        defaults = {'fetch': mock.Mock(return_value=(SHA, [])), 'extract': self.extract, 'build': self.build,
                    'check_unit': mock.Mock(), 'idle': mock.Mock(), 'no_downgrade': mock.Mock()}
        defaults.update(overrides)
        with mock.patch.multiple(r3, **defaults), mock.patch('sys.stdout', new_callable=io.StringIO):
            r3.install(TAG)

    def test_nominal_build_then_atomic_publish_and_preserve_rollback(self):
        self.install()
        new = self.base / ('venv-' + SHA[:12])
        self.assertEqual((self.base / 'venv').resolve(), new)
        self.assertTrue((new / 'installed').is_file())
        self.assertEqual((self.base / 'venv-previous').resolve(), self.old)
        self.assertTrue(self.old.is_dir())
        self.assertFalse(list(self.base.glob('.r3-*')))

    def test_cleanup_keeps_current_previous_and_removes_older_versions(self):
        vieux_src, vieux_venv = self.versions('c' * 12)
        autre_src, autre_venv = self.versions('d' * 12)
        for path in (vieux_src, vieux_venv, autre_src, autre_venv):
            path.mkdir()
        garde = self.base / 'catchup.json'
        garde.write_text('{}')
        etrange = self.base / 'src-pas-un-sha'
        etrange.mkdir()
        self.install()
        self.assertEqual((self.base / 'venv').resolve(),
                         self.base / ('venv-' + SHA[:12]))
        self.assertTrue((self.base / ('venv-' + SHA[:12])).is_dir())
        self.assertTrue((self.base / ('src-' + SHA[:12])).is_dir())
        self.assertTrue(self.old.is_dir())
        self.assertFalse(vieux_src.exists())
        self.assertFalse(vieux_venv.exists())
        self.assertFalse(autre_src.exists())
        self.assertFalse(autre_venv.exists())
        self.assertTrue(garde.is_file())
        self.assertTrue(etrange.is_dir())

    def test_cleanup_keeps_a_version_named_by_a_live_process(self):
        garde_src, garde_venv = self.versions('c' * 12)
        libre_src, libre_venv = self.versions('d' * 12)
        for path in (garde_src, garde_venv, libre_src, libre_venv):
            path.mkdir()
        self.processus(42, [str(garde_venv / 'bin/python'), '-I'])
        self.install()
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertFalse(libre_src.exists())
        self.assertFalse(libre_venv.exists())

    def test_cleanup_keeps_a_version_mapped_by_a_live_process(self):
        garde_src, garde_venv = self.versions('c' * 12)
        libre_src, libre_venv = self.versions('d' * 12)
        for path in (garde_src, garde_venv, libre_src, libre_venv):
            path.mkdir()
        self.processus(43, ['/usr/bin/python3', '-I'], maps=[
            garde_venv / 'lib/python3.12/site-packages/psycopg.so'])
        self.install()
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertFalse(libre_src.exists())
        self.assertFalse(libre_venv.exists())

    def test_cleanup_waits_when_a_stable_link_is_used_or_proc_unreadable(self):
        garde_src, garde_venv = self.versions('c' * 12)
        for path in (garde_src, garde_venv):
            path.mkdir()
        self.processus(44, [str(self.base / 'venv/bin/python'), '-I'])
        self.assertIsNotNone(r3.menage(self.base, self.proc)['probleme'])
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        rapport = r3.menage(self.base, self.base / 'proc-absent')
        self.assertIsNotNone(rapport['probleme'])
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())

    def test_cleanup_abstains_while_catchup_holds_its_lock(self):
        garde_src, garde_venv = self.versions('c' * 12)
        for path in (garde_src, garde_venv):
            path.mkdir()
        verrou = (self.base / '.catchup.lock').open('w')
        self.addCleanup(verrou.close)
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.install()
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertIn('autre installation',
                      r3.menage(self.base, self.proc)['probleme'])
        verrou.close()
        rapport = r3.menage(self.base, self.proc)
        self.assertIsNone(rapport['probleme'])
        self.assertFalse(garde_src.exists())
        self.assertFalse(garde_venv.exists())

    def test_point_refuses_missing_or_non_directory_target(self):
        work = Path(self.temp.name) / 'work'
        work.mkdir()
        with self.assertRaises(r3.Refused):
            r3.point(self.base / 'venv',
                     self.base / ('venv-' + 'e' * 12), work)
        fichier = self.base / 'fichier'
        fichier.write_text('x')
        with self.assertRaises(r3.Refused):
            r3.point(self.base / 'venv', fichier, work)
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertEqual(list(work.iterdir()), [])

    def test_cleanup_does_not_run_before_a_successful_switch(self):
        garde_src, garde_venv = self.versions('c' * 12)
        for path in (garde_src, garde_venv):
            path.mkdir()
        with self.assertRaises(r3.Refused):
            self.install(build=mock.Mock(side_effect=r3.Refused('failed')))
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())

    def test_active_timer_refuses_before_fetch(self):
        fetch = mock.Mock()
        with self.assertRaises(r3.Refused):
            self.install(idle=mock.Mock(side_effect=r3.Refused('timer active')), fetch=fetch)
        fetch.assert_not_called()
        self.assertEqual((self.base / 'venv').resolve(), self.old)

    def test_failure_before_switch_keeps_old_venv_and_cleans_partial_build(self):
        for stage in ('extract', 'check_unit', 'build'):
            with self.subTest(stage=stage), self.assertRaises(r3.Refused):
                self.install(**{stage: mock.Mock(side_effect=r3.Refused('failed'))})
            self.assertEqual((self.base / 'venv').resolve(), self.old)
            self.assertFalse((self.base / ('src-' + SHA[:12])).exists())
            self.assertFalse((self.base / ('venv-' + SHA[:12])).exists())

    def test_timer_reactivated_during_build_refuses_publication(self):
        with self.assertRaises(r3.Refused):
            self.install(idle=mock.Mock(side_effect=[None, r3.Refused('timer active')]))
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertFalse((self.base / 'venv-previous').exists())

    def test_existing_destination_is_never_reused_or_removed(self):
        target = self.base / ('venv-' + SHA[:12])
        target.mkdir()
        marker = target / 'existing'
        marker.write_text('keep')
        with self.assertRaises(r3.Refused):
            self.install()
        self.assertEqual(marker.read_text(), 'keep')
        self.assertEqual((self.base / 'venv').resolve(), self.old)

    def test_downgrade_is_refused_before_fetch_and_preserves_installation(self):
        fetch = mock.Mock()
        with self.assertRaisesRegex(r3.Refused, 'downgrade'):
            self.install(fetch=fetch, no_downgrade=mock.Mock(
                side_effect=r3.Refused('release downgrade refused')))
        fetch.assert_not_called()
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertFalse((self.base / 'venv-previous').exists())

    def test_installed_version_is_compared_numerically_and_fails_closed(self):
        for version, tag, accepted in (
                ('1.9.0', 'v1.10.0', True), ('1.58.0', TAG, True),
                ('1.59.0', TAG, False), ('2.0.0', TAG, False),
                ('unknown', TAG, False), ('1.58.0rc1', TAG, False)):
            metadata = self.old / 'lib/python3.11/site-packages/ameesh-1.58.0.dist-info/METADATA'
            metadata.parent.mkdir(parents=True, exist_ok=True)
            metadata.write_text('Metadata-Version: 2.1\nVersion: ' + version + '\n\nDescription')
            with self.subTest(version=version, tag=tag), mock.patch.object(r3, 'run') as child:
                if accepted:
                    r3.no_downgrade(tag, self.old)
                else:
                    with self.assertRaises(r3.Refused):
                        r3.no_downgrade(tag, self.old)
                child.assert_not_called()

    def test_metadata_missing_ambiguous_or_invalid_refuses_without_executing_pth(self):
        site = self.old / 'lib/python3.11/site-packages'
        site.mkdir(parents=True)
        marker = self.base / 'executed'
        pth = site / 'hostile.pth'
        pth.write_text('import pathlib; pathlib.Path(' + repr(str(marker)) + ').touch()\n')
        pth.chmod(0o666)
        metadata = site / 'ameesh-1.58.0.dist-info/METADATA'
        with mock.patch.object(r3, 'run') as child:
            with self.assertRaises(r3.Refused):
                r3.no_downgrade(TAG, self.old)
            metadata.parent.mkdir()
            for content in ('Name: ameesh\n', 'Version: 1.58.0\nVersion: 1.57.0\n',
                            'Version: invalid\n', 'Name: ameesh\n\nVersion: 1.58.0'):
                metadata.write_text(content)
                with self.subTest(content=content), self.assertRaises(r3.Refused):
                    r3.no_downgrade(TAG, self.old)
            metadata.write_text('Version: 1.58.0\n')
            r3.no_downgrade(TAG, self.old)
            other = site / 'ameesh-1.57.0.dist-info/METADATA'
            other.parent.mkdir()
            other.write_text('Version: 1.57.0\n')
            with self.assertRaises(r3.Refused):
                r3.no_downgrade(TAG, self.old)
            child.assert_not_called()
        self.assertFalse(marker.exists())

    def test_metadata_must_pass_trusted_file_checks(self):
        metadata = self.old / 'lib/python3.11/site-packages/ameesh-1.58.0.dist-info/METADATA'
        metadata.parent.mkdir(parents=True)
        metadata.write_text('Version: 1.58.0\n')
        with mock.patch.object(r3, 'read_file', side_effect=r3.Refused('unsafe installed file')) as read:
            with self.assertRaises(r3.Refused):
                r3.no_downgrade(TAG, self.old)
            read.assert_called_once_with(metadata)

    def test_version_is_rechecked_before_publication(self):
        with self.assertRaises(r3.Refused):
            self.install(no_downgrade=mock.Mock(side_effect=[None, r3.Refused('downgrade')]))
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertFalse((self.base / ('venv-' + SHA[:12])).exists())

    def test_pip_refuses_source_distributions_for_dependencies(self):
        venv = self.base / 'build-venv'
        venv.mkdir()
        with mock.patch.object(r3, 'run') as child:
            r3.build(self.base / 'source', venv)
        install = child.call_args_list[1].args[0]
        self.assertIn('--only-binary=:all:', install)
        self.assertIn('--isolated', install)
        self.assertEqual(install[-1], self.base / 'source')

    def test_installed_unit_must_match_except_the_one_user_directive(self):
        source = self.base / 'source'
        path = source / 'deploy/vm-adapter/ameesh-vm-adapter.service'
        path.parent.mkdir(parents=True)
        template = (ROOT / 'deploy/vm-adapter/ameesh-vm-adapter.service').read_bytes()
        path.write_bytes(template)
        installed = self.base / 'installed.service'
        installed.write_bytes(template.replace(b'User=REPLACE_WITH_EXISTING_OPERATOR_ACCOUNT', b'User=agent'))
        with mock.patch.object(r3, 'UNIT', installed), mock.patch.object(r3, 'run') as run:
            r3.check_unit(source)
            run.assert_called_once()
            installed.write_bytes(installed.read_bytes() + b'ExecStartPost=/bin/sh\n')
            run.reset_mock()
            with self.assertRaises(r3.Refused):
                r3.check_unit(source)
            run.assert_not_called()

    def test_installed_unit_may_run_under_the_dedicated_adapter_account(self):
        # #11156: the adapter's own UID is accepted; any other account is not.
        source = self.base / 'source'
        path = source / 'deploy/vm-adapter/ameesh-vm-adapter.service'
        path.parent.mkdir(parents=True)
        template = (ROOT / 'deploy/vm-adapter/ameesh-vm-adapter.service').read_bytes()
        path.write_bytes(template)
        installed = self.base / 'installed.service'
        marker = b'User=REPLACE_WITH_EXISTING_OPERATOR_ACCOUNT'
        with mock.patch.object(r3, 'UNIT', installed), mock.patch.object(r3, 'run') as run:
            installed.write_bytes(template.replace(marker, b'User=ameesh-vmadapter'))
            r3.check_unit(source)
            run.assert_called_once()
            run.reset_mock()
            for account in (b'root', b'ameesh', b'agent2', b''):
                installed.write_bytes(template.replace(marker, b'User=' + account))
                with self.subTest(account=account), self.assertRaises(r3.Refused):
                    r3.check_unit(source)
            run.assert_not_called()

    def test_forge_requires_main_release_marker_version_and_notes(self):
        responses = [b'', b'', (SHA + '\n').encode(), b'',
                     b'release commit\n\nameesh-release: 1.58.0\n',
                     b'[project]\nname = "ameesh"\nversion = "1.58.0"\n', b'']
        with mock.patch.object(r3, 'run', side_effect=responses) as child:
            self.assertEqual(r3.fetch(TAG, self.base)[0], SHA)
            self.assertIn('refs/heads/main:refs/remotes/origin/main', child.call_args_list[1].args[0])
            self.assertIn('merge-base', child.call_args_list[3].args[0])
        for index, value in ((2, b'invalid'), (4, b'ordinary commit'),
                             (5, b'[project]\nversion = "1.57.0"\n')):
            bad = list(responses)
            bad[index] = value
            with self.subTest(index=index), mock.patch.object(r3, 'run', side_effect=bad), self.assertRaises(r3.Refused):
                r3.fetch(TAG, self.base)
        for index in (1, 3, 6):
            bad = list(responses)
            bad[index] = r3.Refused('tag, ancestry or notes missing')
            with self.subTest(index=index), mock.patch.object(r3, 'run', side_effect=bad), self.assertRaises(r3.Refused):
                r3.fetch(TAG, self.base)

    def test_real_git_fetch_accepts_release_and_refuses_tag_outside_main(self):
        repo = self.base / 'forge'
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(['/usr/bin/git', '-C', str(repo),
                                            '-c', 'user.name=Test',
                                            '-c', 'user.email=test@example.invalid',
                                            *args], stderr=subprocess.DEVNULL).decode().strip()
        git('init', '-b', 'main')
        (repo / 'pyproject.toml').write_text('[project]\nversion = "1.58.0"\n')
        notes = repo / 'docs/versions/1.58.0.md'
        notes.parent.mkdir(parents=True)
        notes.write_text('Release notes')
        git('add', '.')
        git('commit', '-m', 'release: 1.58.0\n\nameesh-release: 1.58.0')
        git('tag', TAG)
        expected = git('rev-parse', 'HEAD')
        work = self.base / 'fetch-work'
        work.mkdir()
        with mock.patch.object(r3, 'ORIGIN', str(repo)):
            sha, command = r3.fetch(TAG, work)
            self.assertEqual(sha, expected)
            source = self.base / 'extracted'
            source.mkdir()
            r3.extract(sha, command, source, work)
            self.assertEqual((source / 'pyproject.toml').read_bytes(),
                             (repo / 'pyproject.toml').read_bytes())
            git('checkout', '-b', 'outside-main')
            (repo / 'pyproject.toml').write_text('[project]\nversion = "1.59.0"\n')
            git('add', '.')
            git('commit', '-m', 'release: 1.59.0\n\nameesh-release: 1.59.0')
            git('tag', 'v1.59.0')
            other = self.base / 'other-fetch'
            other.mkdir()
            with self.assertRaises(r3.Refused):
                r3.fetch('v1.59.0', other)
            missing = self.base / 'missing-fetch'
            missing.mkdir()
            with self.assertRaises(r3.Refused):
                r3.fetch('v9.9.9', missing)

    def test_archive_rejects_traversal_symlinks_hardlinks_and_duplicate_files(self):
        for name, kind in (('../escape', tarfile.REGTYPE), ('/absolute', tarfile.REGTYPE),
                           ('link', tarfile.SYMTYPE), ('hard', tarfile.LNKTYPE)):
            archive = self.base / 'test.tar'
            with tarfile.open(archive, 'w') as stream:
                item = tarfile.TarInfo(name)
                item.type = kind
                item.linkname = '/etc/passwd'
                stream.addfile(item)
            with self.subTest(name=name), self.assertRaises(r3.Refused):
                r3.unpack(archive, self.base / 'source')


if __name__ == '__main__':
    unittest.main()
