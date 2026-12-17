# SPDX-License-Identifier: AGPL-3.0-only
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import host_release, release_progress, role_run, vm_adapter


class FakeDb:
    def __init__(self, rows=()):
        self.rows = rows
        self.writes = []

    def query(self, sql, args=()):
        return self.rows

    def execute(self, sql, args=()):
        self.writes.append((sql, args))


class ReleaseProgressTests(unittest.TestCase):
    def test_unknown_and_boolean_are_distinct(self):
        self.assertIsNone(release_progress.unpublished(FakeDb(), 'p', 'main'))
        self.assertIsNone(release_progress.unpublished(FakeDb([{'unpublished': None}]), 'p', 'main'))
        self.assertFalse(release_progress.unpublished(FakeDb([{'unpublished': False}]), 'p', 'main'))
        self.assertTrue(release_progress.unpublished(FakeDb([{'unpublished': True}]), 'p', 'main'))

    def test_record_report_uses_base_and_only_covered_landing(self):
        db = FakeDb()
        project = SimpleNamespace(name='p', target='main')
        report = dict(result='released', base='a' * 40, target_head='b' * 40,
                      landing_sha='c' * 40, cutoff_at=1234)
        with mock.patch.dict(os.environ, {role_run.ENV_ROLE: 'role', role_run.ENV_PASS: 'release'}):
            self.assertTrue(release_progress.record_report(None, db, project, report))
            self.assertEqual(db.writes[-1][1], ('p', 'role', 'main', 'b' * 40, 'a' * 40, None, 1234))
            report['base'] = report['target_head']
            release_progress.record_report(None, db, project, report)
            self.assertEqual(db.writes[-1][1][5], 'c' * 40)
            report['result'] = 'reconciled'
            release_progress.record_report(None, db, project, report)
            self.assertIsNone(db.writes[-1][1][4])
            self.assertIsNone(db.writes[-1][1][5])
        self.assertIn('cutoff_at <= EXCLUDED.cutoff_at', db.writes[0][0])

    def test_git_coverage_handles_a_landing_and_unpublished_commits(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            git('commit', '--allow-empty', '-qm', 'landing')
            landing = git('rev-parse', 'HEAD')
            self.assertFalse(release_progress.git_ahead(repo, landing, base, landing))
            self.assertTrue(release_progress.git_ahead(repo, landing, base))
            git('commit', '--allow-empty', '-qm', 'change')
            self.assertTrue(release_progress.git_ahead(repo, git('rev-parse', 'HEAD'), base, landing))
            self.assertIsNone(release_progress.git_ahead(repo, 'f' * 40, base))
            self.assertIsNone(release_progress.git_ahead(repo, base, None))

    def test_git_ahead_records_rev_list_stderr_and_ignores_invalid_arguments(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            detail = {}
            self.assertIsNone(release_progress.git_ahead(
                repo, 'f' * 40, base, detail=detail))
            self.assertIn('git rev-list', detail['error'])
            self.assertIn('bad object', detail['error'])
            detail = {}
            self.assertIsNone(release_progress.git_ahead(
                repo, base, None, detail=detail))
            self.assertEqual(detail, {})

    def test_canonical_calendar_and_unknown_coverage_wake_elected_role(self):
        cfg = SimpleNamespace(release={'role': 'release-role'})
        projects = {'p': SimpleNamespace(target='main')}
        rules = SimpleNamespace(next_cutoff=lambda now: 110)
        with mock.patch('ameesh.release_cutoff.projects', return_value=projects), \
             mock.patch('ameesh.release_cutoff.compiled_rules', return_value=(rules, None)):
            due, unknown = release_progress.due_roles(cfg, FakeDb(), now=100, horizon=20)
            self.assertEqual(due, {'release-role'})
            self.assertEqual(unknown, [(
                'p', 'no coverage row: the target has never been observed')])
            db = FakeDb([{'unpublished': False}])
            self.assertEqual(release_progress.due_roles(cfg, db, now=100, horizon=20), (set(), []))
            db.rows[0]['unpublished'] = True
            self.assertEqual(release_progress.due_roles(cfg, db, now=100, horizon=20)[0], {'release-role'})
            self.assertEqual(release_progress.due_roles(cfg, db, now=100, horizon=5), (set(), []))
        role = {'name': 'release-role', 'releve': 'election', 'admitted_hosts': ['vm']}
        self.assertFalse(vm_adapter.elected_wake_due(role, [], now=100, horizon=20))
        self.assertTrue(vm_adapter.elected_wake_due(role, [], now=100, horizon=20, release_due=True))
        candidates = [{'host': 'vm', 'declared': True, 'admitted': True}]
        self.assertEqual(vm_adapter.elected_wake_target(
            role, candidates, [], {'vm': {}}, {}, now=100, horizon=20, release_due=True), 'vm')
        control = {'host': 'vm'}
        self.assertIn('cutoff', host_release.release_blocker(
            control, [dict(role, host='vm')], None, footprint={}, cfg=cfg, now=100,
            release_roles={'release-role'}))

    def test_unknown_coverage_reason_names_the_null_and_the_exception(self):
        cfg = SimpleNamespace(release={'role': 'release-role'})
        projects = {'p': SimpleNamespace(target='main')}
        rules = SimpleNamespace(next_cutoff=lambda now: 110)
        with mock.patch('ameesh.release_cutoff.projects', return_value=projects), \
             mock.patch('ameesh.release_cutoff.compiled_rules', return_value=(rules, None)):
            db = FakeDb([{'unpublished': None, 'observed_at': 100,
                          'target_head': 'a' * 40, 'published_head': 'b' * 40}])
            self.assertEqual(
                release_progress.due_roles(cfg, db, now=100, horizon=20)[1],
                [('p', 'coverage comparison unreadable (shallow repository or '
                       'Git failure; unpublished is NULL)')])
            with mock.patch.object(release_progress, 'unpublished',
                                   side_effect=RuntimeError('db down')):
                self.assertEqual(
                    release_progress.due_roles(cfg, FakeDb(), now=100, horizon=20)[1],
                    [('p', 'coverage read failed: RuntimeError: db down')])

    def test_observation_in_flight_is_not_an_unreadable_coverage(self):
        cfg = SimpleNamespace(release={'role': 'release-role'})
        projects = {'p': SimpleNamespace(target='main')}
        rules = SimpleNamespace(next_cutoff=lambda now: 110)
        row = {'unpublished': None, 'observed_at': 100, 'observed_ts': 100,
               'observe_started_ts': 100, 'target_head': 'a' * 40,
               'published_head': 'b' * 40}
        with mock.patch('ameesh.release_cutoff.projects', return_value=projects), \
             mock.patch('ameesh.release_cutoff.compiled_rules', return_value=(rules, None)):
            self.assertEqual(
                release_progress.due_roles(cfg, FakeDb([row]), now=100, horizon=20),
                ({'release-role'}, []))
            stale_now = 100 + release_progress.OBSERVATION_GRACE_S + 1
            self.assertEqual(
                release_progress.due_roles(cfg, FakeDb([row]), now=stale_now, horizon=20)[1],
                [('p', 'observation in progress for more than %d s '
                       '(unpublished is NULL)'
                  % int(release_progress.OBSERVATION_GRACE_S))])

    def test_release_progress_alert_carries_the_exception(self):
        cfg = SimpleNamespace(idle_after_s=60, host_release_interval=30,
                              release={'role': 'release-role'})
        api = mock.Mock()
        api.listing.return_value = []
        api.release_locks.return_value = []
        projects = {'p': SimpleNamespace(target='main')}
        rules = SimpleNamespace(next_cutoff=lambda now: 110)
        with mock.patch.object(
                host_release.storage, 'of',
                return_value=SimpleNamespace(host_lifecycle=api)), \
             mock.patch.object(host_release, '_canon_read', return_value=([], False)), \
             mock.patch('ameesh.release_cutoff.projects', return_value=projects), \
             mock.patch('ameesh.release_cutoff.compiled_rules', return_value=(rules, None)), \
             mock.patch.object(release_progress, 'unpublished',
                               side_effect=RuntimeError('db down')):
            alerts = host_release.alerts(cfg, FakeDb(), now=100, listing=[])
        self.assertEqual([alert['type'] for alert in alerts],
                         ['release_progress_unreadable'])
        self.assertIn('RuntimeError: db down', alerts[0]['detail'])
        self.assertEqual(alerts[0]['reason'],
                         'coverage read failed: RuntimeError: db down')


if __name__ == '__main__':
    unittest.main()
