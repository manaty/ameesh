# SPDX-License-Identifier: AGPL-3.0-only
"""#10946: la décision owner citée par une migration est liée à la somme signée.

Incident Nexlink 11fb : 856_slack_import_c6b (sha256 92989b94…) était couverte
par la déclaration du lot 10811 citant #261506, qui avait signé la version 861
(sha256 e8215aee…). La garde acceptait la décision sur le seul couple
lot/projet/option. Désormais, quand la décision signée cite des sommes SHA-256
(texte de la question, libellés d'options, texte de réponse ou champ
structuré), la somme exacte du fichier doit figurer parmi elles ; le refus cite
les deux sommes. Une décision historique sans somme garde son contrat.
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

SQL = "DROP TABLE legacy;\n"
RESTORE = "rollback/9001_restore.sql"
PATH = "src/ameesh/migrations/9001_drop.sql"


class DecisionChecksumBindingTests(unittest.TestCase):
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
                PATH: {"checksum": self.checksum, "lot": 10811,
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

    def view(self, *, question="Autoriser la migration ?", answer_text="a",
             options=None, extra_answer=None, extra_view=None):
        view = {
            "id": 42, "state": "answered", "project": "nexlink", "lot": 10811,
            "question": question,
            "options": options or [
                {"key": "a", "label": "oui"},
                {"key": "b", "label": "non"},
            ],
            "answer": {"option": "a", "text": answer_text},
        }
        if extra_answer:
            view["answer"].update(extra_answer)
        if extra_view:
            view.update(extra_view)
        return view

    def run_inventory(self, view):
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            return sm.inventory(sm.GitTree(str(self.repo), self.sha), [PATH],
                                signed_decision=verifier)

    def test_signed_question_checksum_matching_the_file_is_accepted(self):
        view = self.view(question=(
            "Nexlink C6b #10811 : autoriser 856_slack_import_c6b "
            "(sha256 %s, hub et contenu) ?" % self.checksum))
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)
        self.assertEqual(report["files"][0]["classification"], "destructive")

    def test_signed_question_checksum_mismatch_is_refused_with_both_sums(self):
        signed = hashlib.sha256(b"the 861 version signed by the owner").hexdigest()
        view = self.view(question=(
            "Nexlink C6b #10811 : autoriser 861_slack_import_c6b "
            "(sha256 %s, hub et contenu) ?" % signed))
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"])
        reason = report["files"][0]["reason"]
        self.assertIn("decision #42", reason)
        self.assertIn(self.checksum, reason)
        self.assertIn(signed, reason)
        # La vérification directe reste faussement valide (assertFalse) et
        # nomme les deux sommes.
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            verdict = verifier(42, 10811, "a", self.checksum)
            self.assertFalse(verdict)
            self.assertIn(self.checksum, verdict.reason)
            self.assertIn(signed, verdict.reason)
            # Sans somme fournie par l'appelant, le contrat historique tient.
            self.assertTrue(verifier(42, 10811, "a"))

    def test_signed_answer_text_and_structured_checksum_fields_bind_the_file(self):
        for label, view in (
            ("answer text", self.view(answer_text="a sha256 %s" % self.checksum)),
            ("answer field", self.view(extra_answer={"sha256": self.checksum})),
            ("view checksums", self.view(extra_view={"checksums": [self.checksum]})),
            ("option label", self.view(options=[
                {"key": "a", "label": "oui sha256 %s" % self.checksum}])),
        ):
            with self.subTest(label=label):
                report = self.run_inventory(view)
                self.assertTrue(report["allowed"], report)

    def test_any_matching_checksum_among_several_is_enough(self):
        other = hashlib.sha256(b"rollback file").hexdigest()
        view = self.view(question=(
            "Migration sha256 %s ; rollback sha256 %s" % (self.checksum, other)))
        self.assertTrue(self.run_inventory(view)["allowed"])
        wrong = self.view(question=(
            "Migration sha256 %s ; rollback sha256 %s" % (other, other)))
        self.assertFalse(self.run_inventory(wrong)["allowed"])

    def test_proof_metadata_is_not_read_as_a_signed_file_sum(self):
        # digest et signature_key sont des SHA-256 hexadécimaux, mais ils ne
        # sont pas le contenu signé : une décision sans somme doit rester
        # acceptée, comme les décisions historiques #258601 ou #250472.
        view = self.view(extra_answer={"proof": {
            "digest": "f" * 64, "signature_key": "e" * 64,
            "approval_id": 1660, "approver": "smichea"}})
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)

    def test_structured_checksum_field_is_signed_without_moving_old_digests(self):
        from ameesh import decisions
        plain = self.view(answer_text="a")
        structured = self.view(answer_text="a", extra_answer={"sha256": self.checksum})
        proof_meta = self.view(answer_text="a", extra_answer={"proof": {
            "digest": "f" * 64, "signature_key": "e" * 64}})
        self.assertNotEqual(
            decisions.answer_digest(plain, "a", "a", "human:smichea"),
            decisions.answer_digest(structured, "a", "a", "human:smichea"))
        self.assertEqual(
            decisions.answer_digest(plain, "a", "a", "human:smichea"),
            decisions.answer_digest(proof_meta, "a", "a", "human:smichea"))

    def test_historical_decision_without_any_checksum_keeps_legacy_contract(self):
        view = self.view(question=(
            "Nexlink A8 : autoriser les migrations 844_managed_accounts et "
            "845_managed_realtime_revocation au staging puis en prod ?"),
            options=[{"key": "a", "label": "oui : staging puis prod"},
                     {"key": "b", "label": "staging seulement"},
                     {"key": "c", "label": "non"}])
        self.assertTrue(self.run_inventory(view)["allowed"])

    def test_checksum_mismatch_refused_through_renumbered_carrier_decision(self):
        # Une déclaration renumérotée qui change de lot vers celui d'une
        # décision signée passe par le même liage de somme exacte.
        from ameesh import decisions
        from .test_10710_train_declarations import (
            POLICY, _commit_tree, _declaration, _member, _policy, _train_commit,
            _write_tree, _git)
        repo = Path(self.temp.name) / "renumbered"
        repo.mkdir()
        _git(str(repo), "init", "-q")
        _git(str(repo), "config", "user.name", "test")
        _git(str(repo), "config", "user.email", "test@localhost")
        base = _commit_tree(str(repo), _write_tree(str(repo), {"README.md": "base\n"}),
                            [], "base")
        old_sql = "-- 852 — alertes\nDROP TABLE public.legacy_alert_keys;\n"
        new_sql = "-- 851 — alertes\nDROP TABLE public.legacy_alert_keys;\n"
        old_path = "supabase/migrations/852_mesh_org_alert_keys.sql"
        new_path = "supabase/migrations/851_mesh_org_alert_keys.sql"
        old_restore = "supabase/rollback/852_restore.sql"
        new_restore = "supabase/rollback/851_restore.sql"
        frozen_entry = _declaration(old_sql, 10538, old_restore)
        frozen = _commit_tree(str(repo), _write_tree(str(repo), {
            "README.md": "base\n", old_path: old_sql, old_restore: "-- restore 852\n",
            POLICY: _policy({old_path: frozen_entry}),
        }), [base], "member 10538")
        train = _train_commit(
            str(repo), _write_tree(str(repo), {
                "README.md": "base\n", new_path: new_sql,
                new_restore: "-- restore 851\n",
                POLICY: _policy({new_path: _declaration(new_sql, 10538, new_restore)}),
            }), base, [_member(10538, frozen)], [(10538, 852, 851)],
            [(old_path, new_path, 10538), (old_restore, new_restore, 10538)])
        declaration = dict(_declaration(new_sql, 10905, new_restore),
                           decision=42, approval_option="a")
        head = _commit_tree(str(repo), _write_tree(str(repo), {
            "README.md": "base\n", new_path: new_sql,
            new_restore: "-- restore 851\n",
            POLICY: _policy({new_path: declaration}),
        }), [train], "declaration 10905")
        checksum = hashlib.sha256(new_sql.encode()).hexdigest()
        wrong = hashlib.sha256(b"other sql").hexdigest()
        verifier = sm.decision_verifier(object(), "p")
        for signed, allowed in ((checksum, True), (wrong, False)):
            view = {
                "id": 42, "state": "answered", "project": "p", "lot": 10905,
                "question": "Autoriser 851 (sha256 %s) ?" % signed,
                "options": [{"key": "a", "label": "oui"}],
                "answer": {"option": "a", "text": "a"},
            }
            with mock.patch.object(decisions, "get", return_value=view), \
                 mock.patch.object(decisions, "require_current"), \
                 mock.patch.object(decisions, "verify_proof",
                                   return_value=(True, "verified")):
                report = sm.inventory(sm.GitTree(str(repo), head), [new_path],
                                      signed_decision=verifier)
            if allowed:
                self.assertTrue(report["allowed"], report)
                self.assertEqual(report["files"][0]["renumbered_from"], old_path)
            else:
                self.assertFalse(report["allowed"])
                reason = report["files"][0]["reason"]
                self.assertIn("not authorized by signed owner decision 42", reason)
                self.assertIn(checksum, reason)
                self.assertIn(wrong, reason)


if __name__ == "__main__":
    unittest.main()
