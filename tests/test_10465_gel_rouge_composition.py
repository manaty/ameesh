# SPDX-License-Identifier: AGPL-3.0-only
"""#10465 — un contrôle de gel rouge est un rouge de composition, pas une panne.

Constat h-20261214-06 (14/12, 03:59Z) : la composition (#10439, #10462) est
poussée, puis `ameesh work milestone … frozen` refuse le gel du porteur
#10464 : `freeze refused (checks-red)` (garde du cœur générique #10450 sur
le diff de #10439). `freeze_carrier` en faisait un `PaquetAutoError`, donc
rc 1, et le tic ouvrait le lot d'empreinte §16 #10465.

Attendu : ce refus, quand `freeze-checks.py` a rendu rc 1 (contenu rouge),
sort en `CompositionRed` (rc 5, #6272) ; rc 2 (arbre invalide), mort par
signal et tout autre refus de gel gardent `PaquetAutoError` (rc 1).
"""
from __future__ import annotations

import pathlib
import subprocess
import unittest
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import paquet_auto

CHECKS_RED = (
    "error: freeze refused (checks-red): scripts/freeze-checks.py of "
    "f271e8e5ed67 exited 1:\nRED cœur générique #10450 (62.2 s)\n")


def _proc(rc: int, out: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout=b"", stderr=out.encode())


class GelRougeCompositionTest(unittest.TestCase):
    def _freeze(self, rc: int, out: str) -> str:
        with mock.patch.object(paquet_auto, "run_command",
                               return_value=_proc(rc, out)):
            return paquet_auto.freeze_carrier(
                pathlib.Path("."), 10464, "f" * 40, "note")

    def test_checks_red_is_composition_red(self) -> None:
        with self.assertRaises(paquet_auto.CompositionRed) as caught:
            self._freeze(1, CHECKS_RED)
        self.assertIn("#10464", str(caught.exception))
        self.assertIn("checks-red", str(caught.exception))

    def test_other_refusal_stays_composer_failure(self) -> None:
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            self._freeze(1, "error: freeze refused (lot-closed): #10464\n")
        self.assertNotIsInstance(caught.exception, paquet_auto.CompositionRed)

    def test_checks_invalid_tree_stays_composer_failure(self) -> None:
        # rc 2 de freeze-checks.py : arbre invalide, pas un contenu rouge
        with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
            self._freeze(1, CHECKS_RED.replace("exited 1:", "exited 2:"))
        self.assertNotIsInstance(caught.exception, paquet_auto.CompositionRed)

    def test_checks_killed_by_signal_stays_composer_failure(self) -> None:
        # mort par signal : returncode négatif rapporté par freeze_checks.py
        for code in ("-9", "-15", "137"):
            with self.subTest(code=code), \
                    self.assertRaises(paquet_auto.PaquetAutoError) as caught:
                self._freeze(1, CHECKS_RED.replace("exited 1:",
                                                   "exited %s:" % code))
            self.assertNotIsInstance(caught.exception,
                                     paquet_auto.CompositionRed)

    def test_freeze_ok(self) -> None:
        self._freeze(0, "frozen #10464\n")

    def test_main_maps_to_composition_red_rc(self) -> None:
        self.assertEqual(paquet_auto.COMPOSITION_RED_RC, 5)


if __name__ == "__main__":
    unittest.main()
