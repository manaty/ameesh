# SPDX-License-Identifier: AGPL-3.0-only
"""#10967: garde de migrations staging, décision owner ouverte sur un autre lot.

Une décision owner rattachée au lot d'attestation (et non au lot déclaré
porteur de la migration) couvre la migration lorsque, et seulement lorsque :
(a) la signature owner est vérifiée ;
(b) l'option retenue porte la somme SHA-256 exacte du fichier dans un champ
    structuré approuvé explicite (`approved_sha256`, `approved_checksums`,
    `authorized_...`, #10946) ;
(c) la décision appartient au même projet que la migration.
Le refus nomme les deux lots et les deux sommes ; le cas « même lot » reste
inchangé, y compris les voies héritées.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import staging_migrations as sm

SQL = "DROP TABLE public.legacy_856;\n"
RESTORE = "rollback/856_restore.sql"
PATH = "supabase/migrations/856_slack_import_c6b.sql"
DECLARED_LOT = 10811
DECISION_LOT = 10945
NEW_TS = sm.LEGACY_TEXT_BINDING_CUTOFF_TS + 60.0
LEGACY_TS = sm.LEGACY_TEXT_BINDING_CUTOFF_TS - 60.0


class OtherLotDecisionGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        self.checksum = hashlib.sha256(SQL.encode()).hexdigest()
        self.put(PATH, SQL)
        self.put(RESTORE, "-- reviewed restore\n")
        self.put(sm.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1",
            "declarations": {
                PATH: {"checksum": self.checksum, "lot": DECLARED_LOT,
                       "decision": 42, "approval_option": "a",
                       "restore": RESTORE},
            },
        }))
        self.sha = self.commit()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args],
            stderr=subprocess.STDOUT).decode().strip()

    def put(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def options(self, approved=None, *, field="approved_sha256", selected="a"):
        options = [{"key": "a", "label": "oui"},
                   {"key": "b", "label": "non"}]
        if approved is not None:
            for option in options:
                if option["key"] == selected:
                    option[field] = approved
        return options

    def view(self, *, lot=DECISION_LOT, project="nexlink", option="a",
             created_ts=NEW_TS, question="Autoriser la migration ?",
             answer_text="a", options=None):
        return {
            "id": 42, "state": "answered", "project": project, "lot": lot,
            "question": question, "created_ts": created_ts,
            "options": options if options is not None else self.options(),
            "answer": {"option": option, "text": answer_text},
        }

    def run_inventory(self, view):
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            return sm.inventory(sm.GitTree(str(self.repo), self.sha), [PATH],
                                signed_decision=verifier)

    def run_verifier(self, view, checksum, *, frozen_checksum=None,
                     proof=(True, "verified"), current_error=None):
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        if checksum is None and frozen_checksum is None:
            call = lambda: verifier(42, DECLARED_LOT, "a")
        else:
            call = lambda: verifier(42, DECLARED_LOT, "a",
                                    checksum=checksum,
                                    frozen_checksum=frozen_checksum)
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current",
                               side_effect=current_error), \
             mock.patch.object(decisions, "verify_proof", return_value=proof):
            return call()

    def test_other_lot_with_exact_approved_sum_accepted(self):
        for field, value in (
            ("approved_sha256", self.checksum),
            ("approved_checksums", [self.checksum]),
            ("authorized_sha256", self.checksum.upper()),
        ):
            with self.subTest(field=field):
                view = self.view(options=self.options(value, field=field))
                report = self.run_inventory(view)
                self.assertTrue(report["allowed"], report)
                self.assertNotIn("warnings", report["files"][0])
                self.assertTrue(self.run_verifier(view, self.checksum))

    def test_other_lot_without_approved_checksums_refused(self):
        # Décision héritée sur un autre lot : sa somme textuelle exacte ne
        # suffit pas, le champ structuré approuvé est exigé hors du lot déclaré.
        legacy = self.view(
            created_ts=LEGACY_TS,
            question="Autoriser 856 (sha256 %s) ?" % self.checksum)
        verdict = self.run_verifier(legacy, self.checksum)
        self.assertFalse(verdict)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", verdict.reason)
        self.assertIn("signs no full sha256 checksum", verdict.reason)
        self.assertIn("explicit approved field", verdict.reason)
        self.assertIn("text cites sha256 " + self.checksum, verdict.reason)
        self.assertIn("not file sha256 " + self.checksum, verdict.reason)
        # Nouvelle décision sur un autre lot : la somme en texte libre ne
        # compte pas davantage.
        fresh = self.view(
            created_ts=NEW_TS,
            question="Autoriser 856 (sha256 %s) ?" % self.checksum,
            answer_text="oui, sha256 %s" % self.checksum)
        report = self.run_inventory(fresh)
        self.assertFalse(report["allowed"], report)
        reason = report["files"][0]["reason"]
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", reason)
        self.assertIn("signs no full sha256 checksum", reason)
        self.assertIn("explicit approved field", reason)
        self.assertIn(self.checksum, reason)
        # Même lot : la voie héritée reste acceptée avec avertissement.
        same_lot = self.view(
            lot=DECLARED_LOT, created_ts=LEGACY_TS,
            question="Autoriser 856 (sha256 %s) ?" % self.checksum)
        report = self.run_inventory(same_lot)
        self.assertTrue(report["allowed"], report)
        self.assertIn("décision héritée, liaison textuelle",
                      report["files"][0]["warnings"][0])

    def test_other_lot_with_different_approved_sum_refused_naming_both(self):
        signed = hashlib.sha256(b"the 861 version signed by the owner").hexdigest()
        view = self.view(options=self.options(signed))
        verdict = self.run_verifier(view, self.checksum)
        self.assertFalse(verdict)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", verdict.reason)
        self.assertIn("signs sha256 " + signed, verdict.reason)
        self.assertIn("not file sha256 " + self.checksum, verdict.reason)
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"], report)
        reason = report["files"][0]["reason"]
        self.assertIn("lot 10945", reason)
        self.assertIn("carrier lot 10811", reason)
        self.assertIn(signed, reason)
        self.assertIn(self.checksum, reason)

    def test_other_lot_other_project_refused(self):
        view = self.view(project="another",
                         options=self.options(self.checksum))
        verdict = self.run_verifier(view, self.checksum)
        self.assertFalse(verdict)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", verdict.reason)
        self.assertIn(self.checksum, verdict.reason)
        self.assertIn("another", verdict.reason)
        self.assertIn("nexlink", verdict.reason)
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"], report)
        reason = report["files"][0]["reason"]
        self.assertIn("lot 10945", reason)
        self.assertIn("carrier lot 10811", reason)
        self.assertIn(self.checksum, reason)
        # Même lot, autre projet : comportement inchangé (refus simple).
        same_lot = self.view(lot=DECLARED_LOT, project="another",
                             options=self.options(self.checksum))
        self.assertFalse(self.run_verifier(same_lot, self.checksum))

    def test_other_lot_requires_verified_owner_signature(self):
        view = self.view(options=self.options(self.checksum))
        refused = self.run_verifier(view, self.checksum,
                                    proof=(False, "unsigned answer"))
        self.assertFalse(refused)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", refused.reason)
        self.assertIn("signs sha256 " + self.checksum, refused.reason)
        self.assertIn("not verified", refused.reason)
        self.assertIn("unsigned answer", refused.reason)
        from ameesh import decisions
        superseded = self.run_verifier(
            view, self.checksum,
            current_error=decisions.DecisionError("superseded"))
        self.assertFalse(superseded)
        self.assertIn("lot 10945", superseded.reason)
        self.assertIn("carrier lot 10811", superseded.reason)
        self.assertIn(self.checksum, superseded.reason)
        self.assertIn("superseded", superseded.reason)

    def test_other_lot_invalid_approved_field_refused(self):
        view = self.view(options=self.options(
            [self.checksum, self.checksum[:63]], field="approved_checksums"))
        verdict = self.run_verifier(view, self.checksum)
        self.assertFalse(verdict)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", verdict.reason)
        self.assertIn("invalid approved sha256 field", verdict.reason)
        self.assertIn(self.checksum, verdict.reason)

    def test_other_lot_multiple_approved_sums_membership(self):
        other = hashlib.sha256(b"another approved migration").hexdigest()
        view = self.view(options=self.options(
            [self.checksum, other], field="approved_checksums"))
        self.assertTrue(self.run_verifier(view, self.checksum))
        self.assertTrue(self.run_verifier(view, other))
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)
        missing = hashlib.sha256(b"third migration").hexdigest()
        refused = self.run_verifier(view, missing)
        self.assertFalse(refused)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", refused.reason)
        self.assertIn("signs sha256 sums (" + ", ".join(
            sorted((self.checksum, other))), refused.reason)
        self.assertIn("none matching file sha256 " + missing, refused.reason)

    def test_other_lot_frozen_carrier_sum_accepted_for_renumbering(self):
        frozen = hashlib.sha256(b"old 856 sql").hexdigest()
        view = self.view(options=self.options(frozen))
        self.assertTrue(self.run_verifier(
            view, self.checksum, frozen_checksum=frozen))
        refused = self.run_verifier(
            view, hashlib.sha256(b"other current sql").hexdigest(),
            frozen_checksum=self.checksum)
        self.assertFalse(refused)
        self.assertIn("lot 10945", refused.reason)
        self.assertIn("carrier lot 10811", refused.reason)
        self.assertIn(frozen, refused.reason)
        self.assertIn(self.checksum, refused.reason)

    def test_other_lot_without_file_checksum_refused(self):
        view = self.view(options=self.options(self.checksum))
        verdict = self.run_verifier(view, None)
        self.assertFalse(verdict)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", verdict.reason)
        self.assertIn("exact file sha256 required", verdict.reason)
        self.assertIn(self.checksum, verdict.reason)

    def test_other_lot_option_or_state_mismatch_refused(self):
        view = self.view(
            option="b", answer_text="b",
            question="Autoriser 856 (sha256 %s) ?" % self.checksum,
            options=self.options(self.checksum, selected="b"))
        refused = self.run_verifier(view, self.checksum)
        self.assertFalse(refused)
        self.assertIn("decision #42 is attached to lot 10945, "
                      "not carrier lot 10811", refused.reason)
        self.assertIn("does not select option a", refused.reason)
        self.assertIn(self.checksum, refused.reason)
        pending = self.view(options=self.options(self.checksum))
        pending["state"] = "pending"
        refused = self.run_verifier(pending, self.checksum)
        self.assertFalse(refused)
        self.assertIn("is not answered", refused.reason)
        self.assertIn("lot 10945", refused.reason)
        self.assertIn("carrier lot 10811", refused.reason)
        self.assertIn(self.checksum, refused.reason)

    def test_other_lot_unanswered_decision_names_unanswered_cause(self):
        # #11036: the pending decision's option already carries
        # approved_sha256; the refusal must name the unanswered decision and
        # the lot attachment, not claim no approved field is signed yet.
        pending = self.view(options=self.options(self.checksum))
        pending["state"] = "pending"
        pending["answer"] = None
        self.assertEqual(pending["options"][0]["approved_sha256"],
                         self.checksum)
        verdict = self.run_verifier(pending, self.checksum)
        self.assertFalse(verdict)
        report = self.run_inventory(pending)
        self.assertFalse(report["allowed"], report)
        for reason in (verdict.reason, report["files"][0]["reason"]):
            self.assertIn("decision #42 is attached to lot 10945, "
                          "not carrier lot 10811", reason)
            self.assertIn("decision is not answered", reason)
            self.assertIn("file sha256 " + self.checksum, reason)
            self.assertNotIn("signs no full sha256 checksum", reason)
            self.assertNotIn("explicit approved field", reason)


if __name__ == "__main__":
    unittest.main()
