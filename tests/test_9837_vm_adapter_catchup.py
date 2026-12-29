# SPDX-License-Identifier: AGPL-3.0-only
"""#9837: bounded root catch-up of /opt/ameesh-vm-adapter on a fake install.

No root, network, systemd or real /opt is touched: the helper's trust checks
are substituted only for the fake root tree, exactly as the R3 tests do.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REMOTE = ROOT / 'deploy/vm-adapter/remote'
SPEC = importlib.util.spec_from_file_location('catchup', REMOTE / 'adapter-catchup.py')
catchup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(catchup)
TAG = 'v1.89.0'
SHA = '9f106ed084e0' + 'a' * 28


class BoundariesTest(unittest.TestCase):
    def test_request_is_one_tag_or_staging_and_one_full_commit(self):
        self.assertEqual(catchup.request([TAG, SHA]), (TAG, SHA.lower()))
        self.assertEqual(catchup.request(['--staging', SHA]), (None, SHA.lower()))
        for args in ([], [TAG], [TAG, SHA, 'extra'], ['1.89.0', SHA],
                     ['v01.89.0', SHA], ['v1.89.0-rc1', SHA],
                     [TAG + '\n', SHA], [TAG, SHA[:39]], [TAG, SHA + 'a'],
                     [TAG, 'g' * 40], ['--help', SHA], ['--staging'],
                     ['--staging', SHA, 'extra'], ['--staging', SHA[:39]],
                     ['--staging', 'g' * 40], ['--staging', TAG]):
            with self.subTest(args=args), self.assertRaises(catchup.Refused):
                catchup.request(args)

    def test_source_identity_is_exactly_the_local_tree(self):
        source = Path('/opt/ameesh-vm-adapter/src-0123456789ab')
        for value in (source.as_uri(), source.as_uri() + '/',
                      'file://localhost' + str(source)):
            self.assertTrue(catchup.same_source(value, source), value)
        for value in ('https://example.invalid/src', 'file:///tmp/src-other',
                      'file:///opt/ameesh-vm-adapter/src-0123456789ab/../x',
                      None, 3, 'file:///opt/ameesh-vm-adapter/src-0123456789ab?x'):
            self.assertFalse(catchup.same_source(value, source), value)

    def test_archive_rejects_traversal_links_and_duplicates(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            base = Path(temp)
            for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                archive = base / 'bad.tar'
                with tarfile.open(archive, 'w') as stream:
                    item = tarfile.TarInfo('link')
                    item.type = kind
                    item.linkname = '/etc/passwd'
                    stream.addfile(item)
                with self.subTest(kind=kind), self.assertRaises(catchup.Refused):
                    catchup.unpack(archive, base / 'out')
            for name in ('../escape', '/absolute'):
                archive = base / 'bad.tar'
                with tarfile.open(archive, 'w') as stream:
                    item = tarfile.TarInfo(name)
                    stream.addfile(item)
                with self.subTest(name=name), self.assertRaises(catchup.Refused):
                    catchup.unpack(archive, base / 'out')

    def test_atomic_replace_never_follows_a_symlink(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            base = Path(temp) / 'opt'
            base.mkdir()
            (base / 'checks').mkdir()
            outside = Path(temp) / 'outside'
            outside.write_text('keep')
            destination = base / 'checks/health.py'
            destination.symlink_to(outside)
            with mock.patch.multiple(catchup, BASE=base, trusted=mock.Mock()):
                catchup._atomic_file(destination, b'reviewed\n')
            self.assertEqual(outside.read_text(), 'keep')
            self.assertEqual(destination.read_text(), 'reviewed\n')
            self.assertEqual(destination.stat().st_mode & 0o777, 0o644)
            self.assertEqual(list((base / 'checks').glob('.catchup-*')), [])

    def test_health_receipt_ownership_and_mode_are_checked(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            path = Path(temp) / 'health.json'
            path.write_text(json.dumps({'ok': True}))
            path.chmod(0o640)
            self.assertEqual(catchup.read_health(path, os.getuid()), {'ok': True})
            path.chmod(0o644)
            self.assertIsNone(catchup.read_health(path, os.getuid()))
            path.chmod(0o640)
            link = Path(temp) / 'link.json'
            link.symlink_to(path)
            self.assertIsNone(catchup.read_health(link, os.getuid()))
            path.write_text('{')
            self.assertIsNone(catchup.read_health(path, os.getuid()))

    def test_health_verdict_requires_fresh_proven_green_receipt(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            boot = Path(temp) / 'boot'
            boot.write_text('boot-1\n')
            live = Path('/home/ameesh/.local/share/ameesh/venv-9f106ed')
            good = {
                'schema': catchup.HEALTH_SCHEMA, 'boot_id': 'boot-1',
                'timestamp': 101.0, 'version': '1.89.0', 'sha': SHA[:7],
                'mode': 'execute', 'pids': [12],
                'version_mode': True, 'doctor': True, 'venv': str(live),
            }
            with mock.patch.object(catchup, 'BOOT', boot):
                self.assertEqual(
                    catchup.health_verdict(good, started=100.0, sha=SHA,
                                           version='1.89.0', live=live)['verdict'],
                    'ok')
                for key, value in (('timestamp', 99.0), ('boot_id', 'other'),
                                   ('schema', 'other'), ('mode', 'dry-run'),
                                   ('pids', []), ('sha', 'deadbee'),
                                   ('version', '1.88.0'), ('venv', '/tmp/x'),
                                   ('version_mode', False)):
                    receipt = dict(good)
                    receipt[key] = value
                    with self.subTest(key=key):
                        self.assertEqual(
                            catchup.health_verdict(
                                receipt, started=100.0, sha=SHA,
                                version='1.89.0', live=live)['verdict'],
                            'red' if key != 'timestamp' else 'stale')
                red = dict(good, doctor=False, reason='doctor:ValueError')
                state = catchup.health_verdict(red, started=100.0, sha=SHA,
                                               version='1.89.0', live=live)
                self.assertEqual((state['verdict'], state['reason']),
                                 ('red', 'doctor:ValueError'))
                # An unreadable boot id is a doubt, never a green receipt.
                with mock.patch.object(catchup, 'BOOT', Path(temp) / 'absent'):
                    self.assertEqual(
                        catchup.health_verdict(good, started=100.0, sha=SHA,
                                               version='1.89.0',
                                               live=live)['verdict'],
                        'absent')

    def test_health_stage_never_raises_out_of_the_install(self):
        with mock.patch.object(catchup, 'health_policy',
                               side_effect=catchup.Refused('unreadable card')):
            state, started = catchup.health_stage(
                started=1.0, sha=SHA, version='1.89.0')
        self.assertEqual(state['verdict'], 'absent')
        self.assertFalse(started)

    def test_health_stage_without_producer_card_is_not_applicable(self):
        # #11112: une carte producteur absente signifie « pas de producteur
        # declare sur cet hote », pas un recu manquant.
        with mock.patch.object(catchup, 'read_file',
                               side_effect=FileNotFoundError):
            state, started = catchup.health_stage(
                started=1.0, sha=SHA, version='1.89.0')
        self.assertEqual(state, {'verdict': 'sans-objet',
                                 'reason': 'health producer card absent'})
        self.assertFalse(started)


class FetchTest(unittest.TestCase):
    def git(self, repo, *args):
        return subprocess.check_output(
            ['/usr/bin/git', '-C', str(repo), '-c', 'user.name=Test',
             '-c', 'user.email=test@invalid', *args],
            stderr=subprocess.DEVNULL).decode().strip()

    def make_forge(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name) / 'forge'
        repo.mkdir()
        (repo / 'pyproject.toml').write_text(
            '[project]\nname = "ameesh"\nversion = "1.89.0"\n')
        notes = repo / 'docs/versions/1.89.0.md'
        notes.parent.mkdir(parents=True)
        notes.write_text('Release notes')
        self.git(repo, 'init', '-q', '-b', 'main')
        self.git(repo, 'add', '.')
        self.git(repo, 'commit', '-qm',
                 'release: 1.89.0\n\nameesh-release: 1.89.0')
        self.git(repo, 'tag', TAG)
        return repo

    def test_real_fetch_checks_tag_marker_version_notes_and_main(self):
        forge = self.make_forge()
        expected = self.git(forge, 'rev-parse', 'HEAD')
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        work = Path(temp.name)
        with mock.patch.object(catchup, 'ORIGIN', str(forge)):
            sha, command = catchup.fetch(TAG, expected, work)
            self.assertEqual(sha, expected)
            source = work / 'source'
            source.mkdir()
            catchup.extract(sha, command, source, work)
            self.assertEqual((source / 'pyproject.toml').read_bytes(),
                             (forge / 'pyproject.toml').read_bytes())
            (work / 'wrong').mkdir()
            with self.assertRaisesRegex(catchup.Refused, 'another commit'):
                catchup.fetch(TAG, 'f' * 40, work / 'wrong')
            # A tag outside main never installs.
            self.git(forge, 'checkout', '-q', '-b', 'outside')
            (forge / 'pyproject.toml').write_text(
                '[project]\nname = "ameesh"\nversion = "1.90.0"\n')
            self.git(forge, 'add', '.')
            self.git(forge, 'commit', '-qm',
                     'release: 1.90.0\n\nameesh-release: 1.90.0')
            self.git(forge, 'tag', 'v1.90.0')
            other = work / 'outside'
            other.mkdir()
            with self.assertRaises(catchup.Refused):
                catchup.fetch('v1.90.0', self.git(forge, 'rev-parse', 'HEAD'),
                              other)

    def test_fetch_rejects_bad_marker_version_and_notes(self):
        responses = [b'', b'', (SHA + '\n').encode(), b'',
                     b'release\n\nameesh-release: 1.89.0\n',
                     b'[project]\nversion = "1.89.0"\n', b'']
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            work = Path(temp)
            with mock.patch.object(catchup, 'run', side_effect=responses):
                self.assertEqual(catchup.fetch(TAG, SHA, work)[0], SHA)
        for index, value in ((2, b'invalid'), (4, b'ordinary commit'),
                             (5, b'[project]\nversion = "1.88.0"\n')):
            bad = list(responses)
            bad[index] = value
            with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
                work = Path(temp)
                with self.subTest(index=index), \
                        mock.patch.object(catchup, 'run', side_effect=bad), \
                        self.assertRaises(catchup.Refused):
                    catchup.fetch(TAG, SHA, work)


    def test_fetch_staging_follows_an_untagged_commit_on_main(self):
        forge = self.make_forge()
        (forge / 'marker').write_text('green head\n')
        self.git(forge, 'add', '.')
        self.git(forge, 'commit', '-qm', '#9999: green head without tag')
        head = self.git(forge, 'rev-parse', 'HEAD')
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            work = Path(temp)
            with mock.patch.object(catchup, 'ORIGIN', str(forge)):
                sha, command, version = catchup.fetch_staging(head, work)
                self.assertEqual((sha, version), (head, '1.89.0'))
                source = work / 'source'
                source.mkdir()
                catchup.extract(sha, command, source, work)
                self.assertEqual((source / 'marker').read_text(), 'green head\n')
            # A commit outside main never installs.
            self.git(forge, 'checkout', '-q', '-b', 'outside')
            (forge / 'marker').write_text('outside\n')
            self.git(forge, 'add', '.')
            self.git(forge, 'commit', '-qm', 'outside')
            outside = self.git(forge, 'rev-parse', 'HEAD')
            other = work / 'outside'
            other.mkdir()
            with self.assertRaisesRegex(catchup.Refused, 'absent'):
                catchup.fetch_staging(outside, other)

    def test_staging_downgrade_uses_installed_commit_ancestry(self):
        forge = self.make_forge()
        first = self.git(forge, 'rev-parse', 'HEAD')
        for text in ('second\n', 'third\n'):
            (forge / 'marker').write_text(text)
            self.git(forge, 'add', '.')
            self.git(forge, 'commit', '-qm', text.strip())
        third = self.git(forge, 'rev-parse', 'HEAD')
        second = self.git(forge, 'rev-parse', 'HEAD~1')
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temp:
            work = Path(temp)
            with mock.patch.object(catchup, 'ORIGIN', str(forge)):
                _, git, version = catchup.fetch_staging(third, work)
            previous = work / ('venv-' + second[:12])
            previous.mkdir()
            self.assertEqual(
                catchup.no_regression(third, previous, git, version,
                                      '1.89.0'), '1.89.0')
            with self.assertRaisesRegex(catchup.Refused, 'descendant'):
                catchup.no_regression(first, previous, git, version,
                                      '1.89.0')
            with self.assertRaisesRegex(catchup.Refused, 'downgrade'):
                catchup.no_regression(third, previous, git, '1.88.0',
                                      '1.89.0')
            # Un tag de release de même version ne réinstalle pas un commit
            # plus ancien après une tête staging non étiquetée.
            previous_third = work / ('venv-' + third[:12])
            previous_third.mkdir()
            with self.assertRaisesRegex(catchup.Refused, 'descendant'):
                catchup.no_regression(first, previous_third, git, version,
                                      '1.89.0')
            unknown = work / ('venv-' + 'f' * 12)
            unknown.mkdir()
            with self.assertRaisesRegex(catchup.Refused, 'non-regression'):
                catchup.no_regression(third, unknown, git, version,
                                      '1.89.0')
            self.assertEqual(
                catchup.no_regression(third, unknown, git, '1.90.0',
                                      '1.89.0'), '1.89.0')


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
        self.new = self.base / ('venv-' + SHA[:12])
        self.source = self.base / ('src-' + SHA[:12])
        (self.base / 'venv').symlink_to(self.old.name)
        self.original_previous_venv = catchup.previous_venv
        for name, value in (('BASE', self.base), ('PROC', self.proc),
                            ('RECEIPT', self.base / 'catchup.json'),
                            ('LOCK', self.base / '.catchup.lock'),
                            ('trusted', mock.Mock()),
                            ('previous_venv', mock.Mock(
                                side_effect=lambda: (
                                    self.new if (self.base / 'venv').resolve() == self.new
                                    else self.old))),
                            ('no_downgrade', mock.Mock(return_value='1.88.0')),
                            ('no_regression',
                             mock.Mock(return_value='1.88.0'))):
            patch = mock.patch.object(catchup, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def extract(self, sha, git, source, work):
        (source / 'marker').write_text('source')

    def build(self, source, venv):
        venv.mkdir()
        (venv / 'bin').mkdir()
        (venv / 'bin/python').write_text('python')
        (venv / 'installed').write_text('built')

    def metadata(self, venv):
        return '1.89.0', self.source.as_uri()

    def install(self, tag=TAG, **overrides):
        defaults = {'fetch': mock.Mock(return_value=(SHA, [])),
                    'fetch_staging': mock.Mock(
                        return_value=(SHA, [], '1.89.0')),
                    'extract': self.extract, 'build': self.build,
                    'install_files': mock.Mock(return_value={}),
                    'metadata': self.metadata,
                    'health_stage': mock.Mock(
                        return_value=({'verdict': 'ok'}, True))}
        defaults.update(overrides)
        output = io.StringIO()
        with mock.patch.multiple(catchup, **defaults), \
                mock.patch('sys.stdout', output):
            code = catchup.catchup(tag, SHA)
        self.last_output = output.getvalue()
        return code

    def receipt(self):
        return json.loads((self.base / 'catchup.json').read_text())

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

    def test_nominal_install_switches_venv_keeps_previous_and_receipt(self):
        self.assertEqual(self.install(), 0)
        self.assertEqual((self.base / 'venv').resolve(), self.new)
        self.assertEqual((self.base / 'venv-previous').resolve(), self.old)
        self.assertTrue((self.new / 'bin/python').is_file())
        self.assertTrue(self.old.is_dir())
        self.assertEqual(self.receipt()['verdict'], 'ok')
        self.assertEqual(self.receipt()['sha'], SHA)
        self.assertFalse(self.receipt()['already'])
        self.assertEqual(self.receipt()['files'], {})

    def test_cleanup_removes_old_versions_and_keeps_current_previous(self):
        vieux_src, vieux_venv = self.versions('c' * 12)
        autre_src, autre_venv = self.versions('d' * 12)
        for path in (vieux_src, vieux_venv, autre_src, autre_venv):
            path.mkdir()
        garde = self.base / 'catchup.json'
        self.assertEqual(self.install(), 0)
        self.assertEqual(self.receipt()['verdict'], 'ok')
        self.assertTrue(self.source.is_dir())
        self.assertTrue(self.new.is_dir())
        self.assertTrue(self.old.is_dir())
        self.assertFalse(vieux_src.exists())
        self.assertFalse(vieux_venv.exists())
        self.assertFalse(autre_src.exists())
        self.assertFalse(autre_venv.exists())
        self.assertEqual(sorted(self.receipt()['menage']['retires']), [
            'src-' + 'c' * 12, 'src-' + 'd' * 12,
            'venv-' + 'c' * 12, 'venv-' + 'd' * 12])
        self.assertTrue(garde.is_file())

    def test_cleanup_keeps_a_version_used_by_a_live_process(self):
        garde_src, garde_venv = self.versions('c' * 12)
        libre_src, libre_venv = self.versions('d' * 12)
        for path in (garde_src, garde_venv, libre_src, libre_venv):
            path.mkdir()
        self.processus(51, [str(garde_venv / 'bin/python'), '-I'])
        self.assertEqual(self.install(), 0)
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertFalse(libre_src.exists())
        self.assertFalse(libre_venv.exists())
        self.assertIn(garde_venv.name, self.receipt()['menage']['conserves'])

    def test_cleanup_keeps_a_version_mapped_by_a_live_process(self):
        garde_src, garde_venv = self.versions('c' * 12)
        libre_src, libre_venv = self.versions('d' * 12)
        for path in (garde_src, garde_venv, libre_src, libre_venv):
            path.mkdir()
        self.processus(52, ['/usr/bin/python3', '-I'], maps=[
            garde_venv / 'lib/python3.12/site-packages/cryptography.so'])
        self.assertEqual(self.install(), 0)
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertFalse(libre_src.exists())
        self.assertFalse(libre_venv.exists())

    def test_cleanup_waits_on_stable_link_use_or_unreadable_proc(self):
        garde_src, garde_venv = self.versions('c' * 12)
        for path in (garde_src, garde_venv):
            path.mkdir()
        self.processus(53, [str(self.base / 'venv/bin/python'), '-I'])
        self.assertEqual(self.install(), 0)
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertIsNotNone(self.receipt()['menage']['probleme'])
        rapport = catchup.menage_versions(self.base,
                                          self.base / 'proc-absent')
        self.assertIsNotNone(rapport['probleme'])
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())

    def test_cleanup_abstains_while_r3_holds_its_lock(self):
        garde_src, garde_venv = self.versions('c' * 12)
        for path in (garde_src, garde_venv):
            path.mkdir()
        verrou = (self.base / '.r3.lock').open('w')
        self.addCleanup(verrou.close)
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.install(), 0)
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())
        self.assertIn('autre installation',
                      self.receipt()['menage']['probleme'])
        verrou.close()
        rapport = catchup.menage_versions(self.base, self.proc)
        self.assertIsNone(rapport['probleme'])
        self.assertFalse(garde_src.exists())
        self.assertFalse(garde_venv.exists())

    def test_point_refuses_missing_or_non_directory_target(self):
        work = Path(self.temp.name) / 'work'
        work.mkdir()
        with self.assertRaises(catchup.Refused):
            catchup.point(self.base / 'venv',
                          self.base / ('venv-' + 'e' * 12), work)
        fichier = self.base / 'fichier'
        fichier.write_text('x')
        with self.assertRaises(catchup.Refused):
            catchup.point(self.base / 'venv', fichier, work)
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertEqual(list(work.iterdir()), [])

    def test_cleanup_does_not_run_before_a_successful_switch(self):
        garde_src, garde_venv = self.versions('c' * 12)
        for path in (garde_src, garde_venv):
            path.mkdir()
        with self.assertRaises(catchup.Refused):
            self.install(build=mock.Mock(side_effect=catchup.Refused('failed')))
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertTrue(garde_src.is_dir())
        self.assertTrue(garde_venv.is_dir())

    def test_install_files_reads_the_source_path_of_the_repository_layout(self):
        # #9876: the extracted source tree is the repository root, so each
        # fixed file lives under deploy/… while its installed copy is
        # checks/… or remote/….  Reading source/<destination> raised
        # FileNotFoundError on the real hosts; this tree has the real layout.
        expected = {}
        for relative, path in catchup.FICHIERS:
            origin = self.source / path
            origin.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, origin)
            expected[relative] = hashlib.sha256(origin.read_bytes()).hexdigest()
        reads = []

        def read(path, limit=catchup.MAX_JSON):
            # The fake tree is not root-owned; keep the path proof, not the
            # ownership checks (they have their own tests).
            reads.append(path)
            return Path(path).read_bytes()

        with mock.patch.object(catchup, 'read_file', side_effect=read):
            self.assertEqual(catchup.install_files(self.source), expected)
        self.assertEqual(reads,
                         [self.source / path for _, path in catchup.FICHIERS])
        for relative, path in catchup.FICHIERS:
            self.assertEqual((self.base / relative).read_bytes(),
                             (ROOT / path).read_bytes())

    def test_untagged_staging_head_installs_through_the_staging_anchor(self):
        fetch_release = mock.Mock()
        self.assertEqual(self.install(tag=None, fetch=fetch_release), 0)
        fetch_release.assert_not_called()
        self.assertEqual((self.base / 'venv').resolve(), self.new)
        self.assertEqual(self.receipt()['anchor'], 'staging')
        self.assertEqual(self.receipt()['tag'], '')

    def test_second_run_reuses_the_proven_pair_and_writes_already(self):
        self.install()
        with mock.patch.object(catchup, 'extract') as extract:
            self.assertEqual(self.install(), 0)
        extract.assert_not_called()
        self.assertEqual(self.receipt()['verdict'], 'ok')
        self.assertTrue(self.receipt()['already'])

    def test_failure_before_switch_keeps_old_and_removes_partial_build(self):
        with self.assertRaises(catchup.Refused):
            self.install(build=mock.Mock(side_effect=catchup.Refused('failed')))
        self.assertEqual((self.base / 'venv').resolve(), self.old)
        self.assertFalse(self.source.exists())
        self.assertFalse(self.new.exists())
        self.assertFalse((self.base / 'catchup.json').exists())

    def test_downgrade_is_refused_before_fetch(self):
        fetch = mock.Mock()
        with self.assertRaisesRegex(catchup.Refused, 'downgrade'):
            self.install(fetch=fetch, no_downgrade=mock.Mock(
                side_effect=catchup.Refused('release downgrade refused')))
        fetch.assert_not_called()
        self.assertEqual((self.base / 'venv').resolve(), self.old)

    def test_release_path_checks_ancestry_after_fetch(self):
        fetch = mock.Mock(return_value=(SHA, []))
        with self.assertRaisesRegex(catchup.Refused, 'descendant'):
            self.install(fetch=fetch, no_regression=mock.Mock(
                side_effect=catchup.Refused(
                    'staging head is not a descendant of the installed commit')))
        fetch.assert_called_once()
        self.assertEqual((self.base / 'venv').resolve(), self.old)

    def test_a_lone_source_tree_is_rebuilt_but_a_lone_venv_is_refused(self):
        self.source.mkdir()
        (self.source / 'old').write_text('partial')
        self.assertEqual(self.install(), 0)
        self.assertEqual((self.base / 'venv').resolve(), self.new)
        self.assertFalse((self.source / 'old').exists())
        # A venv without its source can still be the rollback target.
        shutil.rmtree(self.source)
        (self.base / 'catchup.json').unlink()
        with self.assertRaisesRegex(catchup.Refused, 'without source'):
            self.install()
        self.assertEqual((self.base / 'venv').resolve(), self.new)

    def test_red_health_is_a_negative_but_installs_and_reports(self):
        state = {'verdict': 'red', 'reason': 'doctor:ValueError'}
        self.assertEqual(self.install(
            health_stage=mock.Mock(return_value=(state, True))), 1)
        self.assertEqual((self.base / 'venv').resolve(), self.new)
        self.assertEqual(self.receipt()['verdict'], 'sante-ko')
        self.assertEqual(self.receipt()['health'], state)

    def test_absent_health_is_non_conclusive_and_keeps_the_install(self):
        self.assertEqual(self.install(
            health_stage=mock.Mock(
                return_value=({'verdict': 'absent'}, False))), 3)
        self.assertEqual((self.base / 'venv').resolve(), self.new)
        self.assertEqual(self.receipt()['verdict'], 'sante-non-concluante')
        self.assertFalse(self.receipt()['health_started'])

    def test_sans_objet_health_exits_zero_with_distinct_verdict(self):
        # #11112: hote sans carte producteur (BG) : verdict net, rc 0.
        state = {'verdict': 'sans-objet',
                 'reason': 'health producer card absent'}
        self.assertEqual(self.install(
            health_stage=mock.Mock(return_value=(state, False))), 0)
        self.assertEqual((self.base / 'venv').resolve(), self.new)
        self.assertEqual(self.receipt()['verdict'], 'sante-sans-objet')
        self.assertEqual(self.receipt()['health'], state)
        self.assertFalse(self.receipt()['health_started'])

    def test_receipt_write_failure_does_not_hide_the_install(self):
        self.assertEqual(self.install(
            write_receipt=mock.Mock(side_effect=OSError('read-only'))), 0)
        self.assertEqual(json.loads(self.last_output)['receipt'], 'illisible')

    def test_existing_pair_must_name_the_same_release_and_source(self):
        self.assertEqual(self.install(), 0)
        for metadata, message in (
                (('1.88.0', self.source.as_uri()), 'differs'),
                (('1.89.0', '/tmp/elsewhere'), 'differs')):
            with self.subTest(message=message), \
                    self.assertRaisesRegex(catchup.Refused, message):
                self.install(metadata=mock.Mock(return_value=metadata))
        self.assertEqual((self.base / 'venv').resolve(), self.new)

    def test_concurrent_invocation_is_refused(self):
        fd = os.open(self.base / '.catchup.lock', os.O_WRONLY | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            with self.assertRaises(OSError):
                catchup.catchup(TAG, SHA)
        self.assertEqual((self.base / 'venv').resolve(), self.old)

    def test_metadata_requires_one_proven_distribution(self):
        site = self.old / 'lib/python3.12/site-packages'
        info = site / 'ameesh-1.89.0.dist-info'
        info.mkdir(parents=True)
        (info / 'METADATA').write_text(
            'Metadata-Version: 2.1\nVersion: 1.89.0\n\nDescription')
        (info / 'direct_url.json').write_text(
            json.dumps({'url': self.source.as_uri()}))
        with mock.patch.object(catchup, 'trusted', mock.Mock()), \
                mock.patch.object(catchup, 'read_file',
                                  side_effect=lambda p, limit=catchup.MAX_JSON:
                                  Path(p).read_bytes()):
            self.assertEqual(catchup.metadata(self.old),
                             ('1.89.0', self.source.as_uri()))
            self.assertEqual(catchup.metadata(self.old)[0], '1.89.0')
            (info / 'METADATA').write_text('Version: 1.89\n')
            with self.assertRaises(catchup.Refused):
                catchup.metadata(self.old)
            (info / 'METADATA').write_text('Version: 1.89.0\n')
            (info / 'direct_url.json').unlink()
            with self.assertRaises(catchup.Refused):
                catchup.metadata(self.old)

    def test_previous_venv_must_be_inside_the_enrolled_installation(self):
        outside = Path(self.temp.name) / 'elsewhere'
        outside.mkdir()
        (self.base / 'venv').unlink()
        (self.base / 'venv').symlink_to(outside)
        with mock.patch.object(catchup, 'previous_venv',
                               self.original_previous_venv), \
                self.assertRaises(catchup.Refused):
            catchup.previous_venv()


if __name__ == '__main__':
    unittest.main()
