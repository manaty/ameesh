# SPDX-License-Identifier: AGPL-3.0-only
"""#10825 : le report des verdicts fusionne `.ameesh/staging-migrations.json`
clé par clé (#10651) comme toutes les autres portes.

Témoin : la tête relue R et la tête gelée F ne diffèrent que par les métadonnées
(decision/approval_option, #10702) de ce fichier, et la cible modifie les mêmes
clés de déclaration. Git seul voit un conflit en fin de fichier et refuse le
report ; l'union clé par clé rend la fusion propre et les avis sont reportés.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from ameesh import registry, staging_union, verdict_carry, work

from .support import PgTestCase
from . import test_2442_verdict_carry as bench
from .test_2442_verdict_carry import _git

POLICY = ".ameesh/staging-migrations.json"
SCHEMA = "ameesh-staging-migrations/1"
SQL0 = "supabase/migrations/849_base.sql"
SQL_LOT = "supabase/migrations/850_lot.sql"
SQL_TARGET = "supabase/migrations/851_target.sql"
SQL_TEXT = "CREATE TRIGGER t AFTER UPDATE ON x FOR EACH ROW EXECUTE FUNCTION f();\n"

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
           GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)


def _entry(lot, checksum="a" * 64, **extra):
    entry = {"checksum": checksum, "lot": lot,
             "restore": "supabase/rollback/%d_restore.sql" % lot}
    entry.update(extra)
    return entry


def _text(declarations):
    return (json.dumps({"schema": SCHEMA, "declarations": declarations},
                       indent=2, ensure_ascii=False) + "\n")


def _repo_git(root, *args):
    return subprocess.run(["git", "-C", root, *args], check=True, env=ENV,
                          capture_output=True, text=True).stdout.strip()


def _put(root, path, text):
    full = os.path.join(root, path)
    os.makedirs(os.path.dirname(full) or root, exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


def _commit(root, files, message, parent=None):
    if parent:
        _repo_git(root, "switch", "-q", "--detach", parent)
    for path, text in files.items():
        _put(root, path, text)
    _repo_git(root, "add", "-A")
    _repo_git(root, "commit", "-q", "-m", message)
    return _repo_git(root, "rev-parse", "HEAD")


class TrialMergeTest(unittest.TestCase):
    """La tête relue R, la tête gelée F, la cible T ; déclarations en conflit."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10825-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root)
        _repo_git(self.root, "init", "-q", "-b", "main")
        base_policy = _text({SQL0: _entry(1)})
        self.base = _commit(self.root, {
            "shared.txt": "one\ntwo\nthree\n",
            POLICY: base_policy}, "base")
        _repo_git(self.root, "switch", "-q", "-c", "lot/9-x", self.base)
        self.reviewed = _commit(self.root, {
            SQL_LOT: SQL_TEXT,
            "lot.txt": "lot\n",
            POLICY: _text({
                SQL0: _entry(1),
                SQL_LOT: _entry(10825, decision=100, approval_option="a"),
            })}, "reviewed declaration")
        self.frozen = _commit(self.root, {
            POLICY: _text({
                SQL0: _entry(1),
                SQL_LOT: _entry(10825, decision=200, approval_option="a"),
            })}, "declarative fields only")
        _repo_git(self.root, "switch", "-q", "main")
        self.tip = _commit(self.root, {
            "shared.txt": "one\nMAIN\nthree\n",
            "other.txt": "other\n",
            POLICY: _text({
                SQL0: _entry(1),
                SQL_TARGET: _entry(850),
            })}, "target declaration")

    def _policy(self, tree):
        return json.loads(_repo_git(self.root, "show",
                                    "%s:%s" % (tree, POLICY)))

    def test_git_alone_conflicts_on_the_declarations_file(self):
        for head in (self.reviewed, self.frozen):
            proc = subprocess.run(
                ["git", "-C", self.root, "merge-tree", "--write-tree", "--no-messages",
                 self.tip, head], env=ENV, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_merged_tree_applies_the_key_union(self):
        tree = verdict_carry.merged_tree(self.root, self.tip, self.reviewed)
        self.assertIsNotNone(tree)
        expected = staging_union.merge_tree(self.root, self.tip, self.reviewed)
        self.assertEqual(tree, expected["tree"])
        data = self._policy(tree)
        self.assertEqual(sorted(data["declarations"]), sorted([SQL0, SQL_LOT, SQL_TARGET]))
        self.assertEqual(data["declarations"][SQL_LOT],
                         _entry(10825, decision=100, approval_option="a"))
        self.assertEqual(data["declarations"][SQL_TARGET], _entry(850))
        frozen_tree = verdict_carry.merged_tree(self.root, self.tip, self.frozen)
        self.assertIsNotNone(frozen_tree)
        self.assertNotEqual(tree, frozen_tree)
        expected_frozen = staging_union.merge_tree(self.root, self.tip, self.frozen)
        self.assertEqual(frozen_tree, expected_frozen["tree"])
        self.assertEqual(self._policy(frozen_tree)["declarations"][SQL_LOT],
                         _entry(10825, decision=200, approval_option="a"))

    def test_conflict_hunks_use_the_same_union(self):
        other = _commit(self.root, {
            "shared.txt": "one\nLOT\nthree\n",
            POLICY: _text({
                SQL0: _entry(1),
                SQL_LOT: _entry(10825, decision=100, approval_option="a"),
            })}, "lot conflict", parent=self.base)
        self.assertIsNone(verdict_carry.merged_tree(self.root, self.tip, other))
        # Seul shared.txt garde un conflit ; la déclaration est résolue par l'union.
        self.assertEqual(verdict_carry.conflict_hunks(self.root, self.tip, other), 1)

    def test_declarative_delta_is_adapted_over_the_union(self):
        ok, why = verdict_carry.realigned(self.root, self.reviewed, self.frozen, self.tip)
        self.assertFalse(ok)
        self.assertIn("merge results differ", why)
        ok, why, adaptation = verdict_carry._carriable(
            self.root, self.reviewed, self.frozen, self.tip)
        self.assertTrue(ok, why)
        self.assertTrue(adaptation)
        self.assertIn("1 declarative declaration change(s)", why)


class UnionCarryTest(PgTestCase):
    """Bout en bout : les avis favorables suivent le gel déclaratif malgré le
    conflit de déclarations avec la cible."""

    carry = bench.CarryTest.carry
    freeze = bench.CarryTest.freeze
    gate = bench.CarryTest.gate
    on = bench.CarryTest.on
    verdict = bench.CarryTest.verdict
    notes = bench.CarryTest.notes

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        for name, harness in (("author", "deepseek"), ("rev1", "claude"),
                              ("rev2", "codex")):
            registry.upsert(cls.db, name, harness=harness, host="pc")

    def setUp(self) -> None:
        bench.CarryTest.setUp(self)
        root = self.repo.root
        _git(root, "switch", "-q", "lot/9-x")
        _put(root, SQL_LOT, SQL_TEXT)
        _put(root, POLICY, _text({
            SQL0: _entry(1),
            SQL_LOT: _entry(10825, decision=100, approval_option="a"),
        }))
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "reviewed declaration")
        self.reviewed = _git(root, "rev-parse", "HEAD")
        work.milestone(self.db, self.lot, "frozen", sha=self.reviewed, actor="author")
        # La cible modifie les mêmes clés de déclaration (conflit git en fin de
        # fichier, union clé par clé propre).
        _git(root, "switch", "-q", "main")
        _put(root, POLICY, _text({SQL0: _entry(1), SQL_TARGET: _entry(850)}))
        _commit(root, {}, "target declaration")
        _git(root, "switch", "-q", "lot/9-x")

    def frozen_with(self, **fields):
        policy = _text({
            SQL0: _entry(1),
            SQL_LOT: _entry(10825, **fields),
        })
        _put(self.repo.root, POLICY, policy)
        _git(self.repo.root, "add", "-A")
        _git(self.repo.root, "commit", "-q", "-m", "declarative fields")
        return _git(self.repo.root, "rev-parse", "HEAD")

    def test_ok_verdicts_follow_declarative_fields_over_the_union(self):
        self.verdict("rev1", self.reviewed)
        self.verdict("rev2", self.reviewed)
        frozen = self.frozen_with(decision=200, approval_option="a")
        self.freeze(frozen)
        result = self.carry()
        self.assertEqual(result["result"], "carried", result)
        self.assertIn("declarative declaration change(s)",
                      result["adaptations"][self.reviewed])
        carried = self.on(frozen)
        self.assertEqual(sorted(m["actor"] for m in carried), ["rev1", "rev2"])
        self.assertTrue(self.gate(frozen)["ok"])


if __name__ == "__main__":
    unittest.main()
