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

    def test_concurrent_fetch_lock_race_is_retried_when_target_recovered(self):
        # #10679: two fetches of the same clone. The concurrent one updates the
        # target ref first; ours fails its ref update with `cannot lock ref`,
        # then retries and succeeds instead of failing the cutoff.
        race = ("error: cannot lock ref 'refs/remotes/origin/main': "
                "is at %s but expected %s "
                "! %s..%s main -> origin/main (unable to update local ref)"
                % (self.new, self.old, self.old[:7], self.new[:7]))
        real_git = rc._git
        state = {"injected": False, "fetches": 0}

        def spy(repo, *args, **kwargs):
            if args and args[0] == "fetch":
                state["fetches"] += 1
                if not state["injected"]:
                    state["injected"] = True
                    subprocess.run(
                        ["git", "-C", repo, "fetch", "--quiet", "origin",
                         "+refs/tags/release-11ck:refs/tags/release-11ck",
                         "+refs/heads/main:refs/remotes/origin/main"],
                        check=True, capture_output=True, text=True)
                    return subprocess.CompletedProcess(args, 1, "", race)
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(rc, "_git", side_effect=spy):
            rc.fetch(self.clone, "origin", "main")
        self.assertTrue(state["injected"])
        self.assertEqual(state["fetches"], 2)
        self.assertEqual(
            rc.commit_of(self.clone, "refs/remotes/origin/main"), self.new)

    def test_lock_race_does_not_accept_a_stale_recovered_ref(self):
        # #10679 B: Y < X < Z. Our fetch got Z while the concurrent fetch only
        # wrote X; accepting X would cut a release on a stale head. The retry
        # fetches Z.
        self.git(self.author, "commit", "--allow-empty", "-m", "third")
        newer = self.git(self.author, "rev-parse", "HEAD")
        self.git(self.author, "push", "origin", "main")
        self.git(self.clone, "fetch", "--quiet", "origin",
                 "+refs/tags/release-11ck:refs/tags/release-11ck",
                 "+refs/heads/main:refs/remotes/origin/main")
        self.git(self.clone, "update-ref", "refs/remotes/origin/main", self.new)
        race = ("error: cannot lock ref 'refs/remotes/origin/main': "
                "is at %s but expected %s "
                "! %s..%s main -> origin/main (unable to update local ref)"
                % (self.new, self.old, self.old[:7], newer[:7]))
        real_git = rc._git
        state = {"injected": False, "fetches": 0}

        def spy(repo, *args, **kwargs):
            if args and args[0] == "fetch":
                state["fetches"] += 1
                if not state["injected"]:
                    state["injected"] = True
                    return subprocess.CompletedProcess(args, 1, "", race)
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(rc, "_git", side_effect=spy):
            rc.fetch(self.clone, "origin", "main")
        self.assertTrue(state["injected"])
        self.assertEqual(state["fetches"], 2)
        self.assertEqual(
            rc.commit_of(self.clone, "refs/remotes/origin/main"), newer)

    def test_lock_race_with_residual_lock_is_transient_not_a_conflict(self):
        # Bring the recovered commit and ref in, then simulate the residual lock.
        self.git(self.clone, "fetch", "--quiet", "origin", "main")
        lock = os.path.join(self.clone, ".git", "refs", "remotes", "origin",
                            "main.lock")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "w", encoding="utf-8") as stream:
            stream.write("")
        race = ("error: cannot lock ref 'refs/remotes/origin/main': "
                "is at %s but expected %s" % (self.new, self.old))
        real_git = rc._git
        state = {"injected": False}

        def spy(repo, *args, **kwargs):
            if args and args[0] == "fetch" and not state["injected"]:
                state["injected"] = True
                return subprocess.CompletedProcess(args, 1, "", race)
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(rc, "_git", side_effect=spy):
            with self.assertRaises(rc.TransientReleaseError) as caught:
                rc.fetch(self.clone, "origin", "main")
        self.assertNotIn("reference conflict", str(caught.exception))
        self.assertIn("cannot lock ref", str(caught.exception))

    def test_lock_race_when_ref_not_recovered_is_transient_not_a_conflict(self):
        # The other fetch did not leave the target ref at the recovered value.
        race = ("error: cannot lock ref 'refs/remotes/origin/main': "
                "is at %s but expected %s" % (self.new, self.old))
        real_git = rc._git
        state = {"injected": False}

        def spy(repo, *args, **kwargs):
            if args and args[0] == "fetch" and not state["injected"]:
                state["injected"] = True
                return subprocess.CompletedProcess(args, 1, "", race)
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(rc, "_git", side_effect=spy):
            with self.assertRaises(rc.TransientReleaseError) as caught:
                rc.fetch(self.clone, "origin", "main")
        self.assertNotIn("reference conflict", str(caught.exception))

    def test_non_fast_forward_fetch_conflict_stays_permanent(self):
        real_git = rc._git

        def spy(repo, *args, **kwargs):
            if args and args[0] == "fetch":
                return subprocess.CompletedProcess(
                    args, 1, "",
                    "error: main -> origin/main (non-fast-forward)")
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(rc, "_git", side_effect=spy):
            with self.assertRaises(rc.ReleaseError) as caught:
                rc.fetch(self.clone, "origin", "main")
        self.assertNotIsInstance(caught.exception, rc.TransientReleaseError)
        self.assertIn("reference conflict", str(caught.exception))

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
