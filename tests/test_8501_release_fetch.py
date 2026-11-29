# SPDX-License-Identifier: AGPL-3.0-only
"""Release fetch reconciles moved cutoff tags and reports other conflicts."""
import contextlib
import io
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import release, release_cutoff as rc


class ReleaseFetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.remote = os.path.join(self.tmp.name, "remote.git")
        self.author = os.path.join(self.tmp.name, "author")
        self.clone = os.path.join(self.tmp.name, "release")
        self.git(self.tmp.name, "init", "--bare", self.remote)
        self.git(self.tmp.name, "clone", self.remote, self.author)
        self.git(self.author, "config", "user.name", "Test")
        self.git(self.author, "config", "user.email", "test@example.invalid")
        self.git(self.author, "checkout", "-b", "main")
        self.git(self.author, "commit", "--allow-empty", "-m", "first")
        self.old = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "tag", "release-11ck")
        self.git(self.author, "tag", "other")
        self.git(self.author, "push", "origin", "main", "--tags")
        self.git(self.tmp.name, "clone", "-b", "main", self.remote, self.clone)
        self.git(self.author, "commit", "--allow-empty", "-m", "second")
        self.new = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "tag", "-f", "release-11ck")
        self.git(self.author, "push", "origin", "main", "+refs/tags/release-11ck")

    @staticmethod
    def git(repo, *args):
        return subprocess.run(["git", "-C", repo, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_retag_is_fetched_and_traced_for_cutoff(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            rc.fetch(self.clone, "origin", "main", tag_prefix="release-")
        self.assertEqual(rc.commit_of(self.clone, "release-11ck"), self.new)
        self.assertEqual(rc.commit_of(self.clone, "refs/remotes/origin/main"), self.new)
        self.assertIn(self.old, log.getvalue())
        self.assertIn(self.new, log.getvalue())
        self.assertIn("refs/tags/release-11ck", log.getvalue())
        with contextlib.redirect_stderr(log):
            rc.fetch(self.clone, "origin", "main", tag_prefix="release-")
        self.assertEqual(log.getvalue().count(" moved "), 1)

    def test_nexlink_module_passes_its_own_tag_prefix(self):
        # #8503: the `release-*` convention lives in the module, not the core.
        from ameesh.modules.nexlink import release as nx

        project = types.SimpleNamespace(repo=self.clone, remote="origin", target="main")
        with contextlib.redirect_stderr(io.StringIO()):
            nx.fetch(project)
        self.assertEqual(nx.TAG_PREFIX, "release-")
        self.assertEqual(rc.commit_of(self.clone, "release-11ck"), self.new)

    def test_core_fetch_forces_no_tag_prefix_by_default(self):
        # #8503: without a module-supplied prefix, the core fetch passes no
        # forced tag refspec; `git fetch --tags` keeps its own behaviour.
        calls = []

        def spy(repo, *args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch.object(rc, "_git", side_effect=spy):
            rc.fetch(self.clone, "origin", "main")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:4], ("fetch", "--tags", "--prune", "origin"))
        self.assertFalse(any("refs/tags/" in str(arg) for arg in calls[0]))

    def test_other_tag_conflict_is_permanent_and_keeps_git_detail(self):
        self.git(self.author, "tag", "-f", "other")
        self.git(self.author, "push", "origin", "+refs/tags/other")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(rc.ReleaseError) as caught:
                rc.fetch(self.clone, "origin", "main", tag_prefix="release-")
        self.assertNotIsInstance(caught.exception, rc.TransientReleaseError)
        self.assertIn("other", str(caught.exception))
        self.assertIn("rejected", str(caught.exception))

    def test_permanent_conflict_is_reported_once_per_cutoff(self):
        cfg = types.SimpleNamespace(state_dir=self.tmp.name)
        project = rc.ProjectRelease("example", self.clone, target="main", model="example")
        error = rc.ReleaseError("release fetch reference conflict: [rejected] other")
        with mock.patch.object(rc, "compiled_rules", return_value=(object(), None)), \
             mock.patch.object(rc, "cutoff_slot", return_value=(1000.0, "23:00")), \
             mock.patch.object(rc, "send_report") as send:
            release._report_error(cfg, object(), project, error, now=1100.0)
            release._report_error(cfg, object(), project, error, now=1160.0)
        send.assert_called_once()
        self.assertIn("reference conflict", send.call_args.args[3])
        self.assertNotIn("transient", send.call_args.args[4])


if __name__ == "__main__":
    unittest.main()
