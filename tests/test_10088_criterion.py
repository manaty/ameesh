# SPDX-License-Identifier: AGPL-3.0-only
"""#10088 — un critère d'acceptation déclaré retient la fermeture au-delà de la fusion.

Le canon §5 dit « fait = actif en prod » ; pour ameesh, l'activation se lit sur
le staging. Un lot qui déclare un critère mesurable (« Critère : … ») ne peut
pas être livré sur le seul constat de fusion : `work.close_merged` retient la
clôture jusqu'à une note « critère vérifié : … » postérieure au dernier gel.
Un lot sans critère déclaré garde le comportement d'avant.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from ameesh import debit, storage, work

from .support import PgTestCase

SHA = "a" * 40
T = 1_800_000_000.0
H = 3600.0


class DeclaredCriterionTest(unittest.TestCase):
    """Le protocole de texte : ce qui est un critère, et ce qui le vérifie."""

    def test_un_critere_est_une_phrase_qui_commence_par_critere(self):
        self.assertEqual(
            work.acceptance_criterion(
                "Pistes : 13 psql. Critère : deux runs consécutifs sous 30 min."),
            "deux runs consécutifs sous 30 min")
        self.assertEqual(
            work.acceptance_criterion(
                "Le correctif est posé. Critère inchangé : deux runs sous 30 min."),
            "deux runs sous 30 min")
        self.assertEqual(
            work.acceptance_criterion("**Critère d'acceptation** : le smoke passe."),
            "le smoke passe")
        self.assertEqual(
            work.acceptance_criterion(
                "Un lot sans mesure.\n\nCritère : le staging atteste le commit."),
            "le staging atteste le commit")
        # le critère s'arrête à la phrase : la suite du corps n'en fait pas
        # partie, et un point interne (v1.2) ne coupe pas.
        self.assertEqual(
            work.acceptance_criterion(
                "Critère : le smoke passe. Puis on fera autre chose."),
            "le smoke passe")
        self.assertEqual(
            work.acceptance_criterion("Critère : l'API v1.2 répond en 200 ms."),
            "l'API v1.2 répond en 200 ms")

    def test_une_prose_qui_n_est_pas_un_critere_ne_compte_pas(self):
        for body in ("", None, "Les critères de sortie sont ailleurs.",
                     "Critère sans deux-points.", "Le corps cite « critère » : non.",
                     "Un critère est une phrase."):
            with self.subTest(body=body):
                self.assertEqual(work.acceptance_criterion(body), "")

    def test_la_verification_est_une_note_explicite(self):
        for note in ("critère vérifié : 2 runs à 28 min",
                     "Critère vérifié : mesure ci-dessus.",
                     "Le point est fait. Critère vérifié: 2 runs."):
            with self.subTest(note=note):
                self.assertTrue(work.CRITERION_VERIFIED_RE.search(note))
        for note in ("critère non vérifié", "critères de sortie",
                     "le critère a été examiné : non"):
            with self.subTest(note=note):
                self.assertFalse(work.CRITERION_VERIFIED_RE.search(note))


class CriterionRetentionTest(PgTestCase):
    def lot(self, body: str, *, actor: str = "dev-a") -> int:
        row = work.add(self.db, title="critère", body=body, app="ameesh")
        work.move(self.db, row["id"], "build")
        return int(row["id"])

    def freeze(self, lot: int) -> None:
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', %s, 'test', '')", (lot, SHA))

    def retention(self, lot: int):
        return work.criterion_retention(storage.of(self.db), work.get(self.db, lot))

    def test_sans_critere_la_fusion_n_est_pas_retenue(self):
        lot = self.lot("Un lot ordinaire, sans mesure.")
        self.assertIsNone(self.retention(lot))

    def test_un_critere_sans_note_retient(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        retention = self.retention(lot)
        self.assertEqual(retention["what"], "criterion")
        self.assertIn("non vérifié", retention["motif"])
        self.assertIn("deux runs", retention["motif"])

    def test_une_note_verifiee_apres_le_gel_leve_la_retenue(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        self.assertIsNone(self.retention(lot))

    def test_une_note_anterieure_au_gel_ne_vaut_pas(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        self.freeze(lot)
        self.assertEqual(self.retention(lot)["what"], "criterion")

    def test_un_journal_illisible_retient(self):
        lot = self.lot("Objectif. Critère : deux runs sous 30 min.")
        row = work.get(self.db, lot)
        broken = SimpleNamespace(work=SimpleNamespace(
            events=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("journal"))))
        retention = work.criterion_retention(broken, row, since=0.0)
        self.assertEqual(retention["what"], "unreadable")

    def test_close_merged_retient_puis_ferme(self):
        lot = self.lot("Objectif. Critère : deux runs consécutifs sous 30 min.")
        self.freeze(lot)
        first = work.close_merged(self.db, lot, sha=SHA, actor="test")
        self.assertEqual(first["result"], "withheld")
        self.assertEqual(work.get(self.db, lot)["state"], "build")
        self.assertEqual([m for m in work.milestones(self.db, lot)
                          if m["kind"] == "merged"], [])

        work.note(self.db, lot, "critère vérifié : 2 runs à 28 min", actor="dev-a")
        done = work.close_merged(self.db, lot, sha=SHA, actor="test")
        self.assertEqual(done["result"], "merged")
        row = work.get(self.db, lot)
        self.assertEqual((row["state"], row["legacy_state"]), ("delivered", "merged"))

    def test_un_lot_sans_critere_se_ferme_comme_avant(self):
        lot = self.lot("Un lot ordinaire, sans mesure.")
        done = work.close_merged(self.db, lot, sha=SHA, actor="test")
        self.assertEqual(done["result"], "merged")


class CriterionDebitTest(unittest.TestCase):
    """#10088 : la retenue « critère » est une attente de l'assigné, pas un
    `qa_merge` — le porteur est clos et le contenu est déjà dans la cible."""

    def report(self, *, verified: bool = False) -> dict:
        events = [
            {"work_item_id": 91, "id": 1, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:91:10: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 91, "id": 2, "state": "validated", "at_ts": T - 4 * H,
             "actor": "ameesh", "note": "qa → validated — review quorum (#4423)"},
            {"work_item_id": 91, "id": 3, "state": "validated", "at_ts": T - 3 * H,
             "actor": "packet:main",
             "note": "contenu fusionné, fermeture retenue : critère d'acceptation "
                     "non vérifié : deux runs consécutifs sous 30 min — main "
                     "(merged abcdef123456)"},
        ]
        if verified:
            events.append({
                "work_item_id": 91, "id": 4, "state": "validated",
                "at_ts": T - 2 * H, "actor": "dev-a",
                "note": "critère vérifié : 2 runs à 28 min"})
        return debit.build(
            items=[{"id": 91, "title": "critère", "app": "ameesh",
                    "assignee": "dev-a", "state": "validated",
                    "body": "Objectif. Critère : deux runs consécutifs sous 30 min."}],
            milestones=[
                {"work_item_id": 91, "id": 10, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": SHA, "actor": "dev-a",
                 "verdict": None, "note": ""},
                {"work_item_id": 91, "id": 11, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": SHA, "actor": "rev",
                 "verdict": "ok", "note": ""}],
            events=events, now=T)

    def test_un_lot_a_critere_fusionne_n_attend_pas_le_paquet(self):
        report = self.report()
        waits = [(row["kind"], row["lot"]) for row in report["slow_waits"]]
        self.assertNotIn(("qa_merge", 91), waits)
        self.assertIn(("criterion", 91), waits)
        row = next(row for row in report["slow_waits"]
                   if (row["kind"], row["lot"]) == ("criterion", 91))
        self.assertEqual(row["who"], "dev-a")
        self.assertIn("critère vérifié", row["gesture"])
        self.assertEqual(report["totals"]["slow_waits"], len(report["slow_waits"]))

    def test_une_note_verifiee_leve_l_attente_du_critere(self):
        report = self.report(verified=True)
        waits = [(row["kind"], row["lot"]) for row in report["slow_waits"]]
        self.assertNotIn(("criterion", 91), waits)
        self.assertIn(("qa_merge", 91), waits)

    def test_deux_lots_seul_le_retenu_est_criterion(self):
        """Le lot retenu n'est pas le dernier lu : les jalons et le journal se
        relisent par lot, pas dans les restes de la boucle précédente."""
        events = [
            {"work_item_id": 91, "id": 1, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:91:10: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 91, "id": 2, "state": "validated",
             "at_ts": T - 4 * H, "actor": "ameesh",
             "note": "qa → validated — review quorum (#4423)"},
            {"work_item_id": 91, "id": 3, "state": "validated",
             "at_ts": T - 3 * H, "actor": "packet:main",
             "note": "contenu fusionné, fermeture retenue : critère d'acceptation "
                     "non vérifié : deux runs — main (merged abcdef123456)"},
            {"work_item_id": 92, "id": 4, "state": "qa", "at_ts": T - 5 * H,
             "actor": "ameesh",
             "note": 'review-designation:92:20: {"reviewers": [{"name": "rev"}]}'},
            {"work_item_id": 92, "id": 5, "state": "validated",
             "at_ts": T - 4 * H, "actor": "ameesh",
             "note": "qa → validated — review quorum (#4423)"},
        ]
        report = debit.build(
            items=[
                {"id": 91, "title": "retenu", "app": "ameesh",
                 "assignee": "dev-a", "state": "validated"},
                # dernier de `by_id` : ses jalons ne doivent pas servir à 91
                {"id": 92, "title": "ordinaire", "app": "ameesh",
                 "assignee": "dev-b", "state": "validated"}],
            milestones=[
                {"work_item_id": 91, "id": 10, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": SHA, "actor": "dev-a",
                 "verdict": None, "note": ""},
                {"work_item_id": 91, "id": 11, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": SHA, "actor": "rev",
                 "verdict": "ok", "note": ""},
                {"work_item_id": 92, "id": 20, "kind": "frozen",
                 "at_ts": T - 5 * H, "sha": "b" * 40, "actor": "dev-b",
                 "verdict": None, "note": ""},
                {"work_item_id": 92, "id": 21, "kind": "verdict",
                 "at_ts": T - 4 * H, "sha": "b" * 40, "actor": "rev",
                 "verdict": "ok", "note": ""}],
            events=events, now=T)
        waits = [(row["kind"], row["lot"]) for row in report["slow_waits"]]
        self.assertIn(("criterion", 91), waits)
        self.assertNotIn(("qa_merge", 91), waits)
        self.assertIn(("qa_merge", 92), waits)
        self.assertNotIn(("criterion", 92), waits)


