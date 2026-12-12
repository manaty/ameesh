# SPDX-License-Identifier: AGPL-3.0-only
"""#10366 (manaty/ameesh#7468) : un lot `validated` dont le relevé constate
le contenu dans la cible (fermeture retenue, critère non vérifié) n'occupe
plus son empreinte, `footprint --release` l'accepte sans rien écrire, et son
attente est la mesure du critère par l'assigné, pas « merge »."""
from __future__ import annotations

import time
import unittest

from ameesh import stagnation, storage, work, work_footprints as fp

from .test_4173_empreinte import _Empreintes

WITHHELD = ("contenu fusionné, fermeture retenue : critère d'acceptation non "
            "vérifié : 2 runs sous 30 min — main (git-merge 0123456789ab)")


class _Retenue(_Empreintes):
    def freeze(self, item):
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', 'abc123', 'test', '')", (item["id"],))

    def validated(self):
        premier = self.lot("fusionné, critère dû", branch="lot/1-x")
        second = self.lot("voisin")
        self.footprint(premier, "src/a.py")
        self.footprint(second, "src")
        self.db.execute("UPDATE work_items SET state = 'validated', assignee = 'claude1'"
                        " WHERE id = %s", (premier["id"],))
        self.freeze(premier)
        return premier, second

    def overlapping(self, item):
        return storage.of(self.db).work_footprints.overlapping(item["id"])


class OccupationTest(_Retenue):
    def test_contenu_fusionne_libere_l_empreinte_un_regel_la_reprend(self):
        self.agent("claude1", team="nexlink")
        premier, second = self.validated()
        # négatif : validated sans constat de fusion, il occupe encore
        self.assertTrue(self.overlapping(second))
        with self.assertRaises(work.WorkError):
            fp.release(self.db, self.cfg, premier["id"], actor="claude1")

        work.note(self.db, premier["id"], WITHHELD, actor="ameesh")
        self.assertEqual(self.overlapping(second), [])
        self.assertFalse(storage.of(self.db).work_footprints.occupies(premier["id"]))
        out = fp.release(self.db, self.cfg, premier["id"], actor="claude1")
        self.assertFalse(out["released"])
        self.assertIn("content merged", out["reason"])
        after = work.get(self.db, premier["id"])
        self.assertEqual((after["state"], after["assignee"]), ("validated", "claude1"))

        # un regel après le constat : du travail reprend sur la branche
        time.sleep(0.01)
        self.freeze(premier)
        self.assertTrue(self.overlapping(second))

    def test_constat_d_un_gel_anterieur_ne_libere_pas(self):
        premier, second = self.validated()
        work.note(self.db, premier["id"], WITHHELD, actor="ameesh")
        time.sleep(0.01)
        self.freeze(premier)
        self.assertTrue(self.overlapping(second))

    def test_hors_validated_la_note_ne_libere_pas(self):
        premier, second = self.validated()
        work.note(self.db, premier["id"], WITHHELD, actor="ameesh")
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s",
                        (premier["id"],))
        self.assertTrue(self.overlapping(second))


class AttenteTest(_Retenue):
    def describe(self, item):
        return stagnation.describe(self.db, [work.get(self.db, item["id"])])[
            int(item["id"])]["waiting"]

    def test_retenue_critere_attend_la_mesure_de_l_assigne(self):
        self.agent("claude1", team="nexlink")
        premier, _second = self.validated()
        self.assertEqual(self.describe(premier)["what"], "merge")
        work.note(self.db, premier["id"], WITHHELD, actor="ameesh")
        waiting = self.describe(premier)
        self.assertEqual((waiting["what"], waiting["who"]), ("criterion", "claude1"))
        self.assertIn("acceptance criterion check by claude1", waiting["label"])
        # une note « critère vérifié » sans mesure ne lève rien (#10203)
        work.note(self.db, premier["id"], "critère vérifié : …", actor="claude1")
        self.assertEqual(self.describe(premier)["what"], "criterion")
        work.note(self.db, premier["id"], "critère vérifié : 2 runs à 28 min",
                  actor="claude1")
        self.assertEqual(self.describe(premier)["what"], "merge")


class WaitingRegleTest(unittest.TestCase):
    def test_waiting_et_criterion_wait(self):
        item = {"id": 1, "state": "validated", "assignee": "dev-a"}
        jalons = {"last_frozen": 100.0}
        notes = [{"created_ts": 200.0, "note": WITHHELD}]
        at = stagnation.criterion_wait(notes, jalons)
        self.assertEqual(at, 200.0)
        self.assertEqual(stagnation.waiting(item, jalons, criterion_withheld=at)["what"],
                         "criterion")
        # avant le dernier gel, ou sans gel : aucune retenue
        self.assertIsNone(stagnation.criterion_wait(notes, {"last_frozen": 300.0}))
        self.assertIsNone(stagnation.criterion_wait(notes, {"last_frozen": None}))
        self.assertEqual(stagnation.waiting(item, jalons)["what"], "merge")


if __name__ == "__main__":
    unittest.main()
