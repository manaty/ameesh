# SPDX-License-Identifier: AGPL-3.0-only
"""User residue measurements must not remove harness-owned databases."""
import os
import json
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import housekeeping


class ResidueMeasurements(unittest.TestCase):
    def test_many_session_files_produce_bounded_log_data(self):
        with tempfile.TemporaryDirectory() as home:
            root = os.path.join(home, '.codex', 'sessions')
            os.makedirs(root)
            info = SimpleNamespace(st_mode=stat.S_IFREG)
            identifiers = [f'{i:08x}-0000-0000-0000-000000000000' for i in range(2000)]
            bindings = [{'session_id': ident, 'work_item_id': i}
                        for i, ident in enumerate(identifiers)]

            def files(path, **kwargs):
                if path == root:
                    for i, ident in enumerate(identifiers):
                        yield os.path.join(root, 'rollout-date-' + ident + '.jsonl'), i + 1, 100, info

            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}), mock.patch.object(housekeeping, '_files', files):
                measurement = housekeeping.measure(cfg, policy, session_bindings=bindings)
            row = measurement['session_residue']['codex']
            self.assertEqual(row['files'], 2000)
            self.assertEqual(row['bytes'], sum(range(1, 2001)))
            self.assertEqual(len(row['entries']), 10)
            self.assertEqual(row['entries'][0]['bytes'], 2000)
            self.assertEqual(row['entries_omitted'], 1990)
            self.assertEqual(len(row['lots']), 20)
            self.assertEqual(row['lots_omitted'], 1980)
            # The measurement is inserted into the housekeeping log's data.
            self.assertLess(len(json.dumps(dict(measurement, orphans=0))), 12000)

    def test_rootless_docker_root_is_only_measured(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, 'cache')
            with open(path, 'wb') as stream:
                stream.write(b'data')
            runtime = mock.Mock(binary='docker', timeout=1)
            runtime.rootless.return_value = True
            runtime.run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(root))
            measured = housekeeping.docker_residue_inventory(runtime)
            self.assertEqual(measured['path'], root)
            self.assertGreater(measured['bytes'], 0)
            self.assertIsNotNone(measured['oldest_mtime'])
            self.assertTrue(measured['partial'])
            self.assertTrue(os.path.exists(path))
            runtime.rootless.return_value = False
            self.assertIsNone(housekeeping.docker_residue_inventory(runtime))

    def test_session_binding_is_reported_only_when_unambiguous(self):
        with tempfile.TemporaryDirectory() as home:
            ident = '01234567-89ab-cdef-0123-456789abcdef'
            path = os.path.join(home, '.codex', 'sessions', '2026', '12', '29',
                                'rollout-date-' + ident + '.jsonl')
            os.makedirs(os.path.dirname(path))
            with open(path, 'wb') as stream:
                stream.write(b'log')
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                bindings = [{'session_id': ident, 'work_item_id': 123}]
                entry = housekeeping.measure(cfg, policy, session_bindings=bindings)['session_residue']['codex']['entries'][0]
                self.assertEqual((entry['session_id'], entry['lot']), (ident, 123))
                bindings.append({'session_id': ident, 'work_item_id': 456})
                entry = housekeeping.measure(cfg, policy, session_bindings=bindings)['session_residue']['codex']['entries'][0]
                self.assertIsNone(entry['lot'])

    def test_pip_backups_and_incidents_are_reported(self):
        with tempfile.TemporaryDirectory() as home:
            for path in ('.cache/pip/item', 'backups/mesh-avant-test.dump',
                         '.local/state/ameesh/incident-1/copy/item'):
                full = os.path.join(home, path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, 'wb') as stream:
                    stream.write(b'data')
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                residues = housekeeping.measure(cfg, policy)['user_residue']
            self.assertEqual({row['kind'] for row in residues},
                             {'pip_cache', 'backup_dump', 'incident'})
            self.assertTrue(all(row['bytes'] > 0 for row in residues))

    def test_session_directories_are_reported_without_removal(self):
        with tempfile.TemporaryDirectory() as home:
            for root in ('.codex', '.dsh'):
                path = os.path.join(home, root, 'sessions', 'session-123', 'log')
                os.makedirs(os.path.dirname(path))
                with open(path, 'wb') as stream:
                    stream.write(b'session')
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                sessions = housekeeping.measure(cfg, policy)['session_residue']
            self.assertEqual(set(sessions), {'codex', 'dsh'})
            self.assertTrue(all(row['bytes'] > 0 for row in sessions.values()))
            self.assertTrue(all(row['oldest_mtime'] is not None for row in sessions.values()))
            for root, row in sessions.items():
                self.assertEqual(len(row['entries']), 1)
                self.assertEqual(row['entries'][0]['path'],
                                 os.path.join(home, '.' + root, 'sessions', 'session-123', 'log'))
                self.assertGreater(row['entries'][0]['bytes'], 0)
                self.assertIsNotNone(row['entries'][0]['mtime'])
            self.assertTrue(os.path.isfile(path))

    def test_all_thread_histories_are_reported(self):
        with tempfile.TemporaryDirectory() as home:
            directory = os.path.join(home, '.codex')
            os.makedirs(directory)
            for name in ('thread_history_1.sqlite', 'thread_history_2.sqlite'):
                with open(os.path.join(directory, name), 'wb') as stream:
                    stream.write(b'history')
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                histories = housekeeping.measure(cfg, policy)['codex_thread_histories']
            self.assertEqual({os.path.basename(row['path']) for row in histories},
                             {'thread_history_1.sqlite', 'thread_history_2.sqlite'})
            self.assertTrue(all(row['bytes'] == 7 for row in histories))

    def test_codex_thread_history_is_reported_without_deleting_it(self):
        with tempfile.TemporaryDirectory() as home:
            path = os.path.join(home, '.codex', 'thread_history_1.sqlite')
            os.makedirs(os.path.dirname(path))
            with open(path, 'wb') as stream:
                stream.write(b'history')
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                measurement = housekeeping.measure(cfg, policy)
            self.assertEqual(measurement['codex_thread_history_bytes'], 7)
            self.assertTrue(os.path.isfile(path))

    def test_thread_history_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as home:
            directory = os.path.join(home, '.codex')
            os.makedirs(directory)
            os.symlink('/etc/passwd', os.path.join(directory, 'thread_history_1.sqlite'))
            cfg = SimpleNamespace(state_dir=os.path.join(home, 'state'))
            policy = housekeeping.Policy(tmp_root=os.path.join(home, 'tmp'),
                                         cache_root=os.path.join(home, 'cache'))
            with mock.patch.dict(os.environ, {'HOME': home}):
                measurement = housekeeping.measure(cfg, policy)
            self.assertIsNone(measurement['codex_thread_history_bytes'])
