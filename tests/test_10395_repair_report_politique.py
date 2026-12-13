# SPDX-License-Identifier: AGPL-3.0-only
"""#10395 : A5 du rapport lit la politique inscrite (lecteur U8, #6636).

Témoins : une politique vide ou en pause est connue (état, motif explicite,
zéro admission mesuré) ; une politique absente ou illisible reste inconnue,
avec le code du lecteur ; un appelant N-1 sans politique garde le schéma
``ameesh-repair-report/1`` et un A5 inconnu.
"""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from ameesh import repair_policy, repair_report

END = datetime(2026, 11, 8, 11, 30, tzinfo=timezone.utc).timestamp()
START = END - 7 * 86400
COMMIT = "f" * 40
A5_KEYS = ("politique_presente", "politique_motif", "politique_commit",
           "admissions_evaluees", "refus_motives")


def a5(**overrides):
    values = dict(project="ameesh", at=END, start=START, end=END,
                  cohort=None, alerts=[], occurrences=None,
                  open_duplicates=None, duplicate_links=None,
                  qa_returns=None, staging=[])
    values.update(overrides)
    report = repair_report.build(**values)
    return report, next(c for c in report["capabilities"] if c["id"] == "A5")


def compiled(value):
    from dataclasses import replace
    return replace(repair_policy.compile_policy(value, project="ameesh"),
                   commit=COMMIT)


RULE = {"name": "r1", "sources": ["alerts"], "environments": ["staging"],
        "kinds": ["code"], "severities": ["P2"], "paths": ["src/**"],
        "excluded_paths": [], "capabilities": [], "max_attempts": 1,
        "max_seconds": 60,
        "resources": {"cpu_seconds": 1, "memory_bytes": 1}}


class PolitiqueA5Test(unittest.TestCase):

    def test_politique_vide_zero_mesure_et_motif(self):
        policy = compiled({"schema": "repair-policy/1", "paused": False,
                           "rules": []})
        _, cap = a5(policy=policy)
        counters = cap["counters"]
        self.assertEqual(counters["politique_presente"], "vide")
        self.assertEqual(counters["politique_motif"], "politique vide")
        self.assertEqual(counters["politique_commit"], COMMIT)
        self.assertEqual(counters["admissions_evaluees"], 0)
        self.assertEqual(counters["refus_motives"], 0)
        self.assertEqual(cap["unknown"], {})

    def test_politique_en_pause(self):
        policy = compiled({"schema": "repair-policy/1", "paused": True,
                           "rules": [RULE]})
        self.assertEqual(policy.reason, "")
        _, cap = a5(policy=policy)
        self.assertEqual(cap["counters"]["politique_presente"], "en pause")
        self.assertEqual(cap["counters"]["politique_motif"],
                         "admissions en pause")
        self.assertEqual(cap["counters"]["admissions_evaluees"], 0)
        self.assertEqual(cap["unknown"], {})

    def test_politique_presente_admissions_non_evaluees(self):
        policy = compiled({"schema": "repair-policy/1", "paused": False,
                           "rules": [RULE]})
        _, cap = a5(policy=policy)
        self.assertEqual(cap["counters"]["politique_presente"], "présente")
        self.assertIsNone(cap["counters"]["admissions_evaluees"])
        self.assertIn("tranche 1", cap["unknown"]["admissions_evaluees"])
        self.assertNotIn("politique_presente", cap["unknown"])

    def test_politique_absente_reste_inconnue(self):
        _, cap = a5(policy=compiled(None))
        for key in ("politique_presente", "politique_motif",
                    "admissions_evaluees", "refus_motives"):
            self.assertIsNone(cap["counters"][key], key)
            self.assertIn("policy-absent", cap["unknown"][key])
        self.assertEqual(cap["counters"]["politique_commit"], COMMIT)

    def test_politique_illisible_ou_invalide_reste_inconnue(self):
        unreadable = repair_policy.Policy(
            "ameesh", reason="policy-unreadable", detail="x")
        invalid = compiled({"schema": "repair-policy/1", "paused": "non",
                            "rules": []})
        future = compiled({"schema": "repair-policy/2"})
        for policy in (unreadable, invalid, future):
            _, cap = a5(policy=policy)
            self.assertIsNone(cap["counters"]["politique_presente"])
            self.assertIsNone(cap["counters"]["admissions_evaluees"])
            self.assertIn(policy.reason, cap["unknown"]["politique_presente"])
            self.assertIn("illisible", cap["unknown"]["politique_presente"])

    def test_appelant_n_moins_1_sans_politique(self):
        report, cap = a5()
        self.assertEqual(report["schema"], "ameesh-repair-report/1")
        self.assertEqual(tuple(cap["counters"]), A5_KEYS)
        for key in A5_KEYS:
            self.assertIsNone(cap["counters"][key])
            self.assertIn(key, cap["unknown"])
        # les clés publiées avant #10395 restent présentes
        for key in ("politique_presente", "admissions_evaluees",
                    "refus_motives"):
            self.assertIn(key, cap["counters"])

    def test_texte_affiche_l_etat(self):
        report, _ = a5(policy=compiled({"schema": "repair-policy/1",
                                        "paused": False, "rules": []}))
        text = repair_report.format_text(report)
        self.assertRegex(text, r"politique_presente\s+vide")
        self.assertRegex(text, r"politique_motif\s+politique vide")
        self.assertRegex(text, r"admissions_evaluees\s+0")


class LoadPolicyTest(unittest.TestCase):

    def test_sans_canon_illisible_jamais_vide(self):
        with mock.patch("ameesh.canon.load_configured", return_value=[]):
            policy = repair_report.load_policy(object(), "ameesh")
        self.assertEqual(policy.reason, "policy-unreadable")
        with mock.patch("ameesh.canon.load_configured",
                        side_effect=RuntimeError("boom")):
            policy = repair_report.load_policy(object(), "ameesh")
        self.assertEqual(policy.reason, "policy-unreadable")

    def test_lit_la_source_git_du_canon_par_u8(self):
        source = mock.Mock(mode="git", repo="/canon", commit=COMMIT)
        canon = mock.Mock(sources=[source])
        expected = compiled({"schema": "repair-policy/1", "paused": False,
                             "rules": []})
        with mock.patch("ameesh.canon.load_configured", return_value=[canon]), \
                mock.patch("ameesh.repair_policy.load",
                           return_value=expected) as load:
            policy = repair_report.load_policy(object(), "ameesh")
        load.assert_called_once_with("/canon", COMMIT, "ameesh")
        self.assertIs(policy, expected)

    def test_commande_passe_la_politique_au_lecteur(self):
        expected = compiled({"schema": "repair-policy/1", "paused": False,
                             "rules": []})
        seen = {}

        def read(db, **kwargs):
            seen.update(kwargs)
            return repair_report.build(
                project="ameesh", at=END, start=START, end=END, cohort=None,
                alerts=[], occurrences=None, open_duplicates=None,
                duplicate_links=None, qa_returns=None, staging=[],
                policy=kwargs["policy"])

        out = io.StringIO()
        with mock.patch("ameesh.config.load"), \
                mock.patch("ameesh.db.connect"), \
                mock.patch("ameesh.db.require_schema"), \
                mock.patch.object(repair_report, "load_policy",
                                  return_value=expected), \
                mock.patch.object(repair_report, "read", side_effect=read), \
                redirect_stdout(out):
            code = repair_report.main(["--json", "--days", "7"])
        self.assertEqual(code, 0)
        self.assertIs(seen["policy"], expected)
        data = json.loads(out.getvalue())
        counters = next(c for c in data["capabilities"]
                        if c["id"] == "A5")["counters"]
        self.assertEqual(counters["politique_presente"], "vide")
        self.assertEqual(counters["admissions_evaluees"], 0)


if __name__ == "__main__":
    unittest.main()
