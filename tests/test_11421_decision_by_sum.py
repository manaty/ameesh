"""#11421 (manaty/ameesh#8435): under `sign_at_freeze`, the staging gate finds
the carrier lot's signed decision from the file's logical name and sum; the
frozen declaration names no decision. One case on each side of each bound."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import decisions, staging_migrations as sm

DESTRUCTIVE = "DROP TABLE public.legacy;\n"
ADDITIVE = "CREATE TABLE public.fresh (id uuid PRIMARY KEY);\n"
OTHER = "DROP TABLE public.other;\n"
PATH = "supabase/migrations/901_drop_legacy.sql"
LOGICAL = "supabase/migrations/drop_legacy.sql"
LOT = 11421
SUM = hashlib.sha256(DESTRUCTIVE.encode()).hexdigest()
ADD_SUM = hashlib.sha256(ADDITIVE.encode()).hexdigest()


class _Repo:
    def __init__(self, test):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        test.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        self.put("supabase/migrations/900_base.sql",
                 "CREATE TABLE public.legacy (id int);\nCREATE TABLE public.other (id int);\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.path), *args], text=True).strip()

    def put(self, path, text):
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "frozen", "--allow-empty")
        return self.git("rev-parse", "HEAD")


class GateFindsDecisionTests(unittest.TestCase):
    def setUp(self):
        self.repo = _Repo(self)

    def gate(self, candidates=(), excluded=(), *, files=None, declaration=None,
             sign_at_freeze=True, declare=True):
        files = {PATH: DESTRUCTIVE} if files is None else files
        declarations = {}
        for path, sql in files.items():
            if not declare:
                continue
            entry = {"checksum": hashlib.sha256(sql.encode()).hexdigest(), "lot": LOT}
            entry.update(declaration or {})
            declarations[path] = entry
        policy = {"schema": "ameesh-staging-migrations/1", "declarations": declarations}
        if sign_at_freeze:
            policy["sign_at_freeze"] = True
        for path, sql in files.items():
            self.repo.put(path, sql)
        self.repo.put(sm.POLICY_PATH, json.dumps(policy))
        sha = self.repo.commit()
        asked = []

        def find(lot):
            asked.append(lot)
            return list(candidates), list(excluded)

        report = sm.inventory(sm.GitTree(str(self.repo.path), sha), list(files),
                              signed_decision=lambda *a, **k: False,
                              find_candidates=find)
        self.asked = asked
        return report["files"][0] if len(files) == 1 else report["files"]

    def test_one_signed_decision_is_found_and_logged(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})])
        self.assertTrue(row["allowed"], row)
        self.assertEqual(row["decision"], {"id": 7, "option": "a", "sums": {LOGICAL: SUM}})
        self.assertEqual(self.asked, [LOT])

    def test_no_decision_of_the_carrier_lot_is_refused(self):
        # A decision of another lot is never a candidate (finder reads the lot).
        row = self.gate([], [(8, "attached to lot 999")])
        self.assertFalse(row["allowed"])
        self.assertIn("no signed decision of the carrier lot", row["reason"])
        self.assertIn("#8 attached to lot 999", row["reason"])

    def test_sum_changed_by_one_byte_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})],
                        files={PATH: DESTRUCTIVE.replace(";", " ;")})
        self.assertFalse(row["allowed"])
        self.assertIn("#7 signs %s=%s" % (LOGICAL, SUM), row["reason"])

    def test_renumbered_by_composition_same_sum_is_found(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})],
                        files={"supabase/migrations/950_drop_legacy.sql": DESTRUCTIVE})
        self.assertTrue(row["allowed"], row)

    def test_other_logical_name_same_sum_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})],
                        files={"supabase/migrations/950_drop_legacy_v2.sql": DESTRUCTIVE})
        self.assertFalse(row["allowed"])

    def test_two_decisions_are_refused_citing_both(self):
        row = self.gate([(7, "a", {LOGICAL: SUM}), (9, "a", {LOGICAL: SUM})])
        self.assertFalse(row["allowed"])
        self.assertIn("2 signed decisions", row["reason"])
        self.assertIn("#7", row["reason"])
        self.assertIn("#9", row["reason"])

    def test_decision_with_a_file_absent_from_the_tree_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: SUM, "supabase/migrations/drop_other.sql":
                                   hashlib.sha256(OTHER.encode()).hexdigest()})])
        self.assertFalse(row["allowed"])
        self.assertIn("stale signature", row["reason"])

    def test_decision_covering_two_files_of_the_tree_is_found(self):
        other = hashlib.sha256(OTHER.encode()).hexdigest()
        sums = {LOGICAL: SUM, "supabase/migrations/drop_other.sql": other}
        rows = self.gate([(7, "a", sums)], files={
            PATH: DESTRUCTIVE, "supabase/migrations/902_drop_other.sql": OTHER})
        self.assertTrue(all(row["allowed"] for row in rows), rows)
        self.assertEqual({row["decision"]["id"] for row in rows}, {7})

    def test_contradicting_declared_decision_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})], declaration={"decision": 6})
        self.assertFalse(row["allowed"])
        self.assertIn("declaration names decision 6", row["reason"])

    def test_declared_decision_equal_to_the_found_one_passes(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})],
                        declaration={"decision": 7, "approval_option": "a"})
        self.assertTrue(row["allowed"], row)

    def test_contradicting_declared_option_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})], declaration={"approval_option": "b"})
        self.assertFalse(row["allowed"])

    def test_project_without_setting_keeps_the_declared_decision(self):
        row = self.gate([(7, "a", {LOGICAL: SUM})], sign_at_freeze=False)
        self.assertFalse(row["allowed"])
        self.assertIn("signed owner agreement attached to carrier lot required",
                      row["reason"])
        self.assertEqual(self.asked, [])

    def test_additive_migration_requires_a_signed_decision(self):
        # B (mty-amh-impl-11): the additive early return must not skip the
        # sum check under sign_at_freeze.
        row = self.gate([], files={PATH: ADDITIVE})
        self.assertFalse(row["allowed"])
        self.assertIn("no signed decision of the carrier lot", row["reason"])
        self.assertEqual(self.asked, [LOT])

    def test_additive_migration_with_signed_decision_is_found(self):
        row = self.gate([(7, "a", {LOGICAL: ADD_SUM})], files={PATH: ADDITIVE})
        self.assertTrue(row["allowed"], row)
        self.assertEqual(row["decision"], {"id": 7, "option": "a",
                                           "sums": {LOGICAL: ADD_SUM}})

    def test_additive_migration_modified_after_signature_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: ADD_SUM})],
                        files={PATH: ADDITIVE.replace(";", " ;")})
        self.assertFalse(row["allowed"])
        self.assertIn("no signed decision of the carrier lot", row["reason"])
        self.assertIn("#7 signs %s=%s" % (LOGICAL, ADD_SUM), row["reason"])

    def test_additive_migration_without_declaration_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: ADD_SUM})], files={PATH: ADDITIVE},
                        declare=False)
        self.assertFalse(row["allowed"])
        self.assertIn("missing declaration for this checksum", row["reason"])
        self.assertEqual(self.asked, [])

    def test_additive_decision_with_absent_file_is_refused(self):
        row = self.gate([(7, "a", {LOGICAL: ADD_SUM,
                                   "supabase/migrations/drop_other.sql": SUM})],
                        files={PATH: ADDITIVE})
        self.assertFalse(row["allowed"])
        self.assertIn("stale signature", row["reason"])


def _view(identifier, *, lot=LOT, state="answered", selected="a", sums=None,
          needs_signature=True, project="demo"):
    sums = {LOGICAL: SUM} if sums is None else sums
    return {"id": identifier, "lot": lot, "state": state, "project": project,
            "needs_signature": needs_signature,
            "options": [{"key": "a", "label": "granted", "approved_sha256": sums},
                        {"key": "b", "label": "refused"}],
            "answer": {"option": selected} if state == "answered" else None}


class FinderTests(unittest.TestCase):
    def find(self, *views, current=None, proven=True):
        store = types.SimpleNamespace(decisions=types.SimpleNamespace(
            for_work_item=lambda lot: list(views)))

        def require_current(db, view, public_only=False):
            if current is not None and view["id"] in current:
                raise decisions.DecisionError("decision #%d superseded by decision #99"
                                              % view["id"])
        with mock.patch("ameesh.storage.of", return_value=store), \
                mock.patch.object(decisions, "view_of", side_effect=lambda row: row), \
                mock.patch.object(decisions, "require_current", side_effect=require_current), \
                mock.patch.object(decisions, "verify_proof",
                                  return_value=(proven, None if proven else "bad")):
            return sm.decision_finder(object(), "demo")(LOT)

    def test_signed_current_decision_is_a_candidate(self):
        self.assertEqual(self.find(_view(7)), ([(7, "a", {LOGICAL: SUM})], []))

    def test_superseded_decision_is_excluded(self):
        candidates, excluded = self.find(_view(7), current={7})
        self.assertEqual(candidates, [])
        self.assertIn("superseded", excluded[0][1])

    def test_refusal_option_is_excluded(self):
        candidates, excluded = self.find(_view(7, selected="b"))
        self.assertEqual(candidates, [])
        self.assertIn("signs no sums", excluded[0][1])

    def test_pending_unsigned_or_unproven_decisions_are_excluded(self):
        self.assertEqual(self.find(_view(7, state="pending"))[0], [])
        self.assertEqual(self.find(_view(7, needs_signature=False))[0], [])
        self.assertEqual(self.find(_view(7), proven=False)[0], [])

    def test_other_lot_or_project_is_excluded(self):
        self.assertEqual(self.find(_view(7, lot=LOT + 1))[0], [])
        self.assertEqual(self.find(_view(7, project="other"))[0], [])

    def test_list_form_or_invalid_map_is_not_a_staging_signature(self):
        listed = _view(7)
        listed["options"][0]["approved_sha256"] = [SUM]
        self.assertEqual(self.find(listed), ([], []))
        self.assertEqual(self.find(_view(7, sums={LOGICAL: SUM[:-1]})), ([], []))
        self.assertEqual(self.find(_view(7, sums={"../x.sql": SUM})), ([], []))


if __name__ == "__main__":
    unittest.main()
