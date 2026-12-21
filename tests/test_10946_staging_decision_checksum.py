# SPDX-License-Identifier: AGPL-3.0-only
"""#10946: la décision owner citée est liée à la somme exacte du fichier.

Incident Nexlink 11fb : 856_slack_import_c6b (sha256 92989b94…) était couverte
par la déclaration du lot 10811 citant #261506, qui avait signé la version 861
(sha256 e8215aee…). La garde acceptait la décision sur le seul couple
lot/projet/option.

Arbitrage mesh-design du 2026-12-21 (#10946) : deux voies, une porte.

* Nouvelles décisions (demande créée à partir de 2026-12-21T00:30:00Z, date
  lue dans la demande signée) : seule la preuve structurée compte, portée
  exclusivement par l'option affirmative effectivement retenue
  (`approved_sha256` sur l'option choisie, posé par
  `ameesh decide ask --approved-sha256`). Un champ porté par la demande
  entière ou par la réponse ne compte jamais : choisir l'option de refus
  n'approuve aucune somme. Le texte libre et les champs de somme génériques ne
  sont pas une preuve.
* Décisions héritées (demande créée avant cette coupure, ensemble clos) :
  la portée signée (question + option retenue + réponse) peut citer plusieurs
  sommes SHA-256 complètes ; le fichier est accepté si sa somme (ou celle du
  porteur gelé pour une renumérotation) est l'une d'elles, avec
  l'avertissement « décision héritée, liaison textuelle » (précisant la
  portée multiple) ; aucune somme -> acceptée avec l'avertissement
  « décision héritée sans somme, liaison non vérifiée » (comportement 2.43.27
  pour cet ensemble clos) ; aucune somme commune -> refus nommant les sommes.
  Pas d'heuristique de négation ; les métadonnées de preuve et les options
  rejetées sont exclues. Une somme partielle ou un préfixe ne compte jamais
  (#10961).

Une migration renumérotée prouvée accepte aussi la somme gelée du lot porteur
(ancien numéro) en plus de la somme courante.
"""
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

from ameesh import staging_migrations as sm

SQL = "DROP TABLE legacy;\n"
RESTORE = "rollback/9001_restore.sql"
PATH = "src/ameesh/migrations/9001_drop.sql"
NEW_TS = sm.LEGACY_TEXT_BINDING_CUTOFF_TS + 60.0
LEGACY_TS = sm.LEGACY_TEXT_BINDING_CUTOFF_TS - 60.0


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

    def options(self, approved=None, *, key="a", field="approved_sha256"):
        options = [{"key": "a", "label": "oui"},
                   {"key": "b", "label": "non"}]
        if approved is not None:
            for option in options:
                if option["key"] == key:
                    option[field] = approved
        return options

    def view(self, *, question="Autoriser la migration ?", answer_text="a",
             option="a", options=None, created_ts=NEW_TS, extra_answer=None,
             extra_view=None):
        view = {
            "id": 42, "state": "answered", "project": "nexlink", "lot": 10811,
            "question": question, "created_ts": created_ts,
            "options": options if options is not None else self.options(),
            "answer": {"option": option, "text": answer_text},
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

    def test_new_decision_structured_proof_on_selected_option_or_answer(self):
        cases = (
            ("selected option approved_sha256", self.view(
                options=self.options(self.checksum))),
            ("selected option approved_checksums", self.view(
                options=self.options([self.checksum], field="approved_checksums"))),
            ("selected option authorized alias", self.view(
                options=self.options(self.checksum, field="authorized_sha256"))),
            ("selected option uppercase", self.view(
                options=self.options(self.checksum.upper()))),
        )
        for label, view in cases:
            with self.subTest(label=label):
                report = self.run_inventory(view)
                self.assertTrue(report["allowed"], report)
                self.assertEqual(report["files"][0]["classification"],
                                 "destructive")
                self.assertNotIn("warnings", report["files"][0])

    def test_new_decision_free_text_request_field_and_generic_fields_refused(self):
        cases = (
            ("affirmative question text", self.view(question=(
                "Nexlink C6b #10811 : autoriser 856_slack_import_c6b "
                "(sha256 %s, hub et contenu) ?" % self.checksum))),
            ("affirmative answer text", self.view(answer_text=(
                "oui, sha256 %s" % self.checksum))),
            ("affirmative option label", self.view(options=[
                {"key": "a", "label": "oui sha256 %s" % self.checksum},
                {"key": "b", "label": "non"}])),
            ("request-level approved_checksums", self.view(
                extra_view={"approved_checksums": [self.checksum]})),
            ("request-level approved_sha256", self.view(
                extra_view={"approved_sha256": self.checksum})),
            ("generic selected option checksum", self.view(
                options=self.options(self.checksum, field="sha256"))),
            ("generic answer checksum", self.view(
                extra_answer={"sha256": self.checksum})),
            ("answer approved_sha256 ignored", self.view(
                extra_answer={"approved_sha256": self.checksum})),
            ("answer approved_checksums ignored", self.view(
                extra_answer={"approved_checksums": [self.checksum]})),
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

    def test_new_decision_owner_refusal_does_not_approve_sums(self):
        other = hashlib.sha256(b"another file").hexdigest()
        cases = (
            ("request field plus option field, refusal chosen", self.view(
                option="b", answer_text="b",
                options=self.options(self.checksum),
                extra_view={"approved_checksums": [self.checksum]})),
            ("refusal option carries another sum", self.view(
                option="b", answer_text="b",
                options=[
                    {"key": "a", "label": "oui",
                     "approved_sha256": self.checksum},
                    {"key": "b", "label": "non",
                     "approved_sha256": other},
                ])),
            ("approval only in rejected option a", self.view(
                option="b", answer_text="b",
                options=self.options(self.checksum))),
        )
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        for label, view in cases:
            with self.subTest(label=label):
                with mock.patch.object(decisions, "get", return_value=view), \
                     mock.patch.object(decisions, "require_current"), \
                     mock.patch.object(decisions, "verify_proof",
                                       return_value=(True, "verified")):
                    verdict = verifier(42, 10811, "b", self.checksum)
                self.assertFalse(verdict)
                reason = verdict.reason
                self.assertIn("decision #42", reason)
                self.assertIn(self.checksum, reason)
                if "another sum" in label:
                    self.assertIn(other, reason)
                    self.assertIn("signs sha256", reason)
                else:
                    self.assertIn("signs no full sha256 checksum", reason)
                    self.assertIn("explicit approved field", reason)

    def test_new_decision_approved_checksum_mismatch_names_both_sums(self):
        signed = hashlib.sha256(b"the 861 version signed by the owner").hexdigest()
        view = self.view(options=self.options(signed))
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"])
        reason = report["files"][0]["reason"]
        self.assertIn("decision #42", reason)
        self.assertIn(self.checksum, reason)
        self.assertIn(signed, reason)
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

    def test_new_decision_several_approved_sums_membership(self):
        # #10961 : une option affirmative qui porte plusieurs sommes approuvées
        # autorise chaque fichier dont la somme exacte en fait partie ; une
        # somme absente de la liste est refusée en nommant les sommes.
        other = hashlib.sha256(b"alternative file").hexdigest()
        view = self.view(options=self.options(
            [self.checksum, other], field="approved_checksums"))
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)
        missing = hashlib.sha256(b"third file").hexdigest()
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            verdict = verifier(42, 10811, "a", missing)
        self.assertFalse(verdict)
        self.assertIn(self.checksum, verdict.reason)
        self.assertIn(other, verdict.reason)
        self.assertIn(missing, verdict.reason)
        # Voie 1 : seul le champ de l'option retenue compte ; un champ de
        # réponse différent est ignoré.
        ignored = self.view(
            options=self.options(self.checksum),
            extra_answer={"approved_sha256": other})
        self.assertTrue(self.run_inventory(ignored)["allowed"])

    def test_new_decision_answer_field_alone_does_not_authorize(self):
        view = self.view(
            extra_answer={"approved_sha256": self.checksum})
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"], report)
        self.assertIn("signs no full sha256 checksum",
                      report["files"][0]["reason"])

    def test_new_decision_invalid_approved_field_refused(self):
        for label, value in (
            ("truncated", "283be46f…1315"),
            ("not hex", "not-a-checksum"),
            ("number", 12345),
        ):
            with self.subTest(label=label):
                view = self.view(options=self.options(
                    [value], field="approved_checksums"))
                report = self.run_inventory(view)
                self.assertFalse(report["allowed"], report)
                reason = report["files"][0]["reason"]
                self.assertIn("decision #42", reason)
                self.assertIn("invalid approved sha256 field", reason)
                self.assertIn(self.checksum, reason)

    def test_new_decision_proof_metadata_is_not_an_approved_checksum(self):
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

    def test_legacy_decision_single_full_sum_accepted_with_warning(self):
        cases = (
            ("question", self.view(
                created_ts=LEGACY_TS,
                question="Autoriser 856 (sha256 %s) ?" % self.checksum)),
            ("answer text", self.view(
                created_ts=LEGACY_TS, answer_text=(
                    "a — sha256 %s" % self.checksum))),
            ("selected option label", self.view(
                created_ts=LEGACY_TS, options=[
                    {"key": "a", "label": "oui sha256 %s" % self.checksum},
                    {"key": "b", "label": "non"}])),
            ("same sum repeated in question and answer", self.view(
                created_ts=LEGACY_TS,
                question="Autoriser 856 (sha256 %s) ?" % self.checksum,
                answer_text="oui sha256 %s" % self.checksum)),
        )
        for label, view in cases:
            with self.subTest(label=label):
                report = self.run_inventory(view)
                self.assertTrue(report["allowed"], report)
                warnings = report["files"][0]["warnings"]
                self.assertEqual(warnings, [
                    "décision héritée, liaison textuelle (decision #42)"])
                self.assertIn("décision héritée, liaison textuelle",
                              report["warnings"][0])

    def test_legacy_decision_wrong_sum_refused_witness_261506(self):
        # Témoin #261506 : la décision a signé la version 861, pas 856.
        signed_861 = hashlib.sha256(b"861 signed migration").hexdigest()
        view = self.view(
            created_ts=LEGACY_TS,
            question="Autoriser 861 (sha256 %s) ?" % signed_861)
        report = self.run_inventory(view)
        self.assertFalse(report["allowed"])
        reason = report["files"][0]["reason"]
        self.assertIn("decision #42", reason)
        self.assertIn(self.checksum, reason)
        self.assertIn(signed_861, reason)
        self.assertNotIn("décision héritée", reason)

    def test_legacy_decision_two_sums_membership_and_missing_sum_refused(self):
        # #10961 : décision héritée à plusieurs sommes (cas #262862) : chaque
        # somme citée est acceptée par appartenance ; une somme absente est
        # refusée en nommant les sommes du fichier et de la portée signée.
        other = hashlib.sha256(b"another legacy file").hexdigest()
        view = self.view(
            created_ts=LEGACY_TS,
            question="Autoriser 856 (sha256 %s) ou 861 (sha256 %s) ?"
                     % (self.checksum, other))
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)
        warnings = report["files"][0]["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("décision héritée, liaison textuelle", warnings[0])
        self.assertIn("portée signée à 2 sommes", warnings[0])
        self.assertIn("decision #42", warnings[0])
        self.assertEqual(report["warnings"], warnings)
        from ameesh import decisions
        third = hashlib.sha256(b"third legacy file").hexdigest()
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            accepted_other = verifier(42, 10811, "a", other)
            refused = verifier(42, 10811, "a", third)
        self.assertTrue(accepted_other)
        self.assertIn("portée signée à 2 sommes", accepted_other.warning)
        self.assertFalse(refused)
        self.assertIn("decision #42", refused.reason)
        self.assertIn(self.checksum, refused.reason)
        self.assertIn(other, refused.reason)
        self.assertIn(third, refused.reason)
        self.assertNotIn("décision héritée", refused.reason)

    def test_legacy_decision_no_sum_accepted_with_unverified_warning(self):
        # Complément d'arbitrage mesh-design (#263970) : l'ensemble clos des
        # décisions héritées sans aucune somme reste accepté comme en 2.43.27,
        # avec un avertissement explicite (861 #259159, 863/864 #261065).
        view = self.view(created_ts=LEGACY_TS,
                         question="Autoriser la migration 856 ?")
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)
        expected = "décision héritée sans somme, liaison non vérifiée (decision #42)"
        self.assertEqual(report["files"][0]["warnings"], [expected])
        self.assertEqual(report["warnings"], [expected])

    def test_cutoff_is_read_from_signed_request_time_never_from_text(self):
        # Le texte qui cite une date ou la coupure ne change pas le régime ;
        # seul created_ts (entré dans le document signé) le détermine.
        new_with_text_date = self.view(
            created_ts=NEW_TS,
            question=("Décision du 2026-12-20 (avant coupure), sha256 %s ?"
                      % self.checksum),
            answer_text="oui sha256 %s" % self.checksum)
        report = self.run_inventory(new_with_text_date)
        self.assertFalse(report["allowed"], report)
        legacy_with_cutoff_text = self.view(
            created_ts=LEGACY_TS,
            question=("Décision du 2026-12-21T00:30:00Z, sha256 %s ?"
                      % self.checksum))
        report = self.run_inventory(legacy_with_cutoff_text)
        self.assertTrue(report["allowed"], report)
        self.assertIn("décision héritée, liaison textuelle",
                      report["files"][0]["warnings"][0])

    def test_legacy_decision_proof_metadata_does_not_add_sums(self):
        view = self.view(
            created_ts=LEGACY_TS,
            question="Autoriser 856 (sha256 %s) ?" % self.checksum,
            extra_answer={"proof": {
                "digest": "f" * 64, "signature_key": "e" * 64,
                "approval_id": 1660, "approver": "smichea"}})
        report = self.run_inventory(view)
        self.assertTrue(report["allowed"], report)
        self.assertIn("décision héritée, liaison textuelle",
                      report["files"][0]["warnings"][0])

    def test_approved_checksum_field_is_signed_without_moving_old_digests(self):
        from ameesh import decisions
        plain = self.view(answer_text="a")
        approved = self.view(answer_text="a",
                             options=self.options(self.checksum))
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
            document["request"]["checksum_fields"]["options.0.approved_sha256"],
            self.checksum)

    def test_approved_checksum_is_rendered_and_survives_view_of(self):
        from ameesh import decisions
        view = self.view(options=self.options(self.checksum))
        text = decisions.request_text(view, requester="mty",
                                      owner=None, decision_id=42)
        self.assertIn("approved SHA-256", text)
        self.assertIn(self.checksum, text)
        stored = decisions.view_of({
            "id": 42, "payload": {"decision": view}, "sender": "mty",
            "created_ts": NEW_TS})
        self.assertEqual(
            stored["options"][0].get("approved_sha256"), self.checksum)
        self.assertNotIn("approved_checksums", stored)
        plain = decisions.view_of({
            "id": 42, "payload": {"decision": self.view()}, "sender": "mty",
            "created_ts": NEW_TS})
        self.assertNotEqual(
            decisions.answer_digest(stored, "a", "a", "human:smichea"),
            decisions.answer_digest(plain, "a", "a", "human:smichea"))

    def test_bind_approved_checksums_attaches_to_one_affirmative_option(self):
        from ameesh import decisions
        opts = decisions.parse_options(["a=oui : autoriser", "b=non"])
        decisions.bind_approved_checksums(
            opts, [self.checksum], recommend="a")
        self.assertEqual(opts[0].get("approved_sha256"), self.checksum)
        self.assertNotIn("approved_sha256", opts[1])
        other = decisions.parse_options(["a=oui", "b=non"])
        decisions.bind_approved_checksums(
            other, [self.checksum], approved_option="b")
        self.assertNotIn("approved_sha256", other[0])
        self.assertEqual(other[1].get("approved_sha256"), self.checksum)
        sole = decisions.parse_options(["a=oui"])
        decisions.bind_approved_checksums(sole, [self.checksum])
        self.assertEqual(sole[0].get("approved_sha256"), self.checksum)
        two = decisions.parse_options(["a=oui", "b=non"])
        with self.assertRaises(decisions.DecisionError):
            decisions.bind_approved_checksums(two, [self.checksum])
        with self.assertRaises(decisions.DecisionError):
            decisions.bind_approved_checksums(
                two, [self.checksum], recommend="a", approved_option="z")

    def test_cli_ask_passes_approved_option_and_checksum(self):
        from ameesh import decisions
        captured = {}
        cfg = types.SimpleNamespace()
        db = mock.Mock()

        def fake_ask(_cfg, _db, **kwargs):
            captured.update(kwargs)
            return {"id": 1, "owner": None, "owner_source": None, "lot": 1,
                    "lot_title": "t", "lot_state": "open", "validation": {},
                    "due_ts": 0, "urgent": False, "needs_signature": False}

        with mock.patch.object(decisions, "_open", return_value=db), \
             mock.patch.object(
                 decisions.identity, "resolve_binding",
                 return_value=types.SimpleNamespace(ok=True, name="mty")), \
             mock.patch.object(decisions, "ask", side_effect=fake_ask), \
             mock.patch("builtins.print"):
            decisions.cmd_ask(cfg, [
                "--lot", "1", "--question", "Autoriser 856 ?",
                "--option", "a=oui : autoriser", "--option", "b=non",
                "--recommend", "a", "--approved-option", "a",
                "--approved-sha256", self.checksum, "--json"])
        self.assertEqual(captured["approved_checksums"], [self.checksum])
        self.assertEqual(captured["approved_option"], "a")
        db.close.assert_called_once_with()

    def test_checksum_mismatch_refused_through_renumbered_carrier_decision(self):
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
                "created_ts": NEW_TS,
                "question": "Autoriser 851 ?",
                "options": [{"key": "a", "label": "oui",
                             "approved_sha256": signed}],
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
            ("frozen sum", frozen_sum, True),
            ("current sum", current_sum, True),
            ("wrong sum", wrong, False),
            ("no approved field", None, False),
        ):
            with self.subTest(label=label):
                option = {"key": "a", "label": "oui"}
                if approved is not None:
                    option["approved_sha256"] = approved
                view = {
                    "id": 42, "state": "answered", "project": "p", "lot": 10538,
                    "created_ts": NEW_TS,
                    "question": "Autoriser 852 ?",
                    "options": [option],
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
                    self.assertIn("decision #42", reason)
                    self.assertIn(current_sum, reason)
                    self.assertIn(frozen_sum, reason)
                    if approved is not None:
                        self.assertIn(wrong, reason)


if __name__ == "__main__":
    unittest.main()
