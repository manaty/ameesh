# SPDX-License-Identifier: AGPL-3.0-only
"""#10371: the regenerable state clones of the trains and the radar.

A clone is removed only when it is idle, unlocked, clean, its local refs
are proved preserved off-host by the live origin (an exactly named id, a
commit reachable from a current origin tip, or a train merge whose tree is
exactly a clean `merge-tree` of its parents), and its removal leaves no work
behind. A cached remote-tracking or fetch ref is never proof by itself: a
remote branch deleted or force-pushed since the last fetch would leave its
commit only in the clone. These tests pin the guards one by one on real Git
repositories.
"""
from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import housekeeping as hk
from ameesh import housekeeping_state_clones as state_clones

from .test_l73_housekeeping import (_age_tree, _repo, _sans_processus,
                                    _write)


def _git(path: str, *args: str, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", path, *args], capture_output=True, text=True, check=True,
        input=input_text,
        env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                 GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))
    return proc.stdout


class StateClonesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="ameesh-10371-")
        self.addCleanup(shutil.rmtree, self.base)
        _sans_processus(self)
        self.main = _repo(self.base)
        self.state = os.path.join(self.base, "state")
        self.manage = os.path.join(self.state, ".menage")
        os.makedirs(self.manage)
        self.cfg = SimpleNamespace(state_dir=self.state)
        self.lock = os.path.join(self.manage, "artifacts.lock")
        self.journal = os.path.join(self.manage, "artifacts.journal")
        # three days later: every clone created by a test is idle
        self.now = time.time() + 3 * 24 * 3600
        # the origin of these clones is a bare repository of the test disk;
        # it stands for the forge here (#10377 pins the real rule below)
        self.off_host = mock.patch.object(state_clones, "_off_host",
                                          return_value=True)
        self.off_host.start()
        self.addCleanup(mock.patch.stopall)

    def clone(self, source="trains", name="deadbeef"):
        path = os.path.join(self.state, *source.split("/"), name + ".clone")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(["git", "clone", "-q", self.main, path],
                       check=True, capture_output=True)
        return path

    def commit(self, path, name="work", message="local work"):
        _write(os.path.join(path, name), 8)
        _git(path, "add", name)
        _git(path, "commit", "-q", "-m", message)
        return _git(path, "rev-parse", "HEAD").strip()

    def train_merge(self, path, base, frozen, *, tree="", subject="Train intermediate",
                    message=None):
        """A train commit (a clean merge of `base` and `frozen` unless `tree`
        is given), left as a detached HEAD."""
        if not tree:
            tree = _git(path, "merge-tree", "--write-tree", base, frozen
                        ).splitlines()[0].strip()
        if message is None:
            message = subject + '\n\n{"admission": [1, 2, "main", 3, "%s", "src"], ' \
                      '"base": "%s", "source": "src", "target": "main"}' % (frozen, base)
        sha = _git(path, "commit-tree", tree, "-p", base, "-p", frozen,
                   input_text=message).strip()
        _git(path, "checkout", "-q", "--detach", sha)
        return sha

    def reap(self, dry_run=True, now=None, **kw):
        return state_clones.reap(
            self.cfg, dry_run=dry_run, now=self.now if now is None else now,
            lock_path=self.lock, journal_path=self.journal, budget=kw.pop("budget", None),
            **kw)

    def plan_for(self, path, report):
        _entries, plan, _skipped = report
        return next(row for row in plan if row["path"] == path)

    def test_idle_clone_is_planned_then_removed_by_the_runner(self):
        path = self.clone()
        _entries, plan, skipped = self.reap()
        self.assertEqual(skipped, [])
        row = self.plan_for(path, (_entries, plan, skipped))
        self.assertEqual(row["action"], "retrait")
        self.assertEqual(row["data"]["source"], "train")
        self.assertTrue(os.path.isdir(path))
        entries, plan, skipped = self.reap(dry_run=False)
        self.assertEqual(skipped, [])
        self.assertFalse(os.path.exists(path))
        row = self.plan_for(path, (entries, plan, skipped))
        self.assertEqual(row["action"], "retrait")
        self.assertTrue(any(e["path"] == path and e["action"] == "removed"
                            for e in entries))

    def test_active_clone_is_kept(self):
        path = self.clone("radar", "ameesh")
        self.now = time.time()
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("active", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_a_read_only_git_pass_does_not_keep_the_clone_alive(self):
        """#10371: le ctime de l'index rafraîchi par une lecture ne compte pas."""
        path = self.clone()
        _age_tree(path, 2 * 24 * 3600)
        subprocess.run(["git", "-C", path, "status", "--porcelain"], check=True,
                       capture_output=True)
        activity = hk.scan_activity(path, now=self.now, use_ctime=False)
        self.assertTrue(activity["complete"], activity["why"])
        self.assertGreater(self.now - activity["latest"],
                           state_clones.CLONE_IDLE_S)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "retrait")

    def test_dirty_clone_is_kept(self):
        path = self.clone()
        _write(os.path.join(path, "untracked.txt"), 8)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("untracked", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_ignored_file_outside_build_output_is_kept(self):
        path = self.clone()
        _write(os.path.join(path, ".env"), 8)
        with open(os.path.join(path, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write(".env\n")
        subprocess.run(["git", "-C", path, "add", ".gitignore"], check=True,
                       capture_output=True)
        subprocess.run(["git", "-C", path, "-c", "user.name=t", "-c",
                        "user.email=t@t", "commit", "-q", "-m", "ignore"],
                       check=True, capture_output=True)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("ignored outside build artifacts", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_clone_lock_held_is_kept(self):
        path = self.clone()
        handle = open(path + ".worktree.lock", "a+")
        self.addCleanup(handle.close)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("lock held", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_protected_clone_is_kept(self):
        path = self.clone()
        row = self.plan_for(path, self.reap(protected={path}))
        self.assertEqual(row["action"], "garde")
        self.assertIn("protected", row["detail"])

    def test_symlink_and_plain_entry_are_not_candidates(self):
        os.makedirs(os.path.join(self.state, "trains"), exist_ok=True)
        link = os.path.join(self.state, "trains", "link.clone")
        os.symlink(self.main, link)
        plain = os.path.join(self.state, "trains", "plain.clone")
        os.makedirs(plain)
        _entries, plan, _skipped = self.reap()
        paths = {row["path"]: row for row in plan}
        self.assertNotIn(link, paths)
        self.assertEqual(paths[plain]["action"], "garde")
        self.assertIn("not a Git clone", paths[plain]["detail"])

    def test_spent_budget_removes_nothing(self):
        path = self.clone()
        budget = hk.PassBudget(0.0)
        entries, plan, skipped = self.reap(budget=budget)
        self.assertEqual(entries, [])
        self.assertEqual(plan, [])
        self.assertTrue(any("budget" in text for text in skipped))
        self.assertTrue(os.path.isdir(path))

    def test_other_state_files_are_never_candidates(self):
        self.clone()
        _write(os.path.join(self.state, "trains", "state.json"), 8)
        _write(os.path.join(self.state, "radar", "project.jsonl"), 8)
        _entries, plan, _skipped = self.reap()
        self.assertTrue(all(row["path"].endswith(".clone") for row in plan))

    def test_local_branch_commit_is_kept(self):
        """#10371 (cx2): an unpushed commit on a local branch keeps the clone."""
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "wip")
        self.commit(path)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref refs/heads/wip", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_detached_commit_not_pushed_is_kept(self):
        path = self.clone()
        _git(path, "checkout", "-q", "--detach")
        self.commit(path)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref HEAD", row["detail"])

    def test_detached_commit_named_by_origin_is_removed(self):
        path = self.clone()
        _git(path, "checkout", "-q", "--detach")
        self.commit(path)
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/published")
        _git(path, "fetch", "-q", "origin")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "retrait")

    def test_train_merge_of_unpublished_commit_is_kept(self):
        """The reviewer's case: a merge whose frozen commit is only local."""
        path = self.clone()
        base = _git(path, "rev-parse", "HEAD").strip()
        _git(path, "checkout", "-q", "-b", "draft")
        frozen = self.commit(path, "lot.txt")
        self.train_merge(path, base, frozen)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("not proved on origin", row["detail"])

    def test_train_merge_of_published_commits_is_removed(self):
        path = self.clone()
        base = _git(path, "rev-parse", "HEAD").strip()
        _git(path, "checkout", "-q", "-b", "draft")
        frozen = self.commit(path, "lot.txt")
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/lot")
        _git(path, "fetch", "-q", "origin")
        self.train_merge(path, base, frozen)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "retrait")

    def test_manual_edit_in_a_train_merge_is_kept(self):
        """The tree is not the clean merge of the parents: a hidden change."""
        path = self.clone()
        base = _git(path, "rev-parse", "HEAD").strip()
        _git(path, "checkout", "-q", "-b", "draft")
        frozen = self.commit(path, "lot.txt")
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/lot")
        _git(path, "fetch", "-q", "origin")
        tree = _git(path, "rev-parse", base + "^{tree}").strip()
        self.train_merge(path, base, frozen, tree=tree)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref HEAD", row["detail"])

    def test_annotated_tag_not_on_origin_is_kept(self):
        path = self.clone()
        _git(path, "tag", "-a", "local", "-m", "local tag")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref refs/tags/local", row["detail"])

    def test_tag_pushed_to_origin_is_removed(self):
        path = self.clone()
        _git(path, "tag", "-a", "release", "-m", "release tag")
        _git(path, "push", "-q", "origin", "refs/tags/release")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "retrait")

    def test_unpublished_fetch_cache_ref_keeps_the_clone(self):
        """A fetch cache is only a copy: if origin no longer names its commit,
        the clone may be the last copy and is kept (cx2 #10371)."""
        path = self.clone()
        base = _git(path, "rev-parse", "HEAD").strip()
        tree = _git(path, "rev-parse", "HEAD^{tree}").strip()
        sha = _git(path, "commit-tree", tree, "-p", base,
                   input_text="cache").strip()
        _git(path, "update-ref", "refs/ameesh/queue/agent/draft", sha)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("refs/ameesh/queue/agent/draft", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_published_fetch_cache_ref_is_removed(self):
        """The same cache is proof once origin names its commit now."""
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "draft")
        self.commit(path)
        _git(path, "push", "-q", "origin",
             "HEAD:refs/ameesh/queue/agent/draft")
        _git(path, "fetch", "-q", "origin",
             "refs/ameesh/queue/agent/draft:refs/ameesh/queue/agent/draft")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "retrait")

    def test_deleted_remote_branch_keeps_a_local_branch(self):
        """A stale remote-tracking ref is not proof: the branch is gone."""
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "wip")
        self.commit(path)
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/tmp")
        _git(path, "fetch", "-q", "origin")
        _git(path, "push", "-q", "origin", "--delete", "tmp")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref refs/heads/wip", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_local_branch_on_a_deleted_remote_history_is_kept(self):
        """The stale remote tip proves its ancestors; the remote is gone, so
        the older local branch is not proof either (cx2 #10371)."""
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "wip")
        first = self.commit(path)
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/tmp")
        self.commit(path, "work2")
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/tmp")
        _git(path, "fetch", "-q", "origin")
        _git(path, "branch", "older", first)
        _git(path, "push", "-q", "origin", "--delete", "tmp")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref refs/heads/older", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_force_pushed_remote_branch_keeps_a_local_branch(self):
        """The old tip is still cached in refs/remotes, but origin moved."""
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "wip")
        self.commit(path)
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/tmp")
        _git(path, "fetch", "-q", "origin")
        _git(path, "push", "-q", "-f", "origin", "main:refs/heads/tmp")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref refs/heads/wip", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_stale_remote_tracking_ref_alone_keeps_the_clone(self):
        """cx2 #10371: a branch deleted on the forge may survive only in
        refs/remotes/*, with no local branch; that copy is a subject too."""
        path = self.clone()
        base = _git(path, "rev-parse", "--abbrev-ref", "HEAD").strip()
        _git(path, "checkout", "-q", "-b", "tmp")
        self.commit(path)
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/tmp")
        _git(path, "fetch", "-q", "origin")
        _git(path, "checkout", "-q", base)
        _git(path, "branch", "-q", "-D", "tmp")
        # deleted on the forge by another host: a push would also prune the
        # clone's own remote-tracking copy
        _git(self.main, "branch", "-q", "-D", "tmp")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("refs/remotes/origin/tmp", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_local_branch_reachable_from_a_live_remote_tip_is_removed(self):
        """An ancestor of a current origin tip is preserved: no exact name
        needed when origin still carries the commit's history."""
        path = self.clone()
        ancestor = _git(path, "rev-parse", "HEAD").strip()
        _write(os.path.join(self.main, "next"), 8)
        _git(self.main, "add", "next")
        _git(self.main, "commit", "-q", "-m", "next")
        _git(self.main, "push", "-q", "origin", "main")
        _git(path, "fetch", "-q", "origin")
        _git(path, "branch", "ancestor", ancestor)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "retrait")

    def test_local_candidate_ref_is_kept(self):
        path = self.clone()
        base = _git(path, "rev-parse", "HEAD").strip()
        tree = _git(path, "rev-parse", "HEAD^{tree}").strip()
        sha = _git(path, "commit-tree", tree, "-p", base,
                   input_text="draft").strip()
        _git(path, "update-ref", "refs/ameesh/candidates/remise/1/main-abc", sha)
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("refs/ameesh/candidates", row["detail"])

    def test_unreadable_origin_keeps_an_unproved_local_branch(self):
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "wip")
        self.commit(path)
        _git(path, "remote", "set-url", "origin",
             os.path.join(self.base, "gone.git"))
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("origin unreadable", row["detail"])

    def test_origin_on_this_host_is_no_proof(self):
        """#10377: a clone whose origin is a repository of the host (a path,
        `file://`) is not proved off-host, even when that origin names it."""
        self.off_host.stop()
        path = self.clone()
        _git(path, "checkout", "-q", "-b", "wip")
        self.commit(path)
        _git(path, "push", "-q", "origin", "HEAD:refs/heads/wip")
        row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("not proved off-host", row["detail"])
        self.assertIn(self.main, row["detail"])

    def test_the_declared_forges_judge_the_origin(self):
        """#10377: the pass reads `forge_hosts` of the configuration."""
        self.off_host.stop()
        self.cfg.forge_hosts = ("forge.example",)
        path = self.clone()
        with mock.patch.object(state_clones, "_off_host",
                               return_value=False) as off_host:
            row = self.plan_for(path, self.reap())
        self.assertEqual(row["action"], "garde")
        self.assertIn("not a declared forge", row["detail"])
        off_host.assert_called_with(self.main, ("forge.example",))


class OffHostTest(unittest.TestCase):
    """#10377: only an URL that reaches a declared forge is an off-host proof
    (an address or an alias of this host is a doubt, ameesh-cx2)."""

    def setUp(self):
        # the SSH configuration sends each host to itself, unless a test says
        patcher = mock.patch.object(state_clones, "_ssh_hostname",
                                    side_effect=lambda host: host)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_forge_urls_are_off_host(self):
        for url in ("https://github.com/manaty/ameesh.git",
                    "https://GitHub.com./manaty/ameesh.git",
                    "ssh://git@github.com:22/manaty/ameesh.git",
                    "git://github.com/manaty/ameesh",
                    "git@github.com:manaty/ameesh.git"):
            with self.subTest(url=url):
                self.assertTrue(state_clones._off_host(url))

    def test_declared_forges_are_off_host(self):
        forges = ("github.com", "forge.example")
        self.assertTrue(state_clones._off_host("https://forge.example/x.git", forges))
        self.assertFalse(state_clones._off_host("https://github.com/x.git",
                                                ("forge.example",)))

    def test_other_urls_are_a_doubt(self):
        for url in ("/home/ameesh/work/ameesh-train",
                    "../ameesh-train", "ameesh-train",
                    "file:///home/ameesh/work/ameesh-train",
                    "ext::ssh -i key github.com %S x", "fd::17",
                    "https://localhost/x.git", "ssh://127.0.0.1/x",
                    "ssh://10.78.0.12/chemin", "10.78.0.12:chemin",
                    "ssh://[::1]/x", "ssh://[2001:db8::1]/x.git", "localhost:x.git",
                    "ssh://ameesh-agents-2/x", "ameesh-agents-2:x.git",
                    "https://forge.example/x.git",
                    "https://github.com.example.org/x.git",
                    "ftp://github.com/x", ""):
            with self.subTest(url=url):
                self.assertFalse(state_clones._off_host(url))

    def test_an_ssh_alias_goes_where_ssh_sends_it(self):
        # `Host github.com` / `HostName 10.78.0.12` in the SSH configuration
        with mock.patch.object(state_clones, "_ssh_hostname",
                               return_value="10.78.0.12"):
            self.assertFalse(state_clones._off_host("git@github.com:x/y.git"))
            self.assertFalse(state_clones._off_host("ssh://github.com/x/y.git"))
            # HTTPS does not go through the SSH configuration
            self.assertTrue(state_clones._off_host("https://github.com/x/y.git"))
        with mock.patch.object(state_clones, "_ssh_hostname", return_value=None):
            self.assertFalse(state_clones._off_host("git@github.com:x/y.git"))


class SshHostnameTest(unittest.TestCase):
    """#10377: `ssh -G` gives the host an SSH alias really reaches."""

    def test_the_configuration_is_applied(self):
        if shutil.which("ssh") is None:
            self.skipTest("ssh client unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            config = os.path.join(tmp, "config")
            with open(config, "w", encoding="utf-8") as f:
                f.write("Host github.com\n  HostName 10.78.0.12\n")
            run = subprocess.run

            def ssh_with_config(cmd, **kw):
                return run([cmd[0], "-F", config, *cmd[1:]], **kw)

            with mock.patch.object(state_clones.subprocess, "run",
                                   side_effect=ssh_with_config):
                self.assertEqual("10.78.0.12", state_clones._ssh_hostname("github.com"))

    def test_an_option_is_never_a_host(self):
        with mock.patch.object(state_clones.subprocess, "run") as run:
            self.assertIsNone(state_clones._ssh_hostname("-oProxyCommand=x"))
        run.assert_not_called()
