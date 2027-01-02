# SPDX-License-Identifier: AGPL-3.0-only
"""#10710, #10865: train renumbering carries staging declarations and their trace.

The train renumbers the migrations a member adds (max+1 of the target). The
staging declaration is keyed by migration path and bound to the SQL checksum:
when the renumbering leaves the SQL bytes (and so its checksum) identical, or
transforms them only by the deterministic renumbering (renamed basenames,
own number in comment lines, #10865), the declaration key moves with the
migration, its restore path follows and its checksum follows the new bytes.
The plan and the final commit message carry the old -> new path
correspondence. The staging gate accepts a declaration keyed by the old path,
or moved to the new path, only when an authenticated train commit maps it to
the new path, the SQL bytes equal the carrier lot's frozen migration bytes or
their exact deterministic renumbering, and the declaration matches the
carrier lot's frozen declaration (decision and approval_option may still
follow #10702). Any other SQL content or correspondence is refused.
Historical signed decisions keep their contract (carrier lot, project, option
and proof), including those whose text cites neither the checksum nor the
path (#258601, #250472).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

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
        self.assertEqual(calls, [(42, 1, "a")])

    def test_end_to_end_renumbering_accepts_decision_on_old_path_declaration(self):
        from ameesh import decisions
        sql = "DROP TABLE legacy;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        new_restore = "src/ameesh/rollback/0847_restore.sql"
        declaration = dict(_declaration(sql, 1, old_restore),
                           decision=42, approval_option="a")
        frozen, head = self.merge("lot/4", {
            old_sql: sql,
            old_restore: "-- restore feature\n",
            POLICY: _policy({old_sql: declaration}),
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        sha = _train_commit(
            self.repo, out["tree"], self.base, [_member(1, frozen)],
            [(1, 848, 847)],
            [(old_sql, new_sql, 1), (old_restore, new_restore, 1)])
        # The owner decision was answered on 0848 before the train renumbered
        # it; its signed structured approved field carries the checksum of the
        # frozen file (old number), and the declaration moved to 0847. The
        # gate proves the correspondence from the frozen migration/declaration
        # and accepts the frozen sum as well as the renumbered file's sum
        # (#10946).
        view = {"state": "answered", "project": "p", "lot": 1,
                "created_ts": sm.LEGACY_TEXT_BINDING_CUTOFF_TS + 600,
                "question": "Autoriser les migrations 0848_drop (sha256 %s) "
                            "au staging puis en prod ?" % _sha(sql),
                "options": [{"key": "a", "label": "oui : staging puis prod",
                             "approved_sha256": _sha(sql)},
                            {"key": "b", "label": "staging seulement"},
                            {"key": "c", "label": "non"}],
                "answer": {"option": "a", "text": "a"}}
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            verifier = sm.decision_verifier(object(), "p")
            report = sm.inventory(sm.GitTree(self.repo, sha), [new_sql],
                                  signed_decision=verifier)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(report["files"][0]["renumbered_from"], old_sql)
        # Without a full signed SHA-256 the gate refuses: no proof binds the
        # agreement to the exact file.
        no_sum_options = [dict(option) for option in view["options"]]
        for option in no_sum_options:
            option.pop("approved_sha256", None)
        no_sum = dict(view, question=(
            "Autoriser les migrations 0848_drop au staging puis en prod ?"),
            options=no_sum_options)
        with mock.patch.object(decisions, "get", return_value=no_sum), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            refused = sm.inventory(sm.GitTree(self.repo, sha), [new_sql],
                                   signed_decision=verifier)
        self.assertFalse(refused["allowed"])
        self.assertIn("no full sha256 checksum", refused["files"][0]["reason"])
        # A later commit modifying the SQL and re-binding the declaration
        # checksum while reusing the same decision is refused against the
        # carrier lot's frozen declaration.
        changed = "DROP TABLE other;\n"
        later_files = {
            MIG + "/0846_base.sql": "-- 846 base\n",
            "src/ameesh/rollback/0846_restore.sql": "-- 846 restore\n",
            new_sql: changed,
            new_restore: "-- restore feature\n",
            POLICY: _policy({new_sql: dict(
                _declaration(changed, 1, new_restore),
                decision=42, approval_option="a")}),
        }
        later = _commit_tree(self.repo, _write_tree(self.repo, later_files),
                             [sha], "changed SQL")
        report = sm.inventory(sm.GitTree(self.repo, later), [new_sql],
                              signed_decision=lambda *args: True)
        self.assertFalse(report["allowed"])
        self.assertIn("frozen declaration", report["files"][0]["reason"])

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

    def test_comment_renumbering_carries_signed_decision_and_gate_accepts(self):
        # #10865, #11840 : la migration 0848 -> 0847 porte son numéro dans un
        # commentaire. Sa déclaration lie la somme à une décision signée : le
        # train la renomme sans en réécrire les octets (la somme signée reste
        # exacte) ; la déclaration est déplacée, son restore suit, son
        # checksum est inchangé.
        sql = "-- 848 feature\nDROP TABLE legacy;\n"
        new_text = sql
        old_sql = MIG + "/0848_feature.sql"
        new_sql = MIG + "/0847_feature.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        new_restore = "src/ameesh/rollback/0847_restore.sql"
        declaration = dict(_declaration(sql, 1, old_restore,
                                        decision=42, approval_option="a"))
        frozen, head = self.merge("lot/3", {
            old_sql: sql,
            old_restore: "-- restore 848\n",
            POLICY: _policy({old_sql: declaration}),
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        self.assertEqual(out["migrations"][0]["files"], [
            {"from": old_sql, "to": new_sql},
            {"from": old_restore, "to": new_restore},
        ])
        data = self.policy_at(out["tree"])
        self.assertEqual(list(data["declarations"]), [new_sql])
        moved = data["declarations"][new_sql]
        self.assertEqual(moved["checksum"], _sha(new_text))
        self.assertEqual(moved["restore"], new_restore)
        self.assertEqual((moved["lot"], moved["decision"], moved["approval_option"]),
                         (1, 42, "a"))
        self.assertEqual(_git(self.repo, "show", out["tree"] + ":" + new_sql),
                         new_text.rstrip("\n"))
        calls = []
        traces = [(moved["from"], moved["to"], 1)
                  for entry in out["migrations"] for moved in entry["files"]]
        sha = _train_commit(self.repo, out["tree"], self.base,
                            [_member(1, frozen)], [(1, 848, 847)], traces)
        report = sm.inventory(sm.GitTree(self.repo, sha), [new_sql],
                              signed_decision=lambda *args: calls.append(args) or True)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [(42, 1, "a")])
        self.assertEqual(report["files"][0]["renumbered_from"], old_sql)
        # Une autre migration ne peut pas se réclamer de la même autorisation :
        # un contenu étranger à la migration gelée est refusé, même si sa
        # déclaration réutilise la décision 42.
        other_sql = "DROP TABLE other;\n"
        later_files = {
            MIG + "/0846_base.sql": "-- 846 base\n",
            "src/ameesh/rollback/0846_restore.sql": "-- 846 restore\n",
            new_sql: other_sql,
            new_restore: "-- restore 847\n",
            POLICY: _policy({new_sql: dict(
                _declaration(other_sql, 1, new_restore),
                decision=42, approval_option="a")}),
        }
        later = _commit_tree(self.repo, _write_tree(self.repo, later_files),
                             [sha], "another file")
        refused = sm.inventory(sm.GitTree(self.repo, later), [new_sql],
                               signed_decision=lambda *args: True)
        self.assertFalse(refused["allowed"])
        self.assertIn("frozen declaration", refused["files"][0]["reason"])

    def test_unsigned_declaration_still_follows_the_comment_number(self):
        # #10865 sans décision signée : le numéro du commentaire suit, le
        # checksum de la déclaration suit les octets transformés
        sql = "-- 848 feature\nDROP TABLE legacy;\n"
        old_sql, new_sql = MIG + "/0848_feature.sql", MIG + "/0847_feature.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        _frozen, head = self.merge("lot/5", {
            old_sql: sql, old_restore: "-- restore 848\n",
            POLICY: _policy({old_sql: _declaration(sql, 1, old_restore)}),
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        self.assertEqual(_git(self.repo, "show", out["tree"] + ":" + new_sql),
                         "-- 847 feature\nDROP TABLE legacy;")
        self.assertEqual(self.policy_at(out["tree"])["declarations"][new_sql]["checksum"],
                         _sha("-- 847 feature\nDROP TABLE legacy;\n"))

    def test_sign_at_freeze_project_keeps_every_migration_byte(self):
        # #11840 : une signature au gel lie la somme au nom logique (#11421) ;
        # le train renomme sans réécrire, même sans déclaration
        sql = "-- 848 feature\nCREATE TABLE t (id int);\n"
        old_sql, new_sql = MIG + "/0848_feature.sql", MIG + "/0847_feature.sql"
        policy = json.dumps({"schema": "ameesh-staging-migrations/1", "declarations": {},
                             sm.SIGN_AT_FREEZE: True}) + "\n"
        _frozen, head = self.merge("lot/6", {old_sql: sql, POLICY: policy})
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        self.assertEqual(_git(self.repo, "show", out["tree"] + ":" + new_sql) + "\n", sql)
        self.assertEqual(_git(self.repo, "ls-tree", "--name-only", out["tree"], old_sql), "")

    def test_two_migrations_one_lot_with_same_suffix_chained_restores(self):
        # ameesh convention rollback/NNNN_restore.sql: two migrations of one
        # lot renumber 0848_restore -> 0847_restore and 0849_restore ->
        # 0848_restore; the second current restore (0848_restore) is also the
        # old name of the first and must not be substituted twice.
        sql_a = "ALTER TABLE a DROP CONSTRAINT fk_a;\n"
        sql_b = "ALTER TABLE b DROP CONSTRAINT fk_b;\n"
        old_a, new_a = MIG + "/0848_a.sql", MIG + "/0847_a.sql"
        old_b, new_b = MIG + "/0849_b.sql", MIG + "/0848_b.sql"
        old_ra = "src/ameesh/rollback/0848_restore.sql"
        new_ra = "src/ameesh/rollback/0847_restore.sql"
        old_rb = "src/ameesh/rollback/0849_restore.sql"
        new_rb = "src/ameesh/rollback/0848_restore.sql"
        declarations = {
            old_a: _declaration(sql_a, 9, old_ra),
            old_b: _declaration(sql_b, 9, old_rb),
        }
        frozen, head = self.merge("lot/9", {
            old_a: sql_a, old_b: sql_b,
            old_ra: "-- restore a\n", old_rb: "-- restore b\n",
            POLICY: _policy(declarations),
        })
        row = dict(self.row, work_item_id=9)
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, row)
        self.assertEqual([(entry["reserved"], entry["landed"])
                          for entry in out["migrations"]], [(848, 847), (849, 848)])
        data = self.policy_at(out["tree"])
        self.assertEqual(sorted(data["declarations"]), [new_a, new_b])
        self.assertEqual(data["declarations"][new_a]["restore"], new_ra)
        self.assertEqual(data["declarations"][new_b]["restore"], new_rb)
        traces = [(moved["from"], moved["to"], 9)
                  for entry in out["migrations"] for moved in entry["files"]]
        migrations = [(9, entry["reserved"], entry["landed"])
                      for entry in out["migrations"]]
        sha = _train_commit(self.repo, out["tree"], self.base,
                            [_member(9, frozen)], migrations, traces)
        report = sm.inventory(sm.GitTree(self.repo, sha), [new_a, new_b],
                              signed_decision=lambda *args: True)
        self.assertTrue(report["allowed"], report)
        by_path = {row["path"]: row for row in report["files"]}
        self.assertEqual(by_path[new_a]["renumbered_from"], old_a)
        self.assertEqual(by_path[new_b]["renumbered_from"], old_b)

    def test_train_proof_survives_more_than_fifty_later_commits(self):
        sql = "DROP TABLE legacy;\n"
        changed = "DROP TABLE legacy, other;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a"}
        frozen, head = self.merge("lot/10", {
            old_sql: sql,
            POLICY: _policy({old_sql: declaration}),
        })
        out = train_migrations.rewrite(self.repo, self.base, head, self.layout, self.row)
        traces = [(moved["from"], moved["to"], 1)
                  for entry in out["migrations"] for moved in entry["files"]]
        migrations = [(1, entry["reserved"], entry["landed"])
                      for entry in out["migrations"]]
        train = _train_commit(self.repo, out["tree"], self.base,
                              [_member(1, frozen)], migrations, traces)
        parent = train
        for index in range(55):
            parent = self.commit_tree(out["tree"], parent, "noise %d" % index)
        # A later commit changes the SQL and re-binds the direct declaration to
        # the new checksum while reusing the same owner decision. The train
        # proof is more than 50 commits behind and must still bind the
        # declaration to the carrier lot's frozen one.
        later_files = {
            MIG + "/0846_base.sql": "-- 846 base\n",
            "src/ameesh/rollback/0846_restore.sql": "-- 846 restore\n",
            new_sql: changed,
            POLICY: _policy({new_sql: {
                "checksum": _sha(changed), "lot": 1, "decision": 42,
                "approval_option": "a"}}),
        }
        checked = _commit_tree(self.repo, _write_tree(self.repo, later_files),
                               [parent], "changed SQL after 55 commits")
        report = sm.inventory(sm.GitTree(self.repo, checked), [new_sql],
                              signed_decision=lambda *args: True)
        self.assertFalse(report["allowed"])
        self.assertIn("frozen declaration", report["files"][0]["reason"])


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
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        current = _policy({old_sql: _declaration(sql, 1, restore)})
        frozen_policy = _policy({old_sql: _declaration(sql, 1, old_restore)})
        frozen = self.member(old_sql, sql, {
            POLICY: frozen_policy, old_restore: "-- restore feature\n"})
        files = dict(self.base_files)
        files.update({new_sql: sql, restore: "-- restore feature\n",
                      POLICY: current})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1),
                          (old_restore, restore, 1)])
        report = self.inventory([new_sql], sha)
        self.assertTrue(report["allowed"], report)
        row = report["files"][0]
        self.assertEqual(row["classification"], "relaxation")
        self.assertEqual(row["renumbered_from"], old_sql)

    def test_old_path_destructive_declaration_binds_the_signed_decision(self):
        sql = "DROP TABLE legacy;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a"}
        frozen = self.member(old_sql, sql, {POLICY: _policy({old_sql: declaration})})
        files = dict(self.base_files)
        files.update({new_sql: sql, POLICY: _policy({old_sql: declaration})})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1)])
        calls = []
        report = self.inventory(
            [new_sql], sha,
            lambda *args: calls.append(args) or True)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [(42, 1, "a")])
        self.assertEqual(report["files"][0]["renumbered_from"], old_sql)
        refused = self.inventory([new_sql], sha, lambda *args: False)
        self.assertFalse(refused["allowed"])
        self.assertIn("signed owner agreement", refused["files"][0]["reason"])

    def test_changed_checksum_cannot_reuse_the_same_signed_decision(self):
        sql = "DROP TABLE legacy;\n"
        changed = "DROP TABLE legacy, other;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a"}
        frozen = self.member(old_sql, sql, {POLICY: _policy({old_sql: declaration})})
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
        report = self.inventory([new_sql], checked, lambda *args: True)
        self.assertFalse(report["allowed"])
        self.assertIn("frozen declaration", report["files"][0]["reason"])

    def test_old_path_declaration_follows_a_comment_renumbering(self):
        # #10865 : une déclaration restée sous l'ancien chemin, avec le
        # checksum de la migration gelée, autorise la migration renumérotée
        # dont les seuls octets changés sont le numéro en commentaire.
        sql = "-- 848 feature\nDROP TABLE legacy;\n"
        new_sql_text = "-- 847 feature\nDROP TABLE legacy;\n"
        old_sql = MIG + "/0848_drop.sql"
        new_sql = MIG + "/0847_drop.sql"
        old_restore = "src/ameesh/rollback/0848_restore.sql"
        new_restore = "src/ameesh/rollback/0847_restore.sql"
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a", "restore": old_restore}
        frozen = self.member(old_sql, sql, {
            POLICY: _policy({old_sql: declaration}),
            old_restore: "-- restore 848\n"})
        files = dict(self.base_files)
        files.update({new_sql: new_sql_text, new_restore: "-- restore 847\n",
                      POLICY: _policy({old_sql: dict(declaration,
                                                      restore=new_restore)})})
        sha = self.train(files, [_member(1, frozen)], [(1, 848, 847)],
                         [(old_sql, new_sql, 1),
                          (old_restore, new_restore, 1)])
        calls = []
        report = self.inventory([new_sql], sha,
                                lambda *args: calls.append(args) or True)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(calls, [(42, 1, "a")])
        self.assertEqual(report["files"][0]["renumbered_from"], old_sql)
        refused = self.inventory([new_sql], sha, lambda *args: False)
        self.assertFalse(refused["allowed"])
        self.assertIn("signed owner agreement", refused["files"][0]["reason"])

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

    def test_several_migrations_of_one_lot_are_authenticated(self):
        sql_a = "ALTER TABLE a DROP CONSTRAINT fk_a;\n"
        sql_b = "ALTER TABLE b DROP CONSTRAINT fk_b;\n"
        old_a, new_a = MIG + "/0848_a.sql", MIG + "/0847_a.sql"
        old_b, new_b = MIG + "/0849_b.sql", MIG + "/0848_b.sql"
        restore_a = "src/ameesh/rollback/0847_a_restore.sql"
        restore_b = "src/ameesh/rollback/0848_b_restore.sql"
        old_ra = "src/ameesh/rollback/0848_a_restore.sql"
        old_rb = "src/ameesh/rollback/0849_b_restore.sql"
        frozen_policy = _policy({
            old_a: _declaration(sql_a, 1, old_ra),
            old_b: _declaration(sql_b, 1, old_rb),
        })
        member_files = dict(self.base_files)
        member_files.update({old_a: sql_a, old_b: sql_b,
                             old_ra: "-- restore a\n", old_rb: "-- restore b\n",
                             POLICY: frozen_policy})
        frozen = self.commit(member_files, [self.base], "member multi")
        files = dict(self.base_files)
        files.update({
            new_a: sql_a, new_b: sql_b,
            restore_a: "-- restore a\n", restore_b: "-- restore b\n",
            POLICY: _policy({
                old_a: _declaration(sql_a, 1, restore_a),
                old_b: _declaration(sql_b, 1, restore_b),
            }),
        })
        sha = self.train(files, [_member(1, frozen)],
                         [(1, 848, 847), (1, 849, 848)],
                         [(old_a, new_a, 1), (old_b, new_b, 1),
                          (old_ra, restore_a, 1), (old_rb, restore_b, 1)])
        report = self.inventory([new_a, new_b], sha)
        self.assertTrue(report["allowed"], report)
        by_path = {row["path"]: row for row in report["files"]}
        self.assertEqual(by_path[new_a]["renumbered_from"], old_a)
        self.assertEqual(by_path[new_b]["renumbered_from"], old_b)

    def test_two_renumbered_members_are_traced_in_chain(self):
        sql_a = "ALTER TABLE a DROP CONSTRAINT fk_a;\n"
        sql_b = "ALTER TABLE b DROP CONSTRAINT fk_b;\n"
        old_a, new_a = MIG + "/0848_a.sql", MIG + "/0847_a.sql"
        old_b, new_b = MIG + "/0849_b.sql", MIG + "/0848_b.sql"
        restore_a = "src/ameesh/rollback/0847_restore.sql"
        restore_b = "src/ameesh/rollback/0848_restore.sql"
        old_ra = "src/ameesh/rollback/0848_restore.sql"
        old_rb = "src/ameesh/rollback/0849_restore.sql"
        frozen_a = self.member(old_a, sql_a, {
            POLICY: _policy({old_a: _declaration(sql_a, 1, old_ra)}),
            old_ra: "-- restore a\n"})
        frozen_b = self.member(old_b, sql_b, {
            POLICY: _policy({old_b: _declaration(sql_b, 2, old_rb)}),
            old_rb: "-- restore b\n"})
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
                         [(old_a, new_a, 1), (old_b, new_b, 2),
                          (old_ra, restore_a, 1), (old_rb, restore_b, 2)])
        report = self.inventory([new_a, new_b], sha)
        self.assertTrue(report["allowed"], report)
        by_path = {row["path"]: row for row in report["files"]}
        self.assertEqual(by_path[new_a]["renumbered_from"], old_a)
        self.assertEqual(by_path[new_b]["renumbered_from"], old_b)

    def _two_trains_reusing_old_path(self, same_destination):
        sql = "DROP TABLE legacy;\n"
        changed = "DROP TABLE legacy, other;\n"
        sql2 = sql if same_destination else "DROP TABLE other;\n"
        old_sql = MIG + "/0700_drop.sql"
        new_sql = MIG + "/0699_drop.sql"
        other_new = MIG + "/0698_drop.sql"
        declaration = {"checksum": _sha(sql), "lot": 1, "decision": 42,
                       "approval_option": "a"}
        declaration2 = {"checksum": _sha(sql2), "lot": 1, "decision": 42,
                        "approval_option": "a"}
        frozen1 = self.commit(dict(self.base_files, **{
            old_sql: sql,
            POLICY: _policy({old_sql: declaration}),
        }), [self.base], "member 1")
        tree1 = _write_tree(self.repo, dict(self.base_files, **{
            new_sql: sql,
            POLICY: _policy({new_sql: declaration}),
        }))
        train1 = _train_commit(
            self.repo, tree1, self.base, [_member(1, frozen1)],
            [(1, 700, 699)], [(old_sql, new_sql, 1)])
        frozen2 = self.commit(dict(self.base_files, **{old_sql: sql2}),
                              [self.base], "member 2")
        destination = new_sql if same_destination else other_new
        files2 = dict(self.base_files)
        files2.update({
            new_sql: sql2 if same_destination else sql,
            destination: sql2,
            POLICY: _policy({new_sql: declaration2 if same_destination
                             else declaration}),
        })
        tree2 = _write_tree(self.repo, files2)
        train2 = _train_commit(
            self.repo, tree2, train1, [_member(2, frozen2)],
            [(2, 700, 699 if same_destination else 698)],
            [(old_sql, destination, 2)])
        return train2, new_sql, changed

    def test_reused_old_path_in_older_train_keeps_current_proof(self):
        train2, new_sql, changed = self._two_trains_reusing_old_path(False)
        later_files = dict(self.base_files)
        later_files.update({
            new_sql: changed,
            POLICY: _policy({new_sql: {
                "checksum": _sha(changed), "lot": 1, "decision": 42,
                "approval_option": "a"}}),
        })
        checked = _commit_tree(self.repo, _write_tree(self.repo, later_files),
                               [train2], "changed SQL after path reuse")
        report = self.inventory([new_sql], checked, lambda *args: True)
        self.assertFalse(report["allowed"])
        self.assertIn("frozen declaration", report["files"][0]["reason"])

    def test_ambiguous_reused_old_path_to_same_destination_is_refused(self):
        train2, new_sql, _changed = self._two_trains_reusing_old_path(True)
        report = self.inventory([new_sql], train2, lambda *args: True)
        self.assertFalse(report["allowed"])
        self.assertIn("ambiguous renumbering trace",
                      report["files"][0]["reason"])


class DecisionCompatibilityTest(unittest.TestCase):
    """Historical owner decisions remain valid without path/checksum text.

    Real witnesses from the staging migrations in flight: #258601 (844/845)
    and #250472 (Nexlink 847/828) carry no migration checksum in their signed
    content; the legacy contract checks carrier lot, project, option and owner
    proof only.
    """

    WITNESSES = (
        (258601, "nexlink", 10667, "a",
         "Nexlink A8 #10497 (ticket manaty/nexlink#5108, comptes gérés par "
         "l'organisation et départ) : autoriser les migrations "
         "844_managed_accounts et 845_managed_realtime_revocation au staging "
         "puis en prod avec leur release ?",
         [{"key": "a", "label": "oui : staging puis prod avec leur release"},
          {"key": "b", "label": "staging seulement, prod redemandée"},
          {"key": "c", "label": "non"}]),
        (250472, "nexlink", 10137, "a",
         "Nexlink, migration 828_page_host_server_reenrol_repair (lot #10137, "
         "checksum 283be46f\u20261315, retour arrière "
         "supabase/rollback/828_restore.sql) : classer 828 comme 827 ?",
         [{"key": "a", "label": "classer 828 comme 827 (non additive, approuvée)"},
          {"key": "b", "label": "abandonner 828"}]),
    )

    def test_real_historical_decisions_without_checksum_are_accepted(self):
        from ameesh import decisions
        for identifier, project, lot, option, question, options in self.WITNESSES:
            view = {"state": "answered", "project": project, "lot": lot,
                    "question": question, "options": options,
                    "answer": {"option": option, "text": option}}
            verifier = sm.decision_verifier(object(), project)
            with mock.patch.object(decisions, "get", return_value=view), \
                 mock.patch.object(decisions, "require_current") as current, \
                 mock.patch.object(decisions, "verify_proof",
                                   return_value=(True, "verified")) as proof:
                self.assertTrue(verifier(identifier, lot, option))
                current.assert_called_once_with(mock.ANY, view, public_only=False)
                proof.assert_called_once_with(mock.ANY, view, public_only=False)
                self.assertFalse(verifier(identifier, lot + 1, option))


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
