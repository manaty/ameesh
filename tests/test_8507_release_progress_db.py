# SPDX-License-Identifier: AGPL-3.0-only
"""Real database coverage and observer ordering for release wake."""
import subprocess
import tempfile
from types import SimpleNamespace
from unittest import mock

from ameesh import release_progress as progress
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
                self.assertIsNone(progress.observe(self.db, project))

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
