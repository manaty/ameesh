# SPDX-License-Identifier: AGPL-3.0-only
"""#10961: garde de migrations staging, décision signée à plusieurs sommes.

Régression de #10946 : la décision héritée #262862 (release Nexlink 11fb)
autorise deux migrations (852 et 853) et cite leurs deux sommes SHA-256
exactes ; la garde refusait toute portée signée à plusieurs sommes.

Règle : un fichier est accepté quand sa somme exacte (ou celle du porteur gelé
pour une renumérotation prouvée) est l'une des sommes complètes de la portée
signée d'une décision héritée, ou de la liste `approved_*` portée par l'option
affirmative retenue d'une nouvelle décision. Aucune somme commune -> refus
nommant les sommes du fichier et les sommes signées. Une somme partielle ou un
préfixe ne compte jamais.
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

NEW_TS = sm.LEGACY_TEXT_BINDING_CUTOFF_TS + 60.0
LEGACY_TS = sm.LEGACY_TEXT_BINDING_CUTOFF_TS - 60.0
SQL_A = "DROP TABLE public.legacy_852;\n"
SQL_B = "DROP TABLE public.legacy_853;\n"
SQL_C = "DROP TABLE public.legacy_856;\n"
PATH_A = "supabase/migrations/852_channel_outgoing_webhooks.sql"
PATH_B = "supabase/migrations/853_channel_webhook_providers.sql"
PATH_C = "supabase/migrations/856_slack_import_c6b.sql"
RESTORE_A = "supabase/rollback/852_restore.sql"
RESTORE_B = "supabase/rollback/853_restore.sql"
RESTORE_C = "supabase/rollback/856_restore.sql"


class MultiSumsDecisionGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@localhost")
        self.sums = {
            PATH_A: hashlib.sha256(SQL_A.encode()).hexdigest(),
            PATH_B: hashlib.sha256(SQL_B.encode()).hexdigest(),
            PATH_C: hashlib.sha256(SQL_C.encode()).hexdigest(),
        }
        self.put(PATH_A, SQL_A)
        self.put(PATH_B, SQL_B)
        self.put(PATH_C, SQL_C)
        self.put(RESTORE_A, "-- restore 852\n")
        self.put(RESTORE_B, "-- restore 853\n")
        self.put(RESTORE_C, "-- restore 856\n")
        self.put(sm.POLICY_PATH, json.dumps({
            "schema": "ameesh-staging-migrations/1",
            "declarations": {
                PATH_A: {"checksum": self.sums[PATH_A], "lot": 10811,
                         "decision": 42, "approval_option": "a",
                         "restore": RESTORE_A},
                PATH_B: {"checksum": self.sums[PATH_B], "lot": 10811,
                         "decision": 42, "approval_option": "a",
                         "restore": RESTORE_B},
                PATH_C: {"checksum": self.sums[PATH_C], "lot": 10811,
                         "decision": 42, "approval_option": "a",
                         "restore": RESTORE_C},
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

    def view(self, *, created_ts=LEGACY_TS, question="Autoriser les migrations ?",
             options=None, option="a", answer_text="a"):
        return {
            "id": 42, "state": "answered", "project": "nexlink", "lot": 10811,
            "question": question, "created_ts": created_ts,
            "options": options if options is not None else [
                {"key": "a", "label": "oui"}, {"key": "b", "label": "non"}],
            "answer": {"option": option, "text": answer_text},
        }

    def verbatim_legacy_view(self, *sums):
        return self.view(
            created_ts=LEGACY_TS,
            question="Autoriser les migrations (%s) ?"
                     % ", ".join("sha256 " + value for value in sums))

    def approved_options(self, field, values):
        options = [{"key": "a", "label": "oui"}, {"key": "b", "label": "non"}]
        options[0][field] = values
        return options

    def run_inventory(self, view, *paths):
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            return sm.inventory(sm.GitTree(str(self.repo), self.sha),
                                list(paths), signed_decision=verifier)

    def run_verifier(self, view, checksum, frozen_checksum=None):
        from ameesh import decisions
        verifier = sm.decision_verifier(object(), "nexlink")
        with mock.patch.object(decisions, "get", return_value=view), \
             mock.patch.object(decisions, "require_current"), \
             mock.patch.object(decisions, "verify_proof",
                               return_value=(True, "verified")):
            return verifier(42, 10811, "a", checksum=checksum,
                            frozen_checksum=frozen_checksum)

    def test_legacy_two_sums_accepts_a_and_b_refuses_c(self):
        view = self.verbatim_legacy_view(self.sums[PATH_A], self.sums[PATH_B])
        for path in (PATH_A, PATH_B):
            with self.subTest(path=path):
                report = self.run_inventory(view, path)
                self.assertTrue(report["allowed"], report)
                warnings = report["files"][0]["warnings"]
                self.assertEqual(len(warnings), 1)
                self.assertIn("décision héritée, liaison textuelle", warnings[0])
                self.assertIn("portée signée à 2 sommes", warnings[0])
                self.assertIn("(decision #42)", warnings[0])
                self.assertEqual(report["warnings"], warnings)
        report = self.run_inventory(view, PATH_C)
        self.assertFalse(report["allowed"])
        reason = report["files"][0]["reason"]
        self.assertIn("decision #42", reason)
        self.assertIn(self.sums[PATH_A], reason)
        self.assertIn(self.sums[PATH_B], reason)
        self.assertIn(self.sums[PATH_C], reason)
        self.assertNotIn("décision héritée", reason)

    def test_legacy_multi_sum_accepts_frozen_carrier_sum(self):
        frozen = hashlib.sha256(b"old 852 sql").hexdigest()
        other = hashlib.sha256(b"other approved migration").hexdigest()
        view = self.view(
            created_ts=LEGACY_TS,
            question="Autoriser 852 (sha256 %s) et 853 (sha256 %s) ?"
                     % (frozen, other))
        verdict = self.run_verifier(
            view, self.sums[PATH_A], frozen_checksum=frozen)
        self.assertTrue(verdict)
        self.assertIn("portée signée à 2 sommes", verdict.warning)
        refused = self.run_verifier(view, self.sums[PATH_C])
        self.assertFalse(refused)
        self.assertIn(frozen, refused.reason)
        self.assertIn(other, refused.reason)
        self.assertIn(self.sums[PATH_C], refused.reason)

    def test_new_decision_two_sums_accepts_a_and_b_refuses_c(self):
        for field in ("approved_sha256", "approved_checksums"):
            view = self.view(
                created_ts=NEW_TS, question="Autoriser 852 et 853 ?",
                options=self.approved_options(
                    field, [self.sums[PATH_A], self.sums[PATH_B]]))
            for path in (PATH_A, PATH_B):
                with self.subTest(field=field, path=path):
                    report = self.run_inventory(view, path)
                    self.assertTrue(report["allowed"], report)
                    self.assertNotIn("warnings", report["files"][0])
            with self.subTest(field=field, path=PATH_C):
                report = self.run_inventory(view, PATH_C)
                self.assertFalse(report["allowed"])
                reason = report["files"][0]["reason"]
                self.assertIn("decision #42", reason)
                self.assertIn(self.sums[PATH_A], reason)
                self.assertIn(self.sums[PATH_B], reason)
                self.assertIn(self.sums[PATH_C], reason)

    def test_partial_or_prefix_sum_never_counts(self):
        # Nouvelle décision : un préfixe de 63 caractères dans le champ
        # structuré est un champ invalide, refusé même accompagné d'une somme
        # complète valide.
        for values in (self.sums[PATH_A][:63],
                       [self.sums[PATH_A], self.sums[PATH_B][:63]]):
            view = self.view(
                created_ts=NEW_TS, question="Autoriser 852 et 853 ?",
                options=self.approved_options("approved_sha256", values))
            for path in (PATH_A, PATH_B):
                with self.subTest(values=values, path=path):
                    report = self.run_inventory(view, path)
                    self.assertFalse(report["allowed"], report)
                    self.assertIn("invalid approved sha256 field",
                                  report["files"][0]["reason"])
        # Décision héritée : un préfixe dans le texte n'est pas une somme
        # signée ; il n'entre ni dans l'appartenance ni dans la portée
        # multiple.
        prefix_view = self.view(
            created_ts=LEGACY_TS,
            question="Autoriser 852 (sha256 %s) et 853 (sha256 %s…) ?"
                     % (self.sums[PATH_A], self.sums[PATH_B][:63]))
        report_a = self.run_inventory(prefix_view, PATH_A)
        self.assertTrue(report_a["allowed"], report_a)
        warning = report_a["files"][0]["warnings"][0]
        self.assertIn("décision héritée, liaison textuelle", warning)
        self.assertNotIn("portée signée à 2 sommes", warning)
        report_b = self.run_inventory(prefix_view, PATH_B)
        self.assertFalse(report_b["allowed"])
        reason = report_b["files"][0]["reason"]
        self.assertIn(self.sums[PATH_A], reason)
        self.assertIn(self.sums[PATH_B], reason)
        self.assertIn("signs sha256 " + self.sums[PATH_A], reason)
        self.assertNotIn("sums (", reason)


if __name__ == "__main__":
    unittest.main()
