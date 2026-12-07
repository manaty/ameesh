# SPDX-License-Identifier: AGPL-3.0-only
"""#9974 — la cible qui atterrit pendant la lecture des candidats relance.

Constat h-20261207-08 (07/12, 15:32Z) : `paquet-auto` part de `main`
47b086b99. Le commit d'atterrissage de la coupure 2.6.1 (9a7aa07a1, §12 :
version, notes) arrive entre `fresh_base` et `paquet-candidats`. La liste est
lue depuis le clone de la file, qui a la nouvelle tête ; le code exécuté est le
worktree à l'ancienne base, qui ne l'a pas encore fetchée. `paquet-candidats`
refuse donc en « référence absente du dépôt » (rc 2), `paquet-auto` en fait un
rc 1 et le tic ouvre le lot d'empreinte §16 #9974.

Attendu : un refus #3782 de la lecture initiale relit la cible ; si la base
n'est plus sa tête, c'est un déplacement (`TargetMoved`, rc 6), le clone est à
jour et `paquet-horaire` recompose aussitôt sur la nouvelle tête — aucun
contrat, aucune poussée, aucun lot §16. Un refus sans rapport avec la
référence, ou une cible qui n'a pas bougé, garde le rc 1 avec sa cause.
"""
from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import paquet_auto

A = "a" * 40
B = "b" * 40

REFUSAL = (
    "paquet-candidats: le code exécuté n'est pas la tête de la cible : "
    "référence absente du dépôt (code %s, référence %s) ; relancer depuis un "
    "worktree à cette référence exacte, ou --allow-code-mismatch pour assumer "
    "le décalage\n" % (A[:12], B[:12]))


class CandidatsCibleAvanceeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="paquet-9974-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "scripts").mkdir()
        self.ready = self.tmp / "prets.txt"

    def candidates_script(self, text: str, code: int) -> None:
        path = self.tmp / "scripts" / "paquet-candidats.py"
        path.write_text(
            "import sys\n"
            "sys.stderr.write(%r)\n"
            "sys.exit(%d)\n" % (text, code), encoding="utf-8")

    def read(self):
        with mock.patch.object(paquet_auto, "project_python",
                               return_value=sys.executable):
            return paquet_auto.compute_candidates(
                self.tmp, "main", A, self.ready)

    def test_cible_avancee_entre_base_et_lecture_leve_target_moved(self):
        self.candidates_script(REFUSAL, 2)
        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value=B) as fresh:
            with self.assertRaises(paquet_auto.TargetMoved) as caught:
                self.read()
        fresh.assert_called_once_with(self.tmp, "main")
        self.assertEqual(caught.exception.base, A)
        self.assertEqual(caught.exception.head, B)
        self.assertIn(A[:12], str(caught.exception))
        self.assertIn(B[:12], str(caught.exception))
        self.assertIn("absente du dépôt", str(caught.exception))
        self.assertIn("recomposition", str(caught.exception))

    def test_cible_inchangee_garde_le_refus_rc_1(self):
        self.candidates_script(REFUSAL, 2)
        with mock.patch.object(paquet_auto, "fresh_base",
                               return_value=A):
            with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
                self.read()
        self.assertNotIsInstance(caught.exception, paquet_auto.TargetMoved)
        self.assertIn("rc 2", str(caught.exception))

    def test_refus_sans_rapport_avec_la_reference_ne_relit_pas_la_cible(self):
        self.candidates_script(
            "paquet-candidats: cannot load the configuration: panne\n", 2)
        with mock.patch.object(paquet_auto, "fresh_base") as fresh:
            with self.assertRaises(paquet_auto.PaquetAutoError) as caught:
                self.read()
        self.assertFalse(fresh.called)
        self.assertNotIsInstance(caught.exception, paquet_auto.TargetMoved)
        self.assertIn("panne", str(caught.exception))

    def test_main_sort_en_6_apres_la_lecture_initiale(self):
        # Le tic reçoit 6 et relance aussitôt (test_6891, TickTargetMovedTest).
        moved = paquet_auto.TargetMoved("cible avancée", base=A, head=B)
        with mock.patch.object(paquet_auto, "compose_packet",
                               side_effect=moved):
            self.assertEqual(
                paquet_auto.main(["--name", "banc", "--carrier", "1"]),
                paquet_auto.TARGET_MOVED_RC)


if __name__ == "__main__":
    unittest.main()
