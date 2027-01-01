# SPDX-License-Identifier: AGPL-3.0-only
"""#11731 : l'emprunt de forfait #11298 ne rend jamais un lot sensible
bi-famille. Le lot garde le harnais de sa première session ; une bascule
qui laisserait trop peu de familles de relecture n'a pas lieu."""
from __future__ import annotations

from unittest import mock

from ameesh import account_turn, lot_class, review_lot

from .test_11298_forfait_avant_jeton import _Forfait

FAMILLES = ("claude", "codex", "deepseek")


class _Famille(_Forfait):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.object(review_lot, "compiled_families", return_value=FAMILLES)
        patch.start()
        self.addCleanup(patch.stop)

    def prepare(self):
        worker = self.worker()
        self.collegue()
        self.assertTrue(worker.budget_ok())
        return worker

    def classe(self, klass=lot_class.SENSITIVE, **extra):
        out = {"class": klass, "files": [{"path": "docs/x.md"}], "doubt": False,
               "project": "ameesh", "light_reviews": 1}
        out.update(extra)
        return mock.patch.object(lot_class, "of_lot", return_value=out)

    def commit(self, lot: int, harness: str, n: int = 1) -> None:
        sha = ("%x" % n) * 40
        self.db.execute(
            "INSERT INTO provenance_receipts (subject, sha, actor, session, turn,"
            " harness, work_item_id) VALUES (%s, %s, 'dev1', 's', 't', %s, %s)",
            ("commit:" + sha[:40], sha[:40], harness, lot))


class LotSensibleTest(_Famille):
    def test_commence_sous_deepseek_aucune_session_sous_forfait(self):
        worker = self.prepare()
        lot = self.lot("dev1")
        self.commit(lot, "deepseek")
        with self.sous_utilise(), self.classe():
            self.assertTrue(worker._forfait_route(str(lot)))
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")

    def test_premiere_session_le_lot_entier_emprunte(self):
        worker = self.prepare()
        with self.sous_utilise(), self.classe():
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
        self.assertEqual(worker.turn_harness(), "codex")

    def test_commence_sous_forfait_pas_de_retour_au_harnais_propre(self):
        worker = self.prepare()
        lot = self.lot("dev1")
        self.commit(lot, "codex")
        with self.sous_utilise(set()), self.classe():
            self.assertFalse(worker._forfait_route(str(lot)))
        self.assertIsNone(worker._borrowed)
        self.assertTrue(worker._budget_paused)

    def test_trace_illisible_pas_de_bascule(self):
        worker = self.prepare()
        lot = self.lot("dev1")
        with mock.patch.object(account_turn, "lot_harnesses", return_value=None):
            self.assertTrue(account_turn.lot_switch_refusal(worker, lot, "codex"))


class LotLegerTest(_Famille):
    def test_lot_leger_route_sous_forfait_inchange(self):
        worker = self.prepare()
        lot = self.lot("dev1")
        self.commit(lot, "deepseek")
        with self.sous_utilise(), self.classe(lot_class.LIGHT):
            self.assertTrue(worker._forfait_route(str(lot)))
        self.assertEqual(worker.turn_harness(), "codex")

    def test_bascule_refusee_si_deux_familles_impossibles(self):
        worker = self.prepare()
        lot = self.lot("dev1")
        self.commit(lot, "deepseek")
        with self.classe(lot_class.LIGHT, light_reviews=2):
            refus = account_turn.lot_switch_refusal(worker, lot, "claude")
        self.assertIn("too few eligible review families", refus)

    def test_meme_famille_rien_n_est_refuse(self):
        worker = self.prepare()
        lot = self.lot("dev1")
        self.commit(lot, "deepseek")
        with self.classe():
            self.assertEqual(account_turn.lot_switch_refusal(worker, lot, "deepseek"), "")
