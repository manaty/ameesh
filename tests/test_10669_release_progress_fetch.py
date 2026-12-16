# SPDX-License-Identifier: AGPL-3.0-only
"""#10669: release_progress fetches with its release model's tag prefix."""
import contextlib
import io
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import release_cutoff, release_progress, role_run


class _Transaction:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        self.db.writes.append((sql, args))

    def query(self, sql, args=()):
        return self.db.rows


class _Db:
    def __init__(self, published_head=None):
        self.writes = []
        self.rows = [{
            'target_head': None,
            'published_head': published_head,
            'landing_sha': None,
            'observed_ts': None,
            'coverage_ts': None,
        }]

    def query(self, sql, args=()):
        return [{'ts': 100.0}]

    def execute(self, sql, args=()):
        self.writes.append((sql, args))

    def transaction(self):
        return _Transaction(self)


class ReleaseProgressFetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.remote = os.path.join(self.tmp.name, "remote.git")
        self.author = os.path.join(self.tmp.name, "author")
        self.clone = os.path.join(self.tmp.name, "release")
        self._git(self.tmp.name, "init", "--bare", self.remote)
        self._git(self.tmp.name, "clone", self.remote, self.author)
        self._git(self.author, "config", "user.name", "Test")
        self._git(self.author, "config", "user.email", "test@example.invalid")
        self._git(self.author, "checkout", "-b", "main")
        self._git(self.author, "commit", "--allow-empty", "-m", "first")
        self.old = self._git(self.author, "rev-parse", "HEAD")
        self._git(self.author, "tag", "release-11ck")
        self._git(self.author, "push", "origin", "main", "--tags")
        self._git(self.tmp.name, "clone", "-b", "main", self.remote, self.clone)
        self._git(self.author, "commit", "--allow-empty", "-m", "second")
        self.new = self._git(self.author, "rev-parse", "HEAD")
        self._git(self.author, "tag", "-f", "release-11ck")
        self._git(self.author, "push", "origin", "main", "+refs/tags/release-11ck")

    @staticmethod
    def _git(repo, *args):
        return subprocess.run(["git", "-C", repo, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def _project(self, model):
        return types.SimpleNamespace(name="nexlink", repo=self.clone, remote="origin",
                                     target="main", model=model)

    def test_moved_release_tag_leaves_observation_readable(self):
        project = self._project("nexlink")
        db = _Db(published_head=self.old)
        with contextlib.redirect_stderr(io.StringIO()):
            pending = release_progress.observe(db, project)
        self.assertIs(pending, True)
        self.assertEqual(release_cutoff.commit_of(self.clone, "release-11ck"), self.new)
        self.assertIn("observe_error=NULL", db.writes[-1][0])

    def test_record_report_fetches_with_the_model_tag_prefix(self):
        project = self._project("nexlink")
        db = _Db()
        env = {role_run.ENV_ROLE: "release-role", role_run.ENV_PASS: "release"}
        report = {"result": "released", "cutoff_at": 1234}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(release_cutoff, "fetch") as fetch, \
             mock.patch.object(release_cutoff, "commit_of", return_value=self.new):
            self.assertTrue(release_progress.record_report(None, db, project, report))
        fetch.assert_called_once_with(self.clone, "origin", "main",
                                      tag_prefix="release-")

    def test_semver_observation_receives_no_tag_prefix(self):
        project = types.SimpleNamespace(name="ameesh", repo=self.clone, remote="origin",
                                        target="main")
        db = _Db(published_head=self.old)
        with mock.patch.object(release_cutoff, "fetch") as fetch, \
             mock.patch.object(release_cutoff, "commit_of", return_value=self.new), \
             mock.patch.object(release_progress, "git_ahead", return_value=False):
            self.assertIs(release_progress.observe(db, project), False)
        fetch.assert_called_once_with(self.clone, "origin", "main", tag_prefix="")

    def test_semver_observation_with_v_tags_stays_readable(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            remote = os.path.join(tmp, "remote.git")
            author = os.path.join(tmp, "author")
            clone = os.path.join(tmp, "release")
            self._git(tmp, "init", "--bare", remote)
            self._git(tmp, "clone", remote, author)
            self._git(author, "config", "user.name", "Test")
            self._git(author, "config", "user.email", "test@example.invalid")
            self._git(author, "checkout", "-b", "main")
            self._git(author, "commit", "--allow-empty", "-m", "first")
            old = self._git(author, "rev-parse", "HEAD")
            self._git(author, "tag", "v1.0.0")
            self._git(author, "push", "origin", "main", "--tags")
            self._git(tmp, "clone", "-b", "main", remote, clone)
            self._git(author, "commit", "--allow-empty", "-m", "second")
            new = self._git(author, "rev-parse", "HEAD")
            self._git(author, "push", "origin", "main")
            project = types.SimpleNamespace(name="ameesh", repo=clone, remote="origin",
                                            target="main", model="semver")
            db = _Db(published_head=old)
            with contextlib.redirect_stderr(io.StringIO()):
                pending = release_progress.observe(db, project)
            self.assertIs(pending, True)
            self.assertEqual(release_cutoff.commit_of(clone, "v1.0.0"), old)
            self.assertEqual(
                release_cutoff.commit_of(clone, "refs/remotes/origin/main"), new)


if __name__ == "__main__":
    unittest.main()
