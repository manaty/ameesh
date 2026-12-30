"""#11463 (manaty/ameesh#8453): under `sign_at_freeze`, a migration proven
additive (§11 bis) of a carrier lot covered by a signed programme/1 needs no
decision of its own; everything the owner keeps is still refused. One case
on each side of each bound."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import unittest
from unittest import mock

from ameesh import programme, staging_migrations as sm

from tests import test_11421_decision_by_sum as base

_Repo, LOT = base._Repo, base.LOT

PATH = "supabase/migrations/901_fresh.sql"
RESTORE = "supabase/rollbacks/901_fresh_restore.sql"
ADDITIVE = "CREATE TABLE public.fresh (id uuid PRIMARY KEY);\n"
DESTRUCTIVE = "DROP TABLE public.legacy;\n"
RELAXATION = "ALTER TABLE public.legacy ALTER COLUMN id SET NOT NULL;\n"


class _Cover:
    def __init__(self, covered, reason="covered by programme/1 demo (decision #42)"):
        self.covered, self.reason, self.decision = covered, reason, 42 if covered else None

    def __bool__(self):
        return self.covered


class GateAcceptsCoveredAdditiveTests(unittest.TestCase):
    def setUp(self):
        self.repo = _Repo(self)

    def gate(self, cover=True, *, sql=ADDITIVE, declaration=None, restore="DROP TABLE public.fresh;\n",
             candidates=(), sign_at_freeze=True, raises=None):
        entry = {"checksum": hashlib.sha256(sql.encode()).hexdigest(), "lot": LOT,
                 "rejects_previous_writes": False}
        if restore is not None:
            entry["restore"] = RESTORE
            self.repo.put(RESTORE, restore)
        entry.update(declaration or {})
        policy = {"schema": "ameesh-staging-migrations/1", "declarations": {PATH: entry}}
        if sign_at_freeze:
            policy["sign_at_freeze"] = True
        self.repo.put(PATH, sql)
        self.repo.put(sm.POLICY_PATH, json.dumps(policy))
        sha = self.repo.commit()
        self.covers, self.searched = [], []

        def covers(lot):
            self.covers.append(lot)
            if raises:
                raise raises
            return cover if isinstance(cover, _Cover) else _Cover(cover)

        def find(lot):
            self.searched.append(lot)
            return list(candidates), []

        report = sm.inventory(sm.GitTree(str(self.repo.path), sha), [PATH],
                              signed_decision=lambda *a, **k: False,
                              find_candidates=find, programme_covers=covers)
        return report["files"][0]

    def test_covered_additive_passes_without_decision(self):
        row = self.gate()
        self.assertTrue(row["allowed"], row)
        self.assertEqual(row["programme"]["decision"], 42)
        self.assertEqual(self.covers, [LOT])
        self.assertEqual(self.searched, [])

    def test_uncovered_additive_still_needs_its_decision(self):
        row = self.gate(_Cover(False, "no valid signed programme for demo"))
        self.assertFalse(row["allowed"])
        self.assertIn("no signed decision of the carrier lot", row["reason"])
        self.assertIn("programme/1 not applicable: no valid signed programme for demo",
                      row["reason"])
        self.assertEqual(self.searched, [LOT])

    def test_uncovered_additive_with_its_decision_passes(self):
        add = hashlib.sha256(ADDITIVE.encode()).hexdigest()
        row = self.gate(False, candidates=[(7, "a", {"supabase/migrations/fresh.sql": add})])
        self.assertTrue(row["allowed"], row)
        self.assertEqual(row["decision"]["id"], 7)
        self.assertNotIn("programme", row)

    def test_unreadable_coverage_is_not_covered(self):
        row = self.gate(raises=RuntimeError("store down"))
        self.assertFalse(row["allowed"])
        self.assertIn("coverage unreadable: store down", row["reason"])

    def test_rejects_previous_writes_true_is_not_covered(self):
        row = self.gate(declaration={"rejects_previous_writes": True})
        self.assertFalse(row["allowed"])
        self.assertEqual(self.covers, [])

    def test_rejects_previous_writes_omitted_is_not_covered(self):
        # B mty-amh-impl-11: the lot's contract asks for an explicit false.
        row = self.gate(declaration={"rejects_previous_writes": None})
        self.assertFalse(row["allowed"])
        self.assertEqual(self.covers, [])

    def test_missing_restore_is_not_covered(self):
        row = self.gate(restore=None)
        self.assertFalse(row["allowed"])
        self.assertIn("*_restore.sql required", row["reason"])
        self.assertEqual(self.covers, [])

    def test_empty_restore_is_not_covered(self):
        row = self.gate(restore="  \n")
        self.assertFalse(row["allowed"])
        self.assertEqual(self.covers, [])

    def test_destructive_migration_is_never_covered(self):
        row = self.gate(sql=DESTRUCTIVE)
        self.assertFalse(row["allowed"])
        self.assertEqual(self.covers, [])

    def test_reversible_only_migration_is_never_covered(self):
        row = self.gate(sql=RELAXATION)
        self.assertFalse(row["allowed"])
        self.assertEqual(self.covers, [])

    def test_modified_after_freeze_has_no_declaration(self):
        # The frozen declaration binds the sum: a changed file is undeclared.
        entry_sql = ADDITIVE
        row = self.gate(sql=ADDITIVE.replace(";", " ;"),
                        declaration={"checksum": hashlib.sha256(entry_sql.encode()).hexdigest()})
        self.assertFalse(row["allowed"])
        self.assertIn("missing declaration for this checksum", row["reason"])
        self.assertEqual(self.covers, [])

    def test_project_without_sign_at_freeze_is_unchanged(self):
        row = self.gate(sign_at_freeze=False)
        self.assertTrue(row["allowed"], row)
        self.assertEqual(self.covers, [])
        self.assertNotIn("programme", row)


class FrozenBindingTests(unittest.TestCase):
    """B mty-amh-impl-11: the gated file and its declaration are those of the
    lot's frozen head whose reviews were checked."""

    def setUp(self):
        self.repo = _Repo(self)

    def commit(self, sql, *, rejects=False, restore="DROP TABLE public.fresh;\n",
               lot=LOT, restore_path=RESTORE):
        entry = {"checksum": hashlib.sha256(sql.encode()).hexdigest(), "lot": lot,
                 "restore": restore_path}
        if rejects is not None:
            entry["rejects_previous_writes"] = rejects
        self.repo.put(restore_path, restore)
        self.repo.put(PATH, sql)
        self.repo.put(sm.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1", "sign_at_freeze": True,
            "declarations": {PATH: entry}}))
        return self.repo.commit()

    def gate(self, reviewed, gated, path=PATH):
        searched = []

        def covers(lot):
            return sm._ProgrammeVerdict(True, "covered", 42,
                                        sm._frozen_binding(str(self.repo.path), reviewed))

        def find(lot):
            searched.append(lot)
            return [], []

        report = sm.inventory(sm.GitTree(str(self.repo.path), gated), [path],
                              signed_decision=lambda *a, **k: False,
                              find_candidates=find, programme_covers=covers)
        return report["files"][0]

    def test_file_reviewed_at_frozen_head_passes(self):
        sha = self.commit(ADDITIVE)
        row = self.gate(sha, sha)
        self.assertTrue(row["allowed"], row)
        self.assertIn("reviewed at %s" % sha[:12], row["programme"]["reason"])

    def test_renumbered_same_file_passes(self):
        reviewed = self.commit(ADDITIVE)
        self.repo.git("mv", PATH, "supabase/migrations/950_fresh.sql")
        text = (self.repo.path / sm.POLICY_PATH).read_text().replace(PATH, "supabase/migrations/950_fresh.sql")
        self.repo.put(sm.POLICY_PATH, text)
        gated = self.repo.commit()
        report = sm.inventory(sm.GitTree(str(self.repo.path), gated), ["supabase/migrations/950_fresh.sql"],
                              signed_decision=lambda *a, **k: False,
                              find_candidates=lambda lot: ([], []),
                              programme_covers=lambda lot: sm._ProgrammeVerdict(
                                  True, "covered", 42, sm._frozen_binding(str(self.repo.path), reviewed)))
        self.assertTrue(report["files"][0]["allowed"], report)

    def test_file_changed_after_review_is_not_covered(self):
        reviewed = self.commit(ADDITIVE)
        gated = self.commit("CREATE TABLE public.fresh (id uuid PRIMARY KEY, x text);\n")
        row = self.gate(reviewed, gated)
        self.assertFalse(row["allowed"])
        self.assertIn("is not the file reviewed at the lot's frozen head", row["reason"])

    def test_declaration_changed_after_review_is_not_covered(self):
        reviewed = self.commit(ADDITIVE, rejects=None)
        gated = self.commit(ADDITIVE)
        row = self.gate(reviewed, gated)
        self.assertFalse(row["allowed"])
        self.assertIn("declaration differs from the one reviewed", row["reason"])

    def test_restore_modified_after_review_is_not_covered(self):
        reviewed = self.commit(ADDITIVE, restore="DROP TABLE public.fresh;\n")
        gated = self.commit(
            ADDITIVE, restore="DROP TABLE public.fresh; DROP TABLE public.legacy;\n")
        row = self.gate(reviewed, gated)
        self.assertFalse(row["allowed"])
        self.assertIn("restore file", row["reason"])

    def test_restore_reference_changed_after_review_is_not_covered(self):
        reviewed = self.commit(ADDITIVE)
        other = "supabase/rollbacks/901_other_restore.sql"
        gated = self.commit(ADDITIVE, restore="-- other restore\n",
                            restore_path=other)
        row = self.gate(reviewed, gated)
        self.assertFalse(row["allowed"])
        self.assertIn("declaration differs from the one reviewed", row["reason"])
        self.assertIn("restore reference differs", row["reason"])

    def test_frozen_declaration_lot_is_the_controlled_carrier_lot(self):
        reviewed = self.commit(ADDITIVE, lot=LOT + 1)
        gated = self.commit(ADDITIVE)
        row = self.gate(reviewed, gated)
        self.assertFalse(row["allowed"])
        self.assertIn("frozen carrier lot", row["reason"])

    def test_legitimate_renumbering_with_restore_passes(self):
        base = self.repo.commit()
        old_sql = "-- 901 fresh\n" + ADDITIVE
        old_restore = "-- 901 restore\nDROP TABLE public.fresh;\n"
        reviewed = self.commit(old_sql, restore=old_restore)
        new_path = "supabase/migrations/850_fresh.sql"
        new_restore = "supabase/rollbacks/850_fresh_restore.sql"
        new_sql = "-- 850 fresh\n" + ADDITIVE
        new_restore_text = "-- 850 restore\nDROP TABLE public.fresh;\n"
        (self.repo.path / PATH).unlink()
        (self.repo.path / RESTORE).unlink()
        self.repo.put(new_path, new_sql)
        self.repo.put(new_restore, new_restore_text)
        entry = {"checksum": hashlib.sha256(new_sql.encode()).hexdigest(),
                 "lot": LOT, "restore": new_restore,
                 "rejects_previous_writes": False}
        self.repo.put(sm.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1", "sign_at_freeze": True,
            "declarations": {new_path: entry}}))
        self.repo.git("add", "-A")
        tree = self.repo.git("write-tree")
        message = "\n".join([
            "Integration train",
            "",
            json.dumps({"source": "github.com/o/r", "target": "main",
                        "base": base, "nonce": "n",
                        "members": [[LOT, 1, "main", 1, reviewed,
                                     "github.com/o/r"]]}, sort_keys=True),
            "",
            "ameesh-migration: %d 901 850" % LOT,
            sm.trace_line(PATH, new_path, LOT),
            sm.trace_line(RESTORE, new_restore, LOT),
            "ameesh-work: %d" % LOT,
        ]) + "\n"
        env = dict(os.environ, GIT_AUTHOR_NAME="ameesh train",
                   GIT_AUTHOR_EMAIL="train@ameesh.invalid",
                   GIT_COMMITTER_NAME="ameesh train",
                   GIT_COMMITTER_EMAIL="train@ameesh.invalid")
        proc = subprocess.run(
            ["git", "-C", str(self.repo.path), "commit-tree", tree,
             "-p", base, "-p", reviewed],
            input=message, text=True, capture_output=True, check=True, env=env)
        gated = proc.stdout.strip()
        row = self.gate(reviewed, gated, new_path)
        self.assertTrue(row["allowed"], row)


class GateVerdictTests(unittest.TestCase):
    """`programme.gate_verdict`: coverage, project of the gate, reviews."""

    def verdict(self, cover, *, gate={"ok": True}, project="demo", item={"id": LOT},
                require_reviews=True):
        with mock.patch.object(programme.work, "get", return_value=item), \
                mock.patch.object(programme.work, "milestones", return_value=[]), \
                mock.patch.object(programme, "coverage", return_value=cover), \
                mock.patch("ameesh.freeze_gate.frozen_head", return_value="f" * 40), \
                mock.patch("ameesh.merge_queue.review_gate_for_item",
                           return_value=gate) as reviews:
            out = programme.gate_verdict(object(), object(), project, LOT, now=0.0,
                                         require_reviews=require_reviews)
        self.reviews = reviews
        return out

    COVERED = {"covered": True, "project": "demo", "programme": "p", "decision": 42,
               "feature": "f", "reason": "ok"}

    def test_covered_and_reviewed(self):
        out = self.verdict(self.COVERED)
        self.assertTrue(out["covered"], out)
        self.assertEqual(out["decision"], 42)
        self.assertIn("required reviews rendered", out["reason"])
        self.assertEqual(out["frozen"], "f" * 40)

    def test_reviews_missing_is_not_covered(self):
        out = self.verdict(self.COVERED, gate={"ok": False})
        self.assertFalse(out["covered"])
        self.assertIn("required reviews", out["reason"])

    def test_inconclusive_review_gate_is_not_covered(self):
        self.assertFalse(self.verdict(self.COVERED, gate=None)["covered"])

    def test_at_freeze_reviews_are_not_read(self):
        out = self.verdict(self.COVERED, gate={"ok": False}, require_reviews=False)
        self.assertTrue(out["covered"], out)
        self.reviews.assert_not_called()

    def test_other_project_is_not_covered(self):
        out = self.verdict(self.COVERED, project="other")
        self.assertFalse(out["covered"])
        self.assertIn("staging gate of other", out["reason"])

    def test_uncovered_lot(self):
        out = self.verdict({"covered": False, "reason": "no valid signed programme"})
        self.assertFalse(out["covered"])
        self.assertEqual(out["reason"], "no valid signed programme")

    def test_unknown_lot(self):
        self.assertFalse(self.verdict(self.COVERED, item=None)["covered"])


if __name__ == "__main__":
    unittest.main()
