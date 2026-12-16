# SPDX-License-Identifier: AGPL-3.0-only
"""#10710: train renumbering carries staging declarations and their trace.

The train renumbers the migrations a member adds (max+1 of the target). The
staging declaration is keyed by migration path and bound to the SQL checksum:
when the renumbering leaves the SQL bytes (and so its checksum) identical, the
declaration key moves with the migration and its restore path follows. The
plan and the final commit message carry the old -> new path correspondence.
The staging gate accepts a declaration still keyed by the old path only when
the plan trace maps it to the new path and the checksum is equal; a different
checksum is always refused.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest

from ameesh import staging_migrations as sm
from ameesh import train_git, train_migrations

from .test_l160b_radar import MIG, _git, _write
from .test_l160e2_land import _Land

TRACE_PREFIX = "ameesh-migration-path:"
POLICY = ".ameesh/staging-migrations.json"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _trace_line(old: str, new: str, lot: int = 1) -> str:
    return TRACE_PREFIX + " " + json.dumps(
        {"from": old, "to": new, "lot": lot}, sort_keys=True, separators=(",", ":"))


def _policy(declarations: dict) -> str:
    return json.dumps({"schema": "ameesh-staging-migrations/1",
                       "declarations": declarations}, indent=2, ensure_ascii=False) + "\n"


def _declaration(sql: str, lot: int, restore: str, **extra) -> dict:
    return dict(checksum=_sha(sql), lot=lot, restore=restore, **extra)


class RewriteDeclarationsTest(unittest.TestCase):
    """Deterministic rewrite of the staging declaration key."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10710-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "user.email", "test@localhost")
        _write(self.repo, MIG + "/0846_base.sql", "-- 846 base\n")
        _write(self.repo, "src/ameesh/rollback/0846_restore.sql", "-- 846 restore\n")
        _write(self.repo, POLICY, _policy({}))
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "base 846")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.layout = train_migrations.Layout(MIG, 4)
        self.row = dict(work_item_id=1, branch="lot/1", generation=1, target="main",
                        frozen_id=1, frozen_sha="0" * 40, source="github.com/o/r")

    def merge(self, branch, files):
        _git(self.repo, "checkout", "-q", "-b", branch, self.base)
        for path, text in files.items():
            _write(self.repo, path, text)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", branch)
        frozen = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "merge", "-q", "--no-ff", "-m", "Merge " + branch, branch)
        return frozen, _git(self.repo, "rev-parse", "HEAD")

    def commit_tree(self, tree, parent, message="fixture"):
        return _git(self.repo, "commit-tree", tree, "-p", parent, "-m", message)

    def policy_at(self, tree):
        return json.loads(_git(self.repo, "show", tree + ":" + POLICY))

    def test_renumber_moves_declaration_and_gate_passes(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        new_restore = "src/ameesh/rollback/0847_restore.sql"
        declaration = dict(_declaration(sql, 1, old_restore,
                                       decision=42, approval_option="a"))
        _, head = self.merge("lot/1", {
            old_sql: sql,
            old_restore: "-- restore feature\n",
            POLICY: _policy({old_sql: declaration}),
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        self.assertEqual([(entry["reserved"], entry["landed"])
                          for entry in out["migrations"]], [(848, 847)])
        self.assertEqual(out["migrations"][0]["files"], [
            {"from": old_sql, "to": new_sql},
            {"from": old_restore, "to": new_restore},
        ])
        data = self.policy_at(out["tree"])
        self.assertEqual(list(data["declarations"]), [new_sql])
        moved = data["declarations"][new_sql]
        self.assertEqual(moved["checksum"], _sha(sql))
        self.assertEqual(moved["restore"], new_restore)
        self.assertEqual((moved["lot"], moved["decision"], moved["approval_option"]),
                         (1, 42, "a"))
        self.assertEqual(_git(self.repo, "show", out["tree"] + ":" + new_sql), sql.rstrip("\n"))
        tree = sm.GitTree(self.repo, self.commit_tree(
            out["tree"], head, "Integration train\n\n" + _trace_line(old_sql, new_sql)))
        calls = []
        report = sm.inventory(tree, [new_sql],
                              signed_decision=lambda *args: calls.append(args) or False)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [])

    def test_declaration_committed_on_the_target_is_moved(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        new_restore = "src/ameesh/rollback/0847_restore.sql"
        # The declaration landed on main before the migration's lot (as in the
        # #10664 shape: the orchestrator declares on the target first).
        _write(self.repo, POLICY, _policy({
            old_sql: _declaration(sql, 1, old_restore)}))
        _git(self.repo, "add", POLICY)
        _git(self.repo, "commit", "-qm", "declare 848")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        _, head = self.merge("lot/2", {
            old_sql: sql,
            old_restore: "-- restore feature\n",
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        data = self.policy_at(out["tree"])
        self.assertEqual(list(data["declarations"]), [new_sql])
        self.assertEqual(data["declarations"][new_sql]["checksum"], _sha(sql))
        self.assertEqual(data["declarations"][new_sql]["restore"], new_restore)

    def test_a_changed_checksum_is_not_carried_and_the_gate_refuses(self):
        sql = "-- 848 feature\nALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        new_restore = "src/ameesh/rollback/0847_restore.sql"
        declaration = _declaration(sql, 1, old_restore)
        _, head = self.merge("lot/3", {
            old_sql: sql,
            old_restore: "-- restore feature\n",
            POLICY: _policy({old_sql: declaration}),
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        data = self.policy_at(out["tree"])
        # The bytes changed with the comment number: the declaration keeps its
        # old path and old checksum, never silently re-bound.
        self.assertEqual(list(data["declarations"]), [old_sql])
        self.assertEqual(data["declarations"][old_sql], declaration)
        new_text = _git(self.repo, "show", out["tree"] + ":" + new_sql)
        self.assertIn("-- 847 feature", new_text)
        self.assertNotEqual(_sha(new_text), _sha(sql))
        trace = "Integration train\n\n" + _trace_line(old_sql, new_sql)
        tree = sm.GitTree(self.repo, self.commit_tree(out["tree"], head, trace))
        report = sm.inventory(tree, [new_sql], signed_decision=lambda *args: False)
        self.assertFalse(report["allowed"])
        self.assertIn("missing declaration for this checksum",
                      report["files"][0]["reason"])
        self.assertNotIn("renumbered_from", report["files"][0])


class GateTraceTest(unittest.TestCase):
    """The gate resolves an old-path declaration through the plan trace."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = os.path.join(self.temp.name)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "user.email", "test@localhost")

    def put(self, path, text):
        _write(self.repo, path, text)

    def commit(self, message="fixture"):
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "--allow-empty", "-qm", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def inventory(self, paths, sha, verifier=lambda *args: False):
        return sm.inventory(sm.GitTree(self.repo, sha), paths,
                            signed_decision=verifier)

    def test_old_path_declaration_is_recognised_by_the_trace_at_equal_checksum(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        self.put(new_sql, sql)
        self.put(restore, "-- restore feature\n")
        self.put(POLICY, _policy({old_sql: _declaration(sql, 1, restore)}))
        sha = self.commit("Integration train\n\n" + _trace_line(old_sql, new_sql))
        report = self.inventory([new_sql], sha)
        self.assertTrue(report["allowed"], report)
        row = report["files"][0]
        self.assertEqual(row["classification"], "relaxation")
        self.assertEqual(row["renumbered_from"], old_sql)

    def test_old_path_declaration_with_a_different_checksum_is_refused(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        self.put(new_sql, sql)
        self.put(restore, "-- restore feature\n")
        self.put(POLICY, _policy({old_sql: dict(
            _declaration(sql, 1, restore), checksum=_sha(sql + "-- changed\n"))}))
        sha = self.commit("Integration train\n\n" + _trace_line(old_sql, new_sql))
        report = self.inventory([new_sql], sha)
        self.assertFalse(report["allowed"])
        self.assertIn("missing declaration for this checksum",
                      report["files"][0]["reason"])

    def test_a_direct_declaration_takes_precedence_over_the_old_path_trace(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        self.put(new_sql, sql)
        self.put(restore, "-- restore feature\n")
        self.put(POLICY, _policy({
            old_sql: _declaration(sql, 1, restore),
            new_sql: dict(_declaration(sql, 1, restore), checksum="0" * 64),
        }))
        sha = self.commit("Integration train\n\n" + _trace_line(old_sql, new_sql))
        report = self.inventory([new_sql], sha)
        self.assertFalse(report["allowed"])
        self.assertIn("missing declaration for this checksum",
                      report["files"][0]["reason"])

    def test_two_renumbered_members_are_traced_in_chain(self):
        sql_a = "ALTER TABLE a DROP CONSTRAINT fk_a;\n"
        sql_b = "ALTER TABLE b DROP CONSTRAINT fk_b;\n"
        old_a, new_a = MIG + "/0848_a.sql", MIG + "/0847_a.sql"
        old_b, new_b = MIG + "/0849_b.sql", MIG + "/0848_b.sql"
        restore_a = "src/ameesh/rollback/0847_restore.sql"
        restore_b = "src/ameesh/rollback/0848_restore.sql"
        self.put(new_a, sql_a)
        self.put(new_b, sql_b)
        self.put(restore_a, "-- restore a\n")
        self.put(restore_b, "-- restore b\n")
        self.put(POLICY, _policy({
            old_a: _declaration(sql_a, 1, restore_a),
            old_b: _declaration(sql_b, 2, restore_b),
        }))
        sha = self.commit("Integration train\n\n" +
                          _trace_line(old_a, new_a, 1) + "\n" +
                          _trace_line(old_b, new_b, 2))
        report = self.inventory([new_a, new_b], sha)
        self.assertTrue(report["allowed"], report)
        by_path = {row["path"]: row for row in report["files"]}
        self.assertEqual(by_path[new_a]["renumbered_from"], old_a)
        self.assertEqual(by_path[new_b]["renumbered_from"], old_b)


class ChainCompositionTest(_Land):
    """Two members renumbered in chain keep both declarations and the trace."""

    def setUp(self):
        super().setUp()
        _write(self.repo, MIG + "/0846_base.sql", "-- 846 base\n")
        _write(self.repo, "src/ameesh/rollback/0846_restore.sql", "-- 846 restore\n")
        _write(self.repo, POLICY, _policy({}))
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "base 846")
        _git(self.repo, "push", "-q", "origin", "main")
        self.clone = train_git.resolutions.Replayer(
            self.repo, os.path.join(self.tmp, "migration.clone"))
        self.recorder = recorder()
        self.repository = train_git.Repository(self.project, self.clone,
                                               migrations=self.recorder)

    def member(self, lot, old_sql, sql, old_restore):
        branch = "lot/%d-%s" % (lot, os.path.basename(old_sql))
        _git(self.repo, "checkout", "-q", "-b", branch, "main")
        _write(self.repo, old_sql, sql)
        _write(self.repo, old_restore, "-- restore %d\n" % lot)
        declaration = _declaration(sql, lot, old_restore)
        declarations = json.loads(_policy({old_sql: declaration}))["declarations"]
        existing = json.loads(_git(self.repo, "show", "main:" + POLICY))["declarations"]
        existing.update(declarations)
        _write(self.repo, POLICY, _policy(existing))
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "migration %d" % lot)
        _git(self.repo, "push", "-q", "origin", branch)
        frozen = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "-q", "main")
        return dict(work_item_id=lot, generation=1, frozen_id=1, frozen_sha=frozen,
                    target="main", source=self.repository.source, branch=branch,
                    queued_ts=0)

    def test_two_members_chain_declarations_plan_and_commit_trace(self):
        sql_a = "ALTER TABLE a DROP CONSTRAINT fk_a;\n"
        sql_b = "ALTER TABLE b DROP CONSTRAINT fk_b;\n"
        old_a, new_a = MIG + "/0848_a.sql", MIG + "/0847_a.sql"
        old_b, new_b = MIG + "/0849_b.sql", MIG + "/0848_b.sql"
        old_ra = "src/ameesh/rollback/0848_restore.sql"
        new_ra = "src/ameesh/rollback/0847_restore.sql"
        old_rb = "src/ameesh/rollback/0849_restore.sql"
        new_rb = "src/ameesh/rollback/0848_restore.sql"
        first = self.member(1, old_a, sql_a, old_ra)
        second = self.member(2, old_b, sql_b, old_rb)
        base = self.repository.target("main")
        plan = self.repository.compose("main", base, [first, second])
        self.assertEqual([(entry["reserved"], entry["landed"])
                          for entry in plan["migrations"]], [(848, 847), (849, 848)])
        self.assertIn({"from": old_a, "to": new_a}, plan["migrations"][0]["files"])
        self.assertIn({"from": old_b, "to": new_b}, plan["migrations"][1]["files"])
        policy = json.loads(_git(self.clone.path, "show",
                                 plan["head"] + ":" + POLICY))
        declarations = policy["declarations"]
        self.assertEqual(sorted(declarations), [new_a, new_b])
        self.assertEqual(declarations[new_a]["checksum"], _sha(sql_a))
        self.assertEqual(declarations[new_a]["restore"], new_ra)
        self.assertEqual(declarations[new_b]["checksum"], _sha(sql_b))
        self.assertEqual(declarations[new_b]["restore"], new_rb)
        message = _git(self.clone.path, "show", "-s", "--format=%B", plan["head"])
        self.assertIn(TRACE_PREFIX, message)
        trace = sm.parse_migration_trace(message)
        self.assertEqual((trace[old_a], trace[old_b]), (new_a, new_b))
        report = sm.inventory(sm.GitTree(self.clone.path, plan["head"]),
                              [new_a, new_b], signed_decision=lambda *args: False)
        self.assertTrue(report["allowed"], report)
        # The plan reconstruction is deterministic, including policy and message.
        again = self.repository.compose("main", base, [first, second],
                                        migrations=plan["migrations"])
        self.assertEqual((again["head"], again["tree"]),
                         (plan["head"], plan["tree"]))


def recorder():
    class Recorder:
        def __init__(self):
            self.calls = []

        def reserve(self, row, path, old, number, target, base=None):
            self.calls.append((row["work_item_id"], old, number))

    return Recorder()


if __name__ == "__main__":
    unittest.main()
