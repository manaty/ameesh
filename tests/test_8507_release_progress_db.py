# SPDX-License-Identifier: AGPL-3.0-only
"""Real database coverage and observer ordering for release wake."""
import os
import subprocess
import tempfile
from types import SimpleNamespace
from unittest import mock

from ameesh import release_progress as progress, role_run
from tests.support import PgTestCase


class ReleaseProgressDbTest(PgTestCase):
    def test_cutoff_observation_and_new_commits(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            project = SimpleNamespace(name='p8507', target='main', remote='origin', repo=repo)
            progress.record_cutoff(self.db, project.name, 'release', 'main', base, base, None, 1234)
            self.assertIsNone(progress.unpublished(self.db, project.name, 'main'))
            with mock.patch('ameesh.release_cutoff.fetch'), \
                 mock.patch('ameesh.release_cutoff.commit_of', side_effect=lambda *_: git('rev-parse', 'HEAD')):
                self.assertFalse(progress.observe(self.db, project))
                self.assertFalse(progress.unpublished(self.db, project.name, 'main'))
                git('commit', '--allow-empty', '-qm', 'new')
                self.assertTrue(progress.observe(self.db, project))
                self.assertTrue(progress.unpublished(self.db, project.name, 'main'))
                progress.record_cutoff(self.db, project.name, 'release', 'main', base, base, None, 1000)
                self.assertTrue(progress.unpublished(self.db, project.name, 'main'))
                progress.record_cutoff(self.db, project.name, 'release', 'main', base, None, None, 1234)
                self.assertIsNone(progress.unpublished(self.db, project.name, 'main'))
                self.assertTrue(progress.observe(self.db, project))
                self.assertTrue(progress.unpublished(self.db, project.name, 'main'))

    def test_missed_report_keeps_the_certified_published_head(self):
        # #10569: a non-certifying cutoff records the observed target head but
        # must keep the last certified head and landing instead of nulling them.
        base = 'a' * 40
        landed = 'b' * 40
        missed_head = 'c' * 40
        project = SimpleNamespace(name='keep10569', target='main', remote='origin',
                                  repo='unused')
        progress.record_cutoff(self.db, project.name, 'release', 'main', base, base,
                               landed, 1000)
        env = {role_run.ENV_ROLE: 'release-role', role_run.ENV_PASS: 'release'}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(progress.record_report(None, self.db, project, {
                'result': 'missed', 'cutoff_at': 2000,
                'target_head': missed_head, 'base': base}))
        row = self.db.query(
            "SELECT cutoff_head,published_head,landing_sha FROM release_progress "
            "WHERE project=%s AND target=%s", (project.name, 'main'))[0]
        self.assertEqual(row['cutoff_head'], missed_head)
        self.assertEqual(row['published_head'], base)
        self.assertEqual(row['landing_sha'], landed)
        next_landing = 'd' * 40
        with mock.patch.dict(os.environ, env):
            self.assertTrue(progress.record_report(None, self.db, project, {
                'result': 'released', 'cutoff_at': 3000,
                'target_head': missed_head, 'base': missed_head,
                'landing_sha': next_landing}))
        row = self.db.query(
            "SELECT published_head,landing_sha FROM release_progress "
            "WHERE project=%s AND target=%s", (project.name, 'main'))[0]
        self.assertEqual(row['published_head'], missed_head)
        self.assertEqual(row['landing_sha'], next_landing)

    def test_every_non_certifying_result_keeps_the_certified_coverage(self):
        base = 'a' * 40
        landed = 'b' * 40
        observed = 'c' * 40
        project = SimpleNamespace(name='keepall10569', target='main', remote='origin',
                                  repo='unused')
        env = {role_run.ENV_ROLE: 'release-role', role_run.ENV_PASS: 'release'}
        for result in ('missed', 'reconciled', 'refused', 'refused-no-green',
                       'refused-push', 'kept-active', 'error'):
            with self.subTest(result=result):
                progress.record_cutoff(self.db, project.name, 'release', 'main',
                                       base, base, landed, 1000)
                with mock.patch.dict(os.environ, env):
                    self.assertTrue(progress.record_report(None, self.db, project, {
                        'result': result, 'cutoff_at': 2000,
                        'target_head': observed, 'base': base}))
                row = self.db.query(
                    "SELECT cutoff_head,published_head,landing_sha FROM release_progress "
                    "WHERE project=%s AND target=%s", (project.name, 'main'))[0]
                self.assertEqual(row['cutoff_head'], observed)
                self.assertEqual(row['published_head'], base)
                self.assertEqual(row['landing_sha'], landed)

    def test_observation_started_before_cutoff_cannot_restore_stale_verdict(self):
        head = 'a' * 40
        project = SimpleNamespace(name='race8507', target='main', remote='origin', repo='unused')
        progress.record_cutoff(self.db, project.name, 'release', 'main', head, head, None, 1000)

        def cutoff_during_fetch(*_, **__):
            progress.record_cutoff(self.db, project.name, 'release', 'main', head, None, None, 2000)

        with mock.patch('ameesh.release_cutoff.fetch', side_effect=cutoff_during_fetch), \
             mock.patch('ameesh.release_cutoff.commit_of', return_value=head), \
             mock.patch.object(progress, 'git_ahead', return_value=False):
            self.assertIsNone(progress.observe(self.db, project))
        self.assertIsNone(progress.unpublished(self.db, project.name, 'main'))

    def test_fetch_failure_keeps_target_head_and_names_the_error(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-qm', 'base')
            head = git('rev-parse', 'HEAD')
            project = SimpleNamespace(name='fail10646', target='main', remote='origin', repo=repo)
            progress.record_cutoff(self.db, project.name, 'release', 'main', head, head, None, 1234)
            with mock.patch('ameesh.release_cutoff.fetch'), \
                 mock.patch('ameesh.release_cutoff.commit_of', return_value=head):
                self.assertFalse(progress.observe(self.db, project))
            self.assertFalse(progress.unpublished(self.db, project.name, 'main'))
            with mock.patch('ameesh.release_cutoff.fetch',
                            side_effect=RuntimeError('fetch failed')):
                self.assertIsNone(progress.observe(self.db, project))
            row = self.db.query(
                "SELECT target_head,unpublished,observe_error,"
                "(observe_error_at = observed_at) AS error_current "
                "FROM release_progress WHERE project=%s AND target=%s",
                (project.name, 'main'))[0]
            self.assertEqual(row['target_head'], head)
            self.assertIsNone(row['unpublished'])
            self.assertEqual(row['observe_error'], 'RuntimeError: fetch failed')
            self.assertTrue(row['error_current'])
            cfg = SimpleNamespace(release={'role': 'release-role'})
            rules = SimpleNamespace(next_cutoff=lambda now: 9999)
            with mock.patch('ameesh.release_cutoff.projects',
                            return_value={project.name: project}), \
                 mock.patch('ameesh.release_cutoff.compiled_rules',
                            return_value=(rules, None)):
                _, unknown = progress.due_roles(cfg, self.db, now=100, horizon=20)
            self.assertEqual(len(unknown), 1)
            self.assertEqual(unknown[0][0], project.name)
            self.assertIn('RuntimeError: fetch failed', unknown[0][1])
            with mock.patch('ameesh.release_cutoff.fetch'), \
                 mock.patch('ameesh.release_cutoff.commit_of', return_value=head):
                self.assertFalse(progress.observe(self.db, project))
            row = self.db.query(
                "SELECT target_head,unpublished,observe_error,observe_error_at "
                "FROM release_progress WHERE project=%s AND target=%s",
                (project.name, 'main'))[0]
            self.assertEqual(row['target_head'], head)
            self.assertFalse(row['unpublished'])
            self.assertIsNone(row['observe_error'])
            self.assertIsNone(row['observe_error_at'])

    def test_n1_successful_observation_does_not_reuse_the_old_error(self):
        # #10646 B: an N-1 observe that succeeds updates target_head,
        # unpublished and observed_at without naming the new columns. Its
        # NULL verdict must not keep citing the previous fetch error.
        head = 'a' * 40
        project = SimpleNamespace(name='n110646', target='main', remote='origin',
                                  repo='unused')
        progress.record_cutoff(self.db, project.name, 'release', 'main', head, head,
                               None, 1234)
        with mock.patch('ameesh.release_cutoff.fetch'), \
             mock.patch('ameesh.release_cutoff.commit_of', return_value=head):
            self.assertFalse(progress.observe(self.db, project))
        with mock.patch('ameesh.release_cutoff.fetch',
                        side_effect=RuntimeError('old fetch failure')):
            self.assertIsNone(progress.observe(self.db, project))
        observed_at = self.db.query(
            "SELECT clock_timestamp() AS ts")[0]['ts']
        self.previous_update(
            "release_progress",
            {"target_head": head, "unpublished": None,
             "observed_at": observed_at, "updated_at": observed_at},
            where={"project": project.name, "target": 'main'},
            added=("observe_error", "observe_error_at"))
        cfg = SimpleNamespace(release={'role': 'release-role'})
        rules = SimpleNamespace(next_cutoff=lambda now: 9999)
        with mock.patch('ameesh.release_cutoff.projects',
                        return_value={project.name: project}), \
             mock.patch('ameesh.release_cutoff.compiled_rules',
                        return_value=(rules, None)):
            _, unknown = progress.due_roles(cfg, self.db, now=100, horizon=20)
        self.assertEqual(unknown, [(
            project.name, 'coverage comparison unreadable (shallow repository '
                          'or Git failure; unpublished is NULL)')])

    def test_no_certified_published_head_is_named_in_the_reason(self):
        head = 'a' * 40
        project = SimpleNamespace(name='null9823', target='main', remote='origin',
                                  repo='unused')
        # The field state: an observation wrote the target head, but no
        # published base exists, so git_ahead cannot compare and the fact is
        # NULL. The alert must say this instead of a bare "unreadable".
        with mock.patch('ameesh.release_cutoff.fetch'), \
             mock.patch('ameesh.release_cutoff.commit_of', return_value=head):
            self.assertIsNone(progress.observe(self.db, project))
        cfg = SimpleNamespace(release={'role': 'release-role'})
        rules = SimpleNamespace(next_cutoff=lambda now: 9999)
        with mock.patch('ameesh.release_cutoff.projects',
                        return_value={project.name: project}), \
             mock.patch('ameesh.release_cutoff.compiled_rules',
                        return_value=(rules, None)):
            _, unknown = progress.due_roles(cfg, self.db, now=100, horizon=20)
        self.assertEqual(unknown, [(
            project.name, 'no certified published head (unpublished is NULL)')])

    def test_observation_in_progress_is_not_reported_unreadable(self):
        # #10722: a read between the invalidation and the final observation
        # UPDATE sees a NULL verdict; it is an observation in progress, not an
        # unreadable coverage comparison.
        head = 'a' * 40
        project = SimpleNamespace(name='observing10722', target='main',
                                  remote='origin', repo='unused')
        progress.record_cutoff(self.db, project.name, 'release', 'main', head,
                               head, None, 1000)
        # First a completed observation, so target_head and published_head are
        # both readable as in the field; only the observation is in flight.
        with mock.patch('ameesh.release_cutoff.fetch'), \
             mock.patch('ameesh.release_cutoff.commit_of', return_value=head), \
             mock.patch.object(progress, 'git_ahead', return_value=False):
            self.assertFalse(progress.observe(self.db, project))
        cfg = SimpleNamespace(release={'role': 'release-role'})
        rules = SimpleNamespace(next_cutoff=lambda now: now + 10000)
        seen = {}

        def during_fetch(*_, **__):
            now = self.db.query(
                'SELECT extract(epoch FROM clock_timestamp()) AS ts')[0]['ts']
            with mock.patch('ameesh.release_cutoff.projects',
                            return_value={project.name: project}), \
                 mock.patch('ameesh.release_cutoff.compiled_rules',
                            return_value=(rules, None)):
                seen['due'], seen['unknown'] = progress.due_roles(
                    cfg, self.db, now=now, horizon=20)

        with mock.patch('ameesh.release_cutoff.fetch', side_effect=during_fetch), \
             mock.patch('ameesh.release_cutoff.commit_of', return_value=head), \
             mock.patch.object(progress, 'git_ahead', return_value=False):
            self.assertFalse(progress.observe(self.db, project))
        self.assertEqual(seen['unknown'], [])
        self.assertEqual(seen['due'], set())

    def test_record_report_missing_head_marks_observation_in_flight(self):
        head = 'a' * 40
        project = SimpleNamespace(name='report10722', target='main',
                                  remote='origin', repo='unused')
        progress.record_cutoff(self.db, project.name, 'release', 'main', head,
                               head, None, 1000)
        env = {role_run.ENV_ROLE: 'release-role', role_run.ENV_PASS: 'release'}
        cfg = SimpleNamespace(release={'role': 'release-role'})
        rules = SimpleNamespace(next_cutoff=lambda now: 9999)
        seen = {}

        def during_fetch(*_, **__):
            now = self.db.query(
                'SELECT extract(epoch FROM clock_timestamp()) AS ts')[0]['ts']
            row = self.db.query(
                'SELECT observe_started_at IS NOT NULL AS observing '
                'FROM release_progress WHERE project=%s AND target=%s',
                (project.name, 'main'))[0]
            seen['observing'] = row['observing']
            with mock.patch('ameesh.release_cutoff.projects',
                            return_value={project.name: project}), \
                 mock.patch('ameesh.release_cutoff.compiled_rules',
                            return_value=(rules, None)):
                seen['unknown'] = progress.due_roles(
                    cfg, self.db, now=now, horizon=20)[1]

        with mock.patch.dict(os.environ, env), \
             mock.patch('ameesh.release_progress._fetch_target',
                        side_effect=during_fetch), \
             mock.patch('ameesh.release_cutoff.commit_of', return_value=head):
            self.assertTrue(progress.record_report(None, self.db, project, {
                'result': 'released', 'cutoff_at': 2000, 'base': head}))
        self.assertTrue(seen['observing'])
        self.assertEqual(seen['unknown'], [])
        row = self.db.query(
            'SELECT observe_started_at FROM release_progress '
            'WHERE project=%s AND target=%s', (project.name, 'main'))[0]
        self.assertIsNone(row['observe_started_at'])

    def test_git_comparison_failure_records_rev_list_stderr(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*args):
                return subprocess.check_output(
                    ['git', '-C', repo, *args], text=True).strip()
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            git('commit', '--allow-empty', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            missing = 'f' * 40
            project = SimpleNamespace(name='compare10722', target='main',
                                      remote='origin', repo=repo)
            progress.record_cutoff(self.db, project.name, 'release', 'main',
                                   base, base, None, 1000)
            with mock.patch('ameesh.release_cutoff.fetch'), \
                 mock.patch('ameesh.release_cutoff.commit_of',
                            return_value=missing):
                self.assertIsNone(progress.observe(self.db, project))
            row = self.db.query(
                'SELECT target_head,unpublished,observe_error,'
                '(observe_error_at = observed_at) AS error_current,'
                'observe_started_at '
                'FROM release_progress WHERE project=%s AND target=%s',
                (project.name, 'main'))[0]
            self.assertEqual(row['target_head'], missing)
            self.assertIsNone(row['unpublished'])
            self.assertEqual(row['observe_error'],
                             'git rev-list: fatal: bad object ' + missing)
            self.assertTrue(row['error_current'])
            self.assertIsNone(row['observe_started_at'])
            cfg = SimpleNamespace(release={'role': 'release-role'})
            rules = SimpleNamespace(next_cutoff=lambda now: 9999)
            with mock.patch('ameesh.release_cutoff.projects',
                            return_value={project.name: project}), \
                 mock.patch('ameesh.release_cutoff.compiled_rules',
                            return_value=(rules, None)):
                _, unknown = progress.due_roles(
                    cfg, self.db, now=100, horizon=20)
            self.assertEqual(len(unknown), 1)
            self.assertIn('git rev-list: fatal: bad object ' + missing,
                          unknown[0][1])
