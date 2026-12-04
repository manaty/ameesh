# SPDX-License-Identifier: AGPL-3.0-only
"""#9813 : l'attente « merge » d'un lot dont le dépôt est hors train.

Constat manaty/ameesh#7109 (point 3) : #9808, PR dans manaty/manaty-its
(`land: off`, `packets: false`), restait sur « merge (executor not
designated) ». Un dépôt déclaré sans paquet a un exécutant déclaré : l'auteur,
au feu du pilote (§2 sensible) ; sans assigné, l'attente le dit. Un dépôt du
train garde son attente inchangée.
"""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import lot_class, plan, stagnation, work

from .support import PgTestCase

A = "a" * 40
ITS = {"repo": "/srv/manaty-its", "github": "manaty/manaty-its", "target": "main",
       "land": "off", "packets": False}
NEXLINK = {"repo": "/srv/nexlink", "github": "manaty/nexlink", "target": "develop",
           "land": "local", "gates": ["true"]}
ITEM = {"id": 9808, "state": "qa", "branch": "agent/deepseek2-9808-sigterm",
        "branch_target": "main", "issue_ref": "manaty/nexlink#5023", "app": "nexlink",
        "assignee": "deepseek2"}


def _cfg(**projects):
    return types.SimpleNamespace(radar={"projects": projects},
                                 github={"projects": {"ameesh": "manaty/ameesh",
                                                      "nexlink": "manaty/nexlink"}})


def _freeze(repo: str = "manaty/manaty-its") -> dict:
    note = "B corrigé" + ("\nameesh-freeze-repo: %s" % repo if repo else "")
    return {"kind": "frozen", "sha": A, "actor": "deepseek2", "at_ts": 1.0, "id": 1,
            "note": note}


MERGE = {"what": "merge", "who": None, "label": "merge (executor not designated)"}


class HorsTrainTest(unittest.TestCase):

    def test_le_gel_dans_un_depot_hors_train_nomme_l_auteur(self):
        repo = stagnation.outside_train(ITEM, [_freeze()], _cfg(its=ITS, nexlink=NEXLINK))
        self.assertEqual(repo, "manaty/manaty-its")
        out = stagnation.outside_train_merge(dict(MERGE), ITEM, repo)
        self.assertEqual(out["who"], "deepseek2")
        self.assertEqual(out["outside_train"], "manaty/manaty-its")
        self.assertIn("merge by deepseek2", out["label"])
        self.assertIn("outside the train", out["label"])
        self.assertNotIn("not designated", out["label"])

    def test_sans_assigne_le_refus_est_nomme(self):
        item = dict(ITEM, assignee="")
        out = stagnation.outside_train_merge(dict(MERGE), item, "manaty/manaty-its")
        self.assertIsNone(out["who"])
        self.assertIn("outside the train", out["label"])
        self.assertIn("no author assigned", out["label"])
        self.assertNotIn("not designated", out["label"])

    def test_un_depot_du_train_reste_inchange(self):
        cases = {
            "gel dans nexlink": (ITEM, [_freeze("manaty/nexlink")], _cfg(its=ITS, nexlink=NEXLINK)),
            "sans déclaration": (ITEM, [_freeze()], _cfg(nexlink=NEXLINK)),
            "packets vrai": (ITEM, [_freeze()], _cfg(its=dict(ITS, packets=True))),
            "autre cible": (dict(ITEM, branch_target="develop"), [_freeze()], _cfg(its=ITS)),
            "sans cible": (dict(ITEM, branch_target=""), [_freeze()], _cfg(its=ITS)),
            "sans configuration": (ITEM, [_freeze()], None),
        }
        for name, (item, marks, cfg) in cases.items():
            with self.subTest(name):
                repo = stagnation.outside_train(item, marks, cfg)
                self.assertEqual(repo, "")
                self.assertEqual(stagnation.outside_train_merge(dict(MERGE), item, repo), MERGE)

    def test_sans_marque_le_depot_du_lot_fait_foi(self):
        item = dict(ITEM, issue_ref="manaty/manaty-its#5")
        self.assertEqual(stagnation.outside_train(item, [], _cfg(its=ITS)), "manaty/manaty-its")

    def test_un_executant_deja_nomme_ou_une_autre_attente_ne_bougent_pas(self):
        named = dict(MERGE, who="pilote", label="merge by pilote")
        self.assertEqual(stagnation.outside_train_merge(named, ITEM, "manaty/manaty-its"), named)
        verdict = {"what": "verdict", "who": None, "label": "x"}
        self.assertEqual(stagnation.outside_train_merge(verdict, ITEM, "manaty/manaty-its"),
                         verdict)
        canon = dict(MERGE, canon=True)
        self.assertEqual(stagnation.outside_train_merge(canon, ITEM, "manaty/manaty-its"), canon)

    def test_la_declaration_est_lue_une_fois_par_depot_et_cible(self):
        memo: dict = {}
        cfg = _cfg(its=ITS)
        with mock.patch("ameesh.packet_guard.without_packet",
                        return_value="github.com/manaty/manaty-its") as read:
            for _ in range(3):
                stagnation.outside_train(ITEM, [_freeze()], cfg, memo=memo)
        read.assert_called_once()


class VueHorsTrainTest(PgTestCase):
    """La vue groupée (`plan.annotate`, work list/show) nomme l'exécutant."""

    def setUp(self) -> None:
        super().setUp()
        self.register("deepseek2", "deepseek", cwd=self.tmp)
        item = work.add(self.db, title="sigterm", app="nexlink", assignee="deepseek2")
        self.lot = int(item["id"])
        work.move(self.db, self.lot, "build", actor="deepseek2")
        work.move(self.db, self.lot, "qa", actor="deepseek2")
        work.milestone(self.db, self.lot, "frozen", sha=A, actor="deepseek2")

    def _annotate(self, issue_ref: str, cfg) -> dict:
        self.db.execute("UPDATE work_items SET issue_ref = %s, branch_target = 'main'"
                        " WHERE id = %s", (issue_ref, self.lot))
        rows = [r for r in work.list_items(self.db, limit=10) if int(r["id"]) == self.lot]
        with mock.patch.object(lot_class, "of_lot", return_value={
                "lot": self.lot, "class": lot_class.LIGHT, "doubt": False,
                "why": "test", "files": []}):
            plan.annotate(self.db, rows, cfg=cfg)
        return rows[0]["waiting_for"]

    def test_depot_hors_train(self):
        wait = self._annotate("manaty/manaty-its#5", _cfg(its=ITS, nexlink=NEXLINK))
        self.assertEqual((wait["what"], wait["who"]), ("merge", "deepseek2"))
        self.assertIn("outside the train", wait["label"])

    def test_depot_du_train_inchange(self):
        wait = self._annotate("manaty/nexlink#5", _cfg(its=ITS, nexlink=NEXLINK))
        self.assertEqual(wait, {"what": "merge", "who": None,
                                "label": "merge (executor not designated)"})


if __name__ == "__main__":
    unittest.main()
