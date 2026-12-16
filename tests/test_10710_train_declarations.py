# SPDX-License-Identifier: AGPL-3.0-only
"""#10710: train renumbering carries staging declarations and their trace.

The train renumbers the migrations a member adds (max+1 of the target). The
staging declaration is keyed by migration path and bound to the SQL checksum:
when the renumbering leaves the SQL bytes (and so its checksum) identical, the
declaration key moves with the migration and its restore path follows. The
plan and the final commit message carry the old -> new path correspondence.
The staging gate accepts a declaration still keyed by the old path only when
an authenticated train commit maps it to the new path and the checksum is
equal; a different checksum is always refused. A signed owner decision is
bound to the approved migration path and checksum, so a modified SQL cannot
reuse it.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from ameesh import staging_migrations as sm
from ameesh import train_git, train_migrations

from .test_l160b_radar import MIG, _git, _write
from .test_l160e2_land import _Land

TRACE_PREFIX = "ameesh-migration-path:"
POLICY = ".ameesh/staging-migrations.json"
TRAIN_ENV = {
    "GIT_AUTHOR_NAME": "ameesh train",
    "GIT_AUTHOR_EMAIL": "train@ameesh.invalid",
    "GIT_COMMITTER_NAME": "ameesh train",
    "GIT_COMMITTER_EMAIL": "train@ameesh.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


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


def _write_tree(repo, files):
    handle, index = tempfile.mkstemp(prefix="ameesh-10710-index-",
                                     dir=os.environ.get("TMPDIR"))
    os.close(handle)
    os.unlink(index)
    env = dict(os.environ, GIT_INDEX_FILE=index)
    try:
        for path, text in sorted(files.items()):
            blob = subprocess.run(
                ["git", "-C", repo, "hash-object", "-w", "--stdin"],
                input=text.encode("utf-8"), capture_output=True, check=True).stdout
            subprocess.run(
                ["git", "-C", repo, "update-index", "--add", "--cacheinfo",
                 "100644,%s,%s" % (blob.decode().strip(), path)],
                env=env, capture_output=True, check=True)
        return subprocess.run(["git", "-C", repo, "write-tree"], env=env,
                              capture_output=True, check=True).stdout.decode().strip()
    finally:
        if os.path.exists(index):
            os.unlink(index)


def _commit_tree(repo, tree, parents, message, *, env=None):
    args = ["git", "-C", repo, "commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    return subprocess.run(
        args, input=message, text=True, capture_output=True, check=True,
        env=dict(os.environ, **(env or {}))).stdout.strip()


def _member(lot, frozen_sha):
    return [lot, 1, "main", 1, frozen_sha, "github.com/o/r"]


def _train_message(base, members, migrations, traces):
    header = {"source": "github.com/o/r", "target": "main", "base": base,
              "nonce": "n", "members": members}
    lines = ["Integration train", "", json.dumps(header, sort_keys=True), ""]
    lines += ["ameesh-migration: %d %d %d" % (lot, reserved, landed)
              for lot, reserved, landed in migrations]
    lines += [sm.trace_line(old, new, lot) for old, new, lot in traces]
    lines += ["ameesh-work: %d" % member[0] for member in members]
    return "\n".join(lines) + "\n"


def _train_commit(repo, tree, base, members, migrations, traces):
    parents = list(dict.fromkeys([base] + [member[4] for member in members]))
    return _commit_tree(repo, tree, parents,
                        _train_message(base, members, migrations, traces),
                        env=TRAIN_ENV)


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
        return _commit_tree(self.repo, tree, [parent], message)

    def policy_at(self, tree):
        return json.loads(_git(self.repo, "show", tree + ":" + POLICY))

    def test_renumber_moves_declaration_and_gate_passes(self):
        sql = "DROP TABLE legacy;\n"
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
        tree = sm.GitTree(self.repo, self.commit_tree(out["tree"], head))
        calls = []
        report = sm.inventory(
            tree, [new_sql],
            signed_decision=lambda *args: calls.append(args) or True)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [(42, 1, "a", new_sql, new_sql, _sha(sql))])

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
        declaration = dict(_declaration(sql, 1, old_restore,
                                        decision=42, approval_option="a"))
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
        tree = sm.GitTree(self.repo, self.commit_tree(out["tree"], head))
        report = sm.inventory(tree, [new_sql], signed_decision=lambda *args: False)
        self.assertFalse(report["allowed"])
        self.assertIn("missing declaration for this checksum",
                      report["files"][0]["reason"])
        self.assertNotIn("renumbered_from", report["files"][0])


class GateTraceTest(unittest.TestCase):
    """The gate resolves an old-path declaration through an authenticated trace."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = os.path.join(self.temp.name)
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "user.email", "test@localhost")
        self.base_files = {"README.md": "base\n"}
        self.base = self.commit(self.base_files, [], "base")

    def commit(self, files, parents, message="fixture", env=None):
        return _commit_tree(self.repo, _write_tree(self.repo, files), parents,
                            message, env=env)

    def member(self, old_sql, sql, extra=None):
        files = dict(self.base_files)
        files[old_sql] = sql
        files.update(extra or {})
        return self.commit(files, [self.base], "member")

    def train(self, files, members, migrations, traces):
        return _train_commit(self.repo, _write_tree(self.repo, files), self.base,
                             members, migrations, traces)

    def inventory(self, paths, sha, verifier=lambda *args: False):
        return sm.inventory(sm.GitTree(self.repo, sha), paths,
                            signed_decision=verifier)

    def test_old_path_declaration_is_recognised_by_the_trace_at_equal_checksum(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        frozen = self.member(old_sql, sql)
        files = dict(self.base_files)
        files.update({new_sql: sql, restore: "-- restore feature\n",
                      POLICY: _policy({old_sql: _declaration(sql, 1, restore)})})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1)])
        report = self.inventory([new_sql], sha)
        self.assertTrue(report["allowed"], report)
        row = report["files"][0]
        self.assertEqual(row["classification"], "relaxation")
        self.assertEqual(row["renumbered_from"], old_sql)

    def test_old_path_destructive_declaration_binds_the_signed_decision(self):
        sql = "DROP TABLE legacy;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        frozen = self.member(old_sql, sql)
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a"}
        files = dict(self.base_files)
        files.update({new_sql: sql, POLICY: _policy({old_sql: declaration})})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1)])
        calls = []
        report = self.inventory(
            [new_sql], sha,
            lambda *args: calls.append(args) or True)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [(42, 1, "a", old_sql, new_sql, _sha(sql))])
        self.assertEqual(report["files"][0]["renumbered_from"], old_sql)
        refused = self.inventory([new_sql], sha, lambda *args: False)
        self.assertFalse(refused["allowed"])
        self.assertIn("signed owner agreement", refused["files"][0]["reason"])

    def test_changed_checksum_cannot_reuse_the_same_signed_decision(self):
        sql = "DROP TABLE legacy;\n"
        changed = "DROP TABLE legacy, other;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        frozen = self.member(old_sql, sql)
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a"}
        files = dict(self.base_files)
        files.update({new_sql: sql, POLICY: _policy({old_sql: declaration})})
        train = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                           [(old_sql, new_sql, 1)])
        # A later commit modifies the SQL and re-binds the old-path declaration
        # to the new checksum while reusing the same owner decision.
        later = dict(files)
        later[new_sql] = changed
        later[POLICY] = _policy({old_sql: dict(declaration,
                                               checksum=_sha(changed))})
        checked = self.commit(later, [train], "changed SQL")
        seen = []
        report = self.inventory(
            [new_sql], checked,
            lambda *args: seen.append(args) or False)
        self.assertFalse(report["allowed"])
        self.assertEqual(seen, [(42, 1, "a", old_sql, new_sql, _sha(changed))])

    def test_old_path_declaration_with_a_different_checksum_is_refused(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        frozen = self.member(old_sql, sql)
        files = dict(self.base_files)
        files.update({new_sql: sql, restore: "-- restore feature\n",
                      POLICY: _policy({old_sql: dict(
                          _declaration(sql, 1, restore),
                          checksum=_sha(sql + "-- changed\n"))})})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1)])
        report = self.inventory([new_sql], sha)
        self.assertFalse(report["allowed"])
        self.assertIn("missing declaration for this checksum",
                      report["files"][0]["reason"])

    def test_a_direct_declaration_takes_precedence_over_the_old_path_trace(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        frozen = self.member(old_sql, sql)
        files = dict(self.base_files)
        files.update({new_sql: sql, restore: "-- restore feature\n",
                      POLICY: _policy({
                          old_sql: _declaration(sql, 1, restore),
                          new_sql: dict(_declaration(sql, 1, restore),
                                        checksum="0" * 64),
                      })})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1)])
        report = self.inventory([new_sql], sha)
        self.assertFalse(report["allowed"])
        self.assertIn("missing declaration for this checksum",
                      report["files"][0]["reason"])

    def test_unauthenticated_and_forged_trace_lines_are_ignored(self):
        sql = "ALTER TABLE legacy DROP CONSTRAINT fk;\n"
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        restore = "src/ameesh/rollback/0847_restore.sql"
        frozen = self.member(old_sql, sql)
        files = dict(self.base_files)
        files.update({new_sql: sql, restore: "-- restore feature\n",
                      POLICY: _policy({old_sql: _declaration(sql, 1, restore)})})
        # A plain, non-train commit carrying a trace line grants nothing.
        plain = _commit_tree(
            self.repo, _write_tree(self.repo, files), [self.base, frozen],
            "Integration train\n\n" + _trace_line(old_sql, new_sql))
        self.assertFalse(self.inventory([new_sql], plain)["allowed"])
        # A train-shaped commit whose old-path blob differs from the new blob
        # cannot authenticate the correspondence.
        old_different = dict(self.base_files)
        old_different[old_sql] = sql + "-- old bytes\n"
        frozen_diff = self.commit(old_different, [self.base], "member other")
        sha = self.train(files, [_member(1, frozen_diff)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1)])
        self.assertFalse(self.inventory([new_sql], sha)["allowed"])
        # A trace line whose lot is not declared by the train commit grants
        # nothing.
        wrong_lot = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                               [(old_sql, new_sql, 2)])
        self.assertFalse(self.inventory([new_sql], wrong_lot)["allowed"])
        # A trace line incoherent with `ameesh-migration:` numbering grants
        # nothing.
        wrong_numbers = self.train(files, [_member(1, frozen)], [(1, 849, 848)],
                                   [(old_sql, new_sql, 1)])
        self.assertFalse(self.inventory([new_sql], wrong_numbers)["allowed"])

    def test_two_renumbered_members_are_traced_in_chain(self):
        sql_a = "ALTER TABLE a DROP CONSTRAINT fk_a;\n"
        sql_b = "ALTER TABLE b DROP CONSTRAINT fk_b;\n"
        old_a, new_a = MIG + "/0848_a.sql", MIG + "/0847_a.sql"
        old_b, new_b = MIG + "/0849_b.sql", MIG + "/0848_b.sql"
        restore_a = "src/ameesh/rollback/0847_restore.sql"
        restore_b = "src/ameesh/rollback/0848_restore.sql"
        frozen_a = self.member(old_a, sql_a)
        frozen_b = self.member(old_b, sql_b)
        files = dict(self.base_files)
        files.update({
            new_a: sql_a, new_b: sql_b,
            restore_a: "-- restore a\n", restore_b: "-- restore b\n",
            POLICY: _policy({
                old_a: _declaration(sql_a, 1, restore_a),
                old_b: _declaration(sql_b, 2, restore_b),
            }),
        })
        sha = self.train(files, [_member(1, frozen_a), _member(2, frozen_b)],
                         [(1, 848, 847), (2, 849, 848)],
                         [(old_a, new_a, 1), (old_b, new_b, 2)])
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
