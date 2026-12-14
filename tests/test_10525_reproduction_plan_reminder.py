# SPDX-License-Identifier: AGPL-3.0-only
"""#10525 (R3) : le plan de reproduction est rappelé là où l'auteur regarde —
le corps d'un lot de défaut créé, la sortie de son gel et le courrier de
fusion — sans jamais rien bloquer (0/17 plans au bilan #7771 du 14/12).
"""
from __future__ import annotations

import inspect
import unittest

from ameesh import fire, land, mesh_cli, work
from ameesh import reproduction_plan as rp

from .support import PgTestCase

HEAD = "a" * 40


class HintTest(unittest.TestCase):

    def test_la_commande_nomme_tous_ses_champs(self):
        hint = rp.command_hint(42)
        self.assertTrue(hint.startswith("ameesh work reproduction-plan 42 "))
        for field in ("--symptom-kind", "--witness tests/", "--scope", "--head"):
            self.assertIn(field, hint)
        for kind in rp.KINDS:
            self.assertIn(kind, hint)
        self.assertIn(" <id> ", rp.command_hint())

    def test_corps_d_un_defaut_porte_la_commande_une_fois(self):
        body = rp.creation_body("symptôme vu", "bug")
        self.assertTrue(body.startswith("symptôme vu\n\n"))
        self.assertEqual(body.count(rp.COMMAND), 1)
        self.assertEqual(rp.creation_body(body, "bug"), body)
        self.assertIn(rp.COMMAND, rp.creation_body("", "bug"))
        self.assertIn(rp.COMMAND, rp.creation_body(None, "bug"))

    def test_corps_hors_defaut_inchange(self):
        self.assertEqual(rp.creation_body("texte", "evolution"), "texte")
        self.assertEqual(rp.creation_body(None, "follow-up"), "")

    def test_lecture_en_echec_ne_rappelle_rien(self):
        class Broken:
            def query(self, *a, **k):
                raise RuntimeError("base indisponible")
        self.assertEqual(rp.missing_reminder(Broken(), 7, {"type": "bug"}), "")
        self.assertEqual(rp.missing_reminder(Broken(), "x", {"type": "bug"}), "")

    def test_gel_et_fusion_affichent_le_rappel(self):
        # le gel l'écrit en avertissement, sans refus ; les courriers de
        # fusion (feu direct, constat de PR fusionnée, file) le portent
        self.assertIn("reproduction_plan.missing_reminder(db, args.id)",
                      inspect.getsource(mesh_cli))
        self.assertEqual(inspect.getsource(fire).count("_plan_reminder(db, lot)"), 2)
        self.assertIn("reproduction_plan.missing_reminder(self.db, self.lot)",
                      inspect.getsource(land))


class DatabaseTest(PgTestCase):

    def lot(self, type_="bug", body=""):
        return work.add(self.db, title="lot", app="ameesh", type=type_,
                        body=body, actor="auteur")["id"]

    def body(self, lot):
        return self.db.query("SELECT body FROM work_items WHERE id = %s",
                             (lot,))[0]["body"] or ""

    def test_creation_d_un_defaut_porte_la_commande(self):
        bug = self.lot("bug", "le symptôme")
        self.assertTrue(self.body(bug).startswith("le symptôme"))
        self.assertIn(rp.COMMAND, self.body(bug))
        evo = self.lot("evolution", "le besoin")
        self.assertEqual(self.body(evo), "le besoin")

    def test_rappel_tant_que_le_plan_manque(self):
        bug = self.lot()
        reminder = rp.missing_reminder(self.db, bug)
        self.assertIn("ameesh work reproduction-plan %d " % bug, reminder)
        self.assertIn(" Reminder: ", fire._plan_reminder(self.db, bug))
        item = work.get(self.db, bug)
        plan = rp.build_plan(lot=bug, symptom_kind="error",
                             witness="tests/test_x.py::Classe::test_cas",
                             scope=["src/ameesh/x.py"], head=HEAD)
        rp.deposit(self.db, item, plan, actor="auteur")
        self.assertEqual(rp.missing_reminder(self.db, bug), "")
        self.assertEqual(fire._plan_reminder(self.db, bug), "")

    def test_aucun_rappel_hors_defaut(self):
        self.assertEqual(rp.missing_reminder(self.db, self.lot("evolution")), "")
        self.assertEqual(rp.missing_reminder(self.db, 999999999), "")


if __name__ == "__main__":
    unittest.main()
