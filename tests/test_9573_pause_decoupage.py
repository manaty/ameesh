# SPDX-License-Identifier: AGPL-3.0-only
"""#9573 — le sommeil automatique du découpage n'est pas une pause opérateur.

Le préflight staging (`vm.sh agents verifier`/`controler`) et le redémarrage
(`vm.sh`, `poste.sh`) classent la pause lisible au registre avec
`deploy/mise-a-jour/pause-type.py`. Une pause auto `ameesh:file-decoupage`
(#3256 §2.3) est un état sain ; seule une vraie pause opérateur reste
signalée comme non vérifiée (#7717).

Témoin : la forme reconnue par les scripts est exactement celle de
`file_decoupage.is_sleep_reason` (#4525), y compris pour les raisons qui y
ressemblent sans la sentinelle complète.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

from ameesh import file_decoupage as fd

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy/mise-a-jour/pause-type.py"


def _load_helper():
    spec = importlib.util.spec_from_file_location("pause_type_9573", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PauseTypeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = _load_helper()

    def test_the_reason_pattern_is_the_canonical_one(self):
        """Une seule forme : la constante du découpage, pas une copie divergente."""
        self.assertEqual(self.helper.SLEEP_REASON_RE.pattern,
                         fd.SLEEP_REASON_RE.pattern)

    def test_sleep_reasons_follow_the_canonical_helper(self):
        reasons = [
            "roadmap: épuisée nexlink (#3256 §2.3)",
            "roadmap : épuisée ameesh (#3256   §2.3)",
            "  roadmap: épuisée un-projet (#3256 §2.3)  ",
            # Une raison humaine qui ressemble au sommeil sans la sentinelle
            # complète reste une pause opérateur (#4525).
            "roadmap: épuisée nexlink",
            "roadmap: épuisée nexlink (#3256 §2.3) extra",
            "hold: roadmap: épuisée nexlink (#3256 §2.3)",
            "roadmap: rouverte nexlink (#3256 §2.3)",
            "pause opérateur",
            "",
        ]
        for reason in reasons:
            with self.subTest(reason=reason):
                row = {"operator_paused": True,
                       "operator_pause_reason": reason}
                attendu = "sommeil" if fd.is_sleep_reason(reason) else "opérateur"
                self.assertEqual(self.helper.classify(row), attendu)

    def test_no_pause_is_empty_and_budget_wins(self):
        self.assertEqual(self.helper.classify(None), "")
        self.assertEqual(self.helper.classify({"operator_paused": False}), "")
        self.assertEqual(self.helper.classify({"status": "blocked",
                                               "status_text": "budget : cap"}),
                         "budget")
        self.assertEqual(self.helper.classify({
            "operator_paused": True,
            "operator_pause_reason": "roadmap: épuisée nexlink (#3256 §2.3)",
            "paused_on_budget": True,
        }), "budget")

    def test_the_cli_is_quiet_on_invalid_input(self):
        """Un JSON illisible ne fait pas échouer le script de mise à jour."""
        proc = subprocess.run([sys.executable, str(HELPER)], input="{pas du json",
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_the_cli_reads_a_show_object(self):
        proc = subprocess.run(
            [sys.executable, str(HELPER)],
            input=json.dumps({"operator_paused": True,
                              "operator_pause_reason": "roadmap: épuisée nexlink (#3256 §2.3)"}),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "sommeil")


if __name__ == "__main__":
    unittest.main()
