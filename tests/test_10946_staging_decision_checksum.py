# SPDX-License-Identifier: AGPL-3.0-only
"""#10946: la décision owner citée est liée à la somme exacte par une preuve
structurée explicite.

Incident Nexlink 11fb : 856_slack_import_c6b (sha256 92989b94…) était couverte
par la déclaration du lot 10811 citant #261506, qui avait signé la version 861
(sha256 e8215aee…). La garde acceptait la décision sur le seul couple
lot/projet/option. Désormais, la décision citée doit porter la somme SHA-256
exacte du fichier dans un champ structuré explicitement approuvé
(`approved_checksums`, `approved_sha256`, `authorized_...`) de sa portée
signée approuvée : demande, option retenue ou réponse. Le texte libre
(question, libellé, texte de réponse) et les champs de somme génériques ne
sont pas une preuve : leur rôle est ambigu (« ne pas autoriser … H »,
« oui, sauf H », « hors H »). Une décision sans champ approuvé complet est
refusée, un champ approuvé invalide est refusé, des sommes approuvées
distinctes sont refusées comme ambiguës, et les champs d'une option rejetée
ne comptent pas. Une migration renumérotée prouvée accepte aussi la somme
gelée du lot porteur (ancien numéro) en plus de la somme courante.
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

    def test_explicit_approved_checksum_field_binds_the_file(self):
        cases = (
            ("request list", self.view(
                question="Migration 856 (sha256 %s) ?" % self.checksum,
                extra_view={"approved_checksums": [self.checksum]})),
            ("request singular", self.view(
                question="Migration 856 ?",
                extra_view={"approved_sha256": self.checksum})),
            ("authorized alias", self.view(
                question="Migration 856 ?",
                extra_view={"authorized_sha256": self.checksum})),
            ("answer field", self.view(
                extra_answer={"approved_sha256": self.checksum})),
            ("selected option field", self.view(
                options=[{"key": "a", "label": "oui",
                          "approved_checksums": [self.checksum]},
                         {"key": "b", "label": "non"}])),
        )
        for label, view in cases:
            with self.subTest(label=label):
                report = self.run_inventory(view)
                self.assertTrue(report["allowed"], report)
                self.assertEqual(report["files"][0]["classification"],
                                 "destructive")

    def test_free_text_checksum_is_not_a_proof(self):
        # Le texte libre ne lie pas sans ambiguïté la somme à l'accord :
        # autorisation affirmative, négation, exception, exclusion « hors »
        # et champ structuré générique sont tous refusés sans champ approuvé.
        cases = (
            ("affirmative question text", self.view(question=(
                "Nexlink C6b #10811 : autoriser 856_slack_import_c6b "
                "(sha256 %s, hub et contenu) ?" % self.checksum))),
            ("affirmative answer text", self.view(question=(
                "Autoriser la migration ?"),
                answer_text="oui, sha256 %s" % self.checksum)),
            ("affirmative option label", self.view(options=[
                {"key": "a", "label": "oui sha256 %s" % self.checksum},
                {"key": "b", "label": "non"}])),
            ("explicit exclusion hors", self.view(question=(
                "Autoriser les migrations hors SHA-256 %s ?" % self.checksum),
                answer_text="oui")),
            ("negated question", self.view(question=(
                "Ne pas autoriser la migration SHA-256 %s ?" % self.checksum),
                answer_text="oui")),
            ("exceptional answer", self.view(question=(
                "Autoriser la migration (sha256 %s) ?" % self.checksum),
                answer_text="oui, sauf %s" % self.checksum)),
            ("generic answer checksum", self.view(
                extra_answer={"sha256": self.checksum})),
            ("generic request checksums", self.view(
                extra_view={"checksums": [self.checksum]})),
        )
        for label, view in cases:
            with self.subTest(label=label):
                report = self.run_inventory(view)
                self.assertFalse(report["allowed"], report)
                reason = report["files"][0]["reason"]
                self.assertIn("decision #42", reason)
                self.assertIn("signs no full sha256 checksum", reason)
                self.assertIn("explicit approved field", reason)
                self.assertIn("free text is not proof", reason)
                self.assertIn(self.checksum, reason)

    def test_approved_checksum_mismatch_is_refused_with_both_sums(self):
        signed = hashlib.sha256(b"the 861 version signed by the owner").hexdigest()
        view = self.view(question="Migration 861 ?",
                         extra_view={"approved_checksums": [signed]})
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
            # Sans somme fournie par l'appelant, le canal de preuve à trois
            # arguments ne fait pas le liage au fichier.
            self.assertTrue(verifier(42, 10811, "a"))

    def test_several_distinct_approved_sums_are_refused_as_ambiguous(self):
        other = hashlib.sha256(b"alternative file").hexdigest()
        cases = (
            ("request", self.view(
                extra_view={"approved_checksums": [self.checksum, other]})),
            ("answer", self.view(
                extra_answer={"approved_checksums": [self.checksum, other]})),
            ("selected option", self.view(options=[
                {"key": "a", "label": "oui",
                 "approved_checksums": [self.checksum, other]},
                {"key": "b", "label": "non"}])),
        )
        for label, view in cases:
            with self.subTest(label=label):
                report = self.run_inventory(view)
                self.assertFalse(report["allowed"], report)
                reason = report["files"][0]["reason"]
                self.assertIn("decision #42", reason)
                self.assertIn("signs several sha256 sums", reason)
                self.assertIn("ambiguous", reason)
                self.assertIn(self.checksum, reason)
                self.assertIn(other, reason)

    def test_same_sum_repeated_in_request_and_answer_is_not_ambiguous(self):
        view = self.view(
            extra_view={"approved_checksums": [self.checksum]},
            extra_answer={"approved_sha256": self.checksum})
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)

    def test_invalid_approved_checksum_field_is_refused(self):
        for label, value in (
            ("truncated", "283be46f…1315"),
            ("not hex", "not-a-checksum"),
            ("number", 12345),
        ):
            with self.subTest(label=label):
                view = self.view(extra_view={"approved_checksums": [value]})
                report = self.run_inventory(view)
                self.assertFalse(report["allowed"], report)
                reason = report["files"][0]["reason"]
                self.assertIn("decision #42", reason)
                self.assertIn("invalid approved sha256 field", reason)
                self.assertIn(self.checksum, reason)

    def test_approved_checksum_uppercase_is_normalised(self):
        view = self.view(
            extra_view={"approved_sha256": self.checksum.upper()})
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)

    def test_approved_checksum_in_rejected_option_does_not_authorize(self):
        for label, options in (
            ("selected option absent", [
                {"key": "a", "label": "oui"},
                {"key": "b", "label": "non",
                 "approved_checksums": [self.checksum]}]),
            ("selected option wrong", [
                {"key": "a", "label": "oui",
                 "approved_checksums": ["0" * 64]},
                {"key": "b", "label": "non",
                 "approved_checksums": [self.checksum]}]),
        ):
            with self.subTest(label=label):
                view = self.view(options=options)
                report = self.run_inventory(view)
                self.assertFalse(report["allowed"], report)
                reason = report["files"][0]["reason"]
                self.assertIn("decision #42", reason)
                self.assertIn(self.checksum, reason)

    def test_proof_metadata_is_not_an_approved_checksum_and_absence_is_refused(self):
        # digest et signature_key sont des SHA-256 hexadécimaux, mais ils ne
        # sont pas un champ d'approbation structuré : la porte refuse faute de
        # preuve liant l'accord au fichier.
        view = self.view(extra_answer={"proof": {
            "digest": "f" * 64, "signature_key": "e" * 64,
            "approval_id": 1660, "approver": "smichea"}})
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"], report)
        reason = report["files"][0]["reason"]
        self.assertIn("decision #42", reason)
        self.assertIn("signs no full sha256 checksum", reason)
        self.assertIn("explicit approved field", reason)
        self.assertIn(self.checksum, reason)

    def test_approved_checksum_field_is_signed_without_moving_old_digests(self):
        from ameesh import decisions
        plain = self.view(answer_text="a")
        approved = self.view(answer_text="a",
                             extra_view={"approved_checksums": [self.checksum]})
        proof_meta = self.view(answer_text="a", extra_answer={"proof": {
            "digest": "f" * 64, "signature_key": "e" * 64}})
        self.assertNotEqual(
            decisions.answer_digest(plain, "a", "a", "human:smichea"),
            decisions.answer_digest(approved, "a", "a", "human:smichea"))
        self.assertEqual(
            decisions.answer_digest(plain, "a", "a", "human:smichea"),
            decisions.answer_digest(proof_meta, "a", "a", "human:smichea"))
        document = decisions.answer_document(
            approved, "a", "a", "human:smichea")
        self.assertEqual(
            document["request"]["checksum_fields"]["request.approved_checksums"],
            [self.checksum])

    def test_approved_checksum_is_rendered_and_survives_view_of(self):
        from ameesh import decisions
        view = self.view(
            extra_view={"approved_checksums": [self.checksum]})
        text = decisions.request_text(view, requester="mty",
                                      owner=None, decision_id=42)
        self.assertIn("Approved SHA-256 checksum(s)", text)
        self.assertIn(self.checksum, text)
        stored = decisions.view_of({
            "id": 42, "payload": {"decision": view}, "sender": "mty",
            "created_ts": 0.0})
        self.assertEqual(stored.get("approved_checksums"), [self.checksum])
        plain = decisions.view_of({
            "id": 42, "payload": {"decision": self.view()}, "sender": "mty",
            "created_ts": 0.0})
        self.assertNotEqual(
            decisions.answer_digest(stored, "a", "a", "human:smichea"),
            decisions.answer_digest(plain, "a", "a", "human:smichea"))

    def test_checksum_mismatch_refused_through_renumbered_carrier_decision(self):
        # Une déclaration renumérotée qui change de lot vers celui d'une
        # décision signée passe par la même preuve structurée de somme exacte.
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
        frozen_checksum = hashlib.sha256(old_sql.encode()).hexdigest()
        wrong = hashlib.sha256(b"other sql").hexdigest()
        verifier = sm.decision_verifier(object(), "p")
        for signed, allowed in ((checksum, True), (frozen_checksum, True),
                                (wrong, False)):
            view = {
                "id": 42, "state": "answered", "project": "p", "lot": 10905,
                "question": "Autoriser 851 ?",
                "approved_checksums": [signed],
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
                self.assertIn(frozen_checksum, reason)
                self.assertIn(wrong, reason)

    def test_renumbered_file_unchanged_lot_accepts_frozen_or_current_sum_in_check(self):
        # La preuve structurée vaut aussi dans check() quand le lot porteur ne
        # change pas : la décision signée sur le fichier gelé (ancien numéro)
        # autorise la migration renumérotée équivalente.
        from ameesh import decisions
        from .test_10710_train_declarations import (
            POLICY, _commit_tree, _declaration, _member, _policy, _train_commit,
            _write_tree, _git)
        repo = Path(self.temp.name) / "renumbered-check"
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
        declaration = dict(_declaration(new_sql, 10538, new_restore),
                           decision=42, approval_option="a")
        head = _commit_tree(str(repo), _write_tree(str(repo), {
            "README.md": "base\n", new_path: new_sql,
            new_restore: "-- restore 851\n",
            POLICY: _policy({new_path: declaration}),
        }), [train], "declaration 10538")
        current_sum = hashlib.sha256(new_sql.encode()).hexdigest()
        frozen_sum = hashlib.sha256(old_sql.encode()).hexdigest()
        wrong = hashlib.sha256(b"other sql").hexdigest()
        verifier = sm.decision_verifier(object(), "p")
        for label, approved, allowed in (
            ("frozen sum", [frozen_sum], True),
            ("current sum", [current_sum], True),
            ("wrong sum", [wrong], False),
            ("no approved field", None, False),
        ):
            with self.subTest(label=label):
                view = {
                    "id": 42, "state": "answered", "project": "p", "lot": 10538,
                    "question": "Autoriser 852 ?",
                    "options": [{"key": "a", "label": "oui"}],
                    "answer": {"option": "a", "text": "a"},
                }
                if approved is not None:
                    view["approved_checksums"] = approved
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
                    self.assertIn("decision #42", reason)
                    self.assertIn(current_sum, reason)
                    self.assertIn(frozen_sum, reason)
                    if approved is not None:
                        self.assertIn(wrong, reason)


if __name__ == "__main__":
    unittest.main()
