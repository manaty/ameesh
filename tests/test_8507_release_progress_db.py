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

        def cutoff_during_fetch(*_):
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
                "SELECT target_head,unpublished,observe_error FROM release_progress "
                "WHERE project=%s AND target=%s", (project.name, 'main'))[0]
            self.assertEqual(row['target_head'], head)
            self.assertIsNone(row['unpublished'])
            self.assertEqual(row['observe_error'], 'RuntimeError: fetch failed')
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
                "SELECT target_head,unpublished,observe_error FROM release_progress "
                "WHERE project=%s AND target=%s", (project.name, 'main'))[0]
            self.assertEqual(row['target_head'], head)
            self.assertFalse(row['unpublished'])
            self.assertIsNone(row['observe_error'])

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
