# SPDX-License-Identifier: AGPL-3.0-only
"""#10371: the regenerable state clones of the trains and the radar.

A clone is removed only when it is idle, unlocked, clean and its removal
leaves no work behind (the composition is rebuilt from the persisted intent,
`train_git.Repository._validate`, and a prepared resolution is pushed to the
forge). These tests pin the guards one by one on real Git repositories.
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

from ameesh import housekeeping as hk
from ameesh import housekeeping_state_clones as state_clones

from .test_l73_housekeeping import (_age_tree, _repo, _sans_processus,
                                    _write)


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

    def clone(self, source="trains", name="deadbeef"):
        path = os.path.join(self.state, *source.split("/"), name + ".clone")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(["git", "clone", "-q", self.main, path],
                       check=True, capture_output=True)
        return path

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
