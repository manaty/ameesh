# SPDX-License-Identifier: AGPL-3.0-only
"""#11506 — la prise automatique (L165) ne s'arrête plus à un plafond fixe de
6 lots par heure quand le mesh a plus d'agents preneurs ; le journal des
refus nomme le plafond horaire au lieu de « prêt mais non pris ».

Constat du 30/12 : 11 lots démarrables créés à 02:34Z, 11 agents au repos,
6 prises L165 déjà faites dans l'heure glissante — les lots ont été pris un
par un à mesure que la fenêtre glissait (02:52, 02:53, 03:21, 03:40…), et
l'alerte SLO de prise est partie avant."""
from __future__ import annotations

import unittest

from ameesh import backlog, take_refusals, work

from .test_8119_take_refusals import Base as RefusalBase
from .test_l119_backlog import HEURE
from .test_l804_prise_executeur import _Lots


def _prises_passees(test, n):
    """`n` prises L165 dans l'heure glissante, sur un lot fermé depuis."""
    ancien = work.add(test.db, title="déjà pris", app="nexlink")
    for index in range(n):
        work.note(test.db, ancien["id"], "%s par autre%d, au repos"
                  % (backlog.LOT_TAKE_NOTE, index), actor="ameesh")
    work.close(test.db, ancien["id"], abandoned=True)


class PlafondParAgentTest(_Lots):
    def test_le_plafond_grandit_avec_les_agents_preneurs(self):
        noms = ["a%d" % index for index in range(8)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        lots = [self.lot("lot %d" % index) for index in range(2)]
        _prises_passees(self, backlog.DEFAULT_LOT_MAX_PER_HOUR)
        # 6 prises dans l'heure, 8 agents preneurs : la place reste
        out = self.take(set(noms))
        self.assertEqual(sorted(t["item"]["id"] for t in out),
                         sorted(lot["id"] for lot in lots))

    def test_le_plafond_fixe_seul_quand_l_elargissement_est_coupe(self):
        noms = ["a%d" % index for index in range(8)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        lot = self.lot("lot")
        _prises_passees(self, backlog.DEFAULT_LOT_MAX_PER_HOUR)
        self.assertEqual(self.take(set(noms), lot_per_agent_per_hour=0), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

    def test_le_plafond_borne_toujours_le_mesh(self):
        noms = ["a%d" % index for index in range(8)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        lot = self.lot("lot")
        _prises_passees(self, len(noms))
        self.assertEqual(self.take(set(noms)), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

    def test_lot_cap_for(self):
        relevé = [{"name": "a"}, {"name": "b"}, {"name": "o"},
                  {"name": "e", "ephemeral": True}, {"name": "r", "retired_ts": 1.0},
                  {"name": "s", "mode": "attach"}]
        self.assertEqual(backlog.lot_takers(relevé, skip={"o"}), 2)
        self.assertEqual(backlog.lot_cap_for(6, 1.0, relevé), 6)
        self.assertEqual(backlog.lot_cap_for(1, 1.0, relevé), 3)
        self.assertEqual(backlog.lot_cap_for(1, 0.5, relevé), 2)
        self.assertEqual(backlog.lot_cap_for(1, 0, relevé), 1)


class MotifPlafondTest(RefusalBase):
    def test_le_plafond_horaire_est_nomme(self):
        self.agent("dev1")
        lot = self.lot("prêt")
        row = self.row(take_refusals.explain(self.cfg, self.db, now=self.now), lot["id"])
        self.assertEqual(row["reason"], "ready")
        _prises_passees(self, backlog.DEFAULT_LOT_MAX_PER_HOUR)
        row = self.row(take_refusals.explain(self.cfg, self.db, now=self.now), lot["id"])
        self.assertEqual(row["reason"], "rate")
        self.assertIn("L165", row["detail"])
        self.assertIn("plafond %d" % backlog.DEFAULT_LOT_MAX_PER_HOUR, row["detail"])
        self.assertTrue(row["startable"])


if __name__ == "__main__":
    unittest.main()
