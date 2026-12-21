# SPDX-License-Identifier: AGPL-3.0-only
"""#10978: the housekeeping pass removes orphaned train clones.

A `trains/*.clone` that no live train engine designates is removed after
7 days, or 24 h under disk pressure, under the same work, holder and lock
guards as #10371. Its train fetch-cache refs (`seen-lease`, queue/remote
branches deleted since the fetch) do not keep it forever; a designated
clone, `trains/shadow/` and a local branch or detached commit holding work
still stay.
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

from ameesh import housekeeping_state_clones as state_clones

from .test_l73_housekeeping import _repo, _sans_processus, _write


def _git(path: str, *args: str, input_text: str | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", path, *args], capture_output=True, text=True, check=True,
        input=input_text,
        env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                 GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))
    return proc.stdout


class TrainOrphanStateClonesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="ameesh-10978-")
        self.addCleanup(shutil.rmtree, self.base)
        _sans_processus(self)
        self.main = _repo(self.base)
        self.state = os.path.join(self.base, "state")
        self.manage = os.path.join(self.state, ".menage")
        os.makedirs(self.manage)
        self.cfg = SimpleNamespace(
            state_dir=self.state,
            host="ag-test",
            runner="runner-current@ag-test",
            forge_hosts=("github.com",),
            train={
                "schema": "ameesh-train-host/1",
                "host": "ag-test",
                "mode": "active",
                "projects": {
                    "ameesh": {
                        "repo": self.main,
                        "target": "main",
                        "github": "manaty/ameesh",
                        "canon": self.base,
                        "canon_commit": "a" * 40,
                        "ci_contract": "ameesh",
                        "provenance": "review_provenance",
                        "reservation": "packet_reservation",
                        "deadline_minutes": 30,
                        "candidate": False,
                        "initial_since": None,
                    },
                },
            },
        )
        self.owners = {"runner-current@ag-test", "runner-live@ag-test"}
        self.designated_by_owner = {}
        for owner in sorted(self.owners):
            paths, doubt = state_clones.designated_train_clones(
                self.cfg, owners=[owner])
            self.assertEqual(doubt, "")
            self.designated_by_owner[owner] = next(iter(paths))
        self.designated = set(self.designated_by_owner.values())
        self.lock = os.path.join(self.manage, "artifacts.lock")
        self.journal = os.path.join(self.manage, "artifacts.journal")
        self.now = time.time() + 8 * 24 * 3600
        self.off_host = mock.patch.object(state_clones, "_off_host",
                                          return_value=True)
        self.off_host.start()
        self.addCleanup(mock.patch.stopall)

    def clone_at(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(["git", "clone", "-q", self.main, path],
                       check=True, capture_output=True)
        return path

    def clone(self, source="trains", name="deadbeef"):
        return self.clone_at(os.path.join(self.state, *source.split("/"),
                                          name + ".clone"))

    def cache_commit(self, path, message="cache only"):
        base = _git(path, "rev-parse", "HEAD").strip()
        tree = _git(path, "rev-parse", "HEAD^{tree}").strip()
        return _git(path, "commit-tree", tree, "-p", base,
                    input_text=message).strip()

    def add_unproved_cache_refs(self, path):
        sha = self.cache_commit(path)
        _git(path, "update-ref", "refs/ameesh/seen-lease", sha)
        _git(path, "update-ref", "refs/ameesh/queue/agent/gone", sha)
        _git(path, "update-ref", "refs/remotes/origin/review/gone", sha)
        return sha

    def reap(self, *, dry_run=True, now=None, owners="default",
             pressure=False, cfg=None, **kw):
        if owners == "default":
            owners = self.owners
        return state_clones.reap(
            self.cfg if cfg is None else cfg, dry_run=dry_run,
            now=self.now if now is None else now, lock_path=self.lock,
            journal_path=self.journal, owners=owners, pressure=pressure, **kw)

    def plan_for(self, path, report):
        _entries, plan, _skipped = report
        return next(row for row in plan if row["path"] == path)

    def test_orphan_train_clone_is_listed_then_removed(self):
        path = self.clone()
        self.add_unproved_cache_refs(path)
        _entries, plan, skipped = self.reap()
        self.assertEqual(skipped, [])
        row = self.plan_for(path, (_entries, plan, skipped))
        self.assertEqual(row["action"], "retrait")
        self.assertTrue(row["data"].get("orphan"))
        self.assertTrue(os.path.isdir(path))
        entries, plan, skipped = self.reap(dry_run=False)
        self.assertEqual(skipped, [])
        self.assertFalse(os.path.exists(path))
        self.assertTrue(any(e["path"] == path and e["action"] == "removed"
                            for e in entries))

    def test_orphan_is_kept_before_seven_days_unless_disk_is_pressured(self):
        path = self.clone()
        self.add_unproved_cache_refs(path)
        two_days = time.time() + 2 * 24 * 3600
        row = self.plan_for(path, self.reap(now=two_days, pressure=False))
        self.assertEqual(row["action"], "garde")
        self.assertIn("orphan train clone", row["detail"])
        row = self.plan_for(path, self.reap(now=two_days, pressure=True))
        self.assertEqual(row["action"], "retrait")

    def test_clean_orphan_with_proved_refs_is_removed(self):
        path = self.clone()
        row = self.plan_for(path, self.reap(pressure=True))
        self.assertEqual(row["action"], "retrait")
        self.assertTrue(row["data"].get("orphan"))

    def test_designated_train_clone_is_never_removed(self):
        clean = self.clone_at(self.designated_by_owner["runner-live@ag-test"])
        unproved = self.clone_at(
            self.designated_by_owner["runner-current@ag-test"])
        self.add_unproved_cache_refs(unproved)
        _entries, plan, skipped = self.reap(pressure=True)
        self.assertEqual(skipped, [])
        for path in (clean, unproved):
            row = self.plan_for(path, (_entries, plan, skipped))
            self.assertEqual(row["action"], "garde")
            self.assertTrue(row["data"].get("designated"))
            self.assertNotIn("orphan", row["data"])
            self.assertIn("designated", row["detail"])
            self.assertTrue(os.path.isdir(path))
        entries, plan, _skipped = self.reap(dry_run=False, pressure=True)
        self.assertFalse([e for e in entries
                          if e["action"] in ("removed", "partial")])
        for path in (clean, unproved):
            self.assertTrue(os.path.isdir(path))
            self.assertFalse([row for row in plan
                              if row["path"] == path
                              and row["action"] == "retrait"])

    def test_shadow_clone_is_never_an_orphan(self):
        path = self.clone("trains/shadow")
        self.add_unproved_cache_refs(path)
        row = self.plan_for(path, self.reap(pressure=True))
        self.assertEqual(row["action"], "garde")
        self.assertNotIn("orphan", row["data"])
        self.assertTrue(os.path.isdir(path))

    def test_orphan_work_guards_still_apply(self):
        dirty = self.clone(name="dirty")
        _write(os.path.join(dirty, "untracked.txt"), 8)
        row = self.plan_for(dirty, self.reap(pressure=True))
        self.assertEqual(row["action"], "garde")
        self.assertIn("untracked", row["detail"])
        locked = self.clone(name="locked")
        handle = open(locked + ".worktree.lock", "a+")
        self.addCleanup(handle.close)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        row = self.plan_for(locked, self.reap(pressure=True))
        self.assertEqual(row["action"], "garde")
        self.assertIn("lock held", row["detail"])
        self.assertTrue(os.path.isdir(dirty))
        self.assertTrue(os.path.isdir(locked))

    def test_orphan_local_branch_and_draft_refs_are_kept(self):
        branch = self.clone(name="branch")
        sha = self.cache_commit(branch)
        _git(branch, "update-ref", "refs/heads/wip", sha)
        row = self.plan_for(branch, self.reap(pressure=True))
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref refs/heads/wip", row["detail"])
        draft = self.clone(name="draft")
        sha = self.cache_commit(draft)
        _git(draft, "update-ref", "refs/ameesh/candidates/remise/1/main-abc", sha)
        row = self.plan_for(draft, self.reap(pressure=True))
        self.assertEqual(row["action"], "garde")
        self.assertIn("refs/ameesh/candidates", row["detail"])
        self.assertTrue(os.path.isdir(branch))
        self.assertTrue(os.path.isdir(draft))

    def test_detached_non_train_commit_is_kept(self):
        path = self.clone()
        sha = self.cache_commit(path)
        _git(path, "checkout", "-q", "--detach", sha)
        row = self.plan_for(path, self.reap(pressure=True))
        self.assertEqual(row["action"], "garde")
        self.assertIn("local ref HEAD", row["detail"])
        self.assertTrue(os.path.isdir(path))

    def test_detached_derived_train_commit_is_removed(self):
        frozen = _git(self.main, "rev-parse", "HEAD").strip()
        _git(self.main, "checkout", "-q", "-b", "frozen")
        _write(os.path.join(self.main, "frozen.txt"), 4)
        _git(self.main, "add", "frozen.txt")
        _git(self.main, "commit", "-q", "-m", "frozen")
        frozen_new = _git(self.main, "rev-parse", "HEAD").strip()
        _git(self.main, "push", "-q", "origin", "frozen")
        _git(self.main, "checkout", "-q", "main")
        self.assertNotEqual(frozen, frozen_new)
        path = self.clone()
        base = _git(path, "rev-parse", "refs/remotes/origin/main").strip()
        tree = _git(path, "merge-tree", "--write-tree", base,
                    frozen_new).splitlines()[0].strip()
        message = ("Train intermediate\n\n"
                   '{"admission": [1, 2, "main", 3, "%s", "src"], '
                   '"base": "%s", "source": "src", "target": "main"}'
                   % (frozen_new, base))
        sha = _git(path, "commit-tree", tree, "-p", base, "-p", frozen_new,
                   input_text=message).strip()
        _git(path, "checkout", "-q", "--detach", sha)
        row = self.plan_for(path, self.reap(pressure=True))
        self.assertEqual(row["action"], "retrait")

    def test_orphan_rule_is_off_without_train_configuration(self):
        path = self.clone()
        self.add_unproved_cache_refs(path)
        cfg = SimpleNamespace(state_dir=self.state, host="ag-test",
                              runner="runner-current@ag-test",
                              forge_hosts=("github.com",))
        row = self.plan_for(path, self.reap(pressure=True, cfg=cfg))
        self.assertEqual(row["action"], "garde")
        self.assertNotIn("orphan", row["data"])
        self.assertTrue(os.path.isdir(path))

    def test_unknown_live_owners_disable_the_orphan_rule(self):
        path = self.clone()
        _entries, plan, skipped = self.reap(pressure=True, owners=None)
        row = self.plan_for(path, (_entries, plan, skipped))
        self.assertEqual(row["action"], "garde")
        self.assertNotIn("orphan", row["data"])
        self.assertIn("train clone kept", row["detail"])
        self.assertTrue(any("live train owners unreadable" in line
                            for line in skipped))
        self.assertTrue(os.path.isdir(path))

    def test_invalid_train_configuration_is_a_doubt(self):
        path = self.clone()
        cfg = SimpleNamespace(state_dir=self.state, host="ag-test",
                              runner="runner-current@ag-test",
                              forge_hosts=("github.com",),
                              train={"schema": "wrong"})
        _entries, plan, skipped = self.reap(pressure=True, cfg=cfg)
        row = self.plan_for(path, (_entries, plan, skipped))
        self.assertEqual(row["action"], "garde")
        self.assertNotIn("orphan", row["data"])
        self.assertIn("train clone kept", row["detail"])
        self.assertTrue(any("orphan train clones kept" in line
                            for line in skipped))
        self.assertTrue(os.path.isdir(path))

    def test_live_runner_owners_reads_liveness_per_host(self):
        rows = [
            {"name": "a", "host": "ag-test", "runner_seen_host": "ag-test",
             "runner_seen_owner": "runner-a@ag-test", "runner_seen_ts": 950.0},
            {"name": "b", "host": "ag-test", "runner_seen_host": "ag-test",
             "runner_seen_owner": "runner-b@ag-test", "runner_seen_ts": 700.0},
            {"name": "c", "host": "other", "runner_seen_host": "other",
             "runner_seen_owner": "runner-c@other", "runner_seen_ts": 990.0},
            {"name": "d", "host": "ag-test", "runner_seen_host": "ag-test",
             "runner_seen_owner": "", "runner_seen_ts": 990.0},
        ]
        owners = state_clones.live_runner_owners(
            self.cfg, rows, host="ag-test", now=1000.0)
        self.assertEqual(owners, {"runner-current@ag-test",
                                  "runner-a@ag-test"})
