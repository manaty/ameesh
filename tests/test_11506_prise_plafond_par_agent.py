# SPDX-License-Identifier: AGPL-3.0-only
"""#11506 — la prise automatique (L165) ne s'arrête plus à un plafond global
de 6 lots par heure glissante : le plafond borne un passage et grandit avec
le nombre d'agents preneurs. Un second arrivage, après la fin des lots d'une
première vague, ne doit pas attendre l'expiration des prises dans l'heure.

Constat du 30/12 : 11 lots démarrables créés à 02:34Z, 11 agents au repos,
6 prises L165 déjà faites dans l'heure glissante — les lots ont été pris un
par un à mesure que la fenêtre glissait (02:52, 02:53, 03:21, 03:40…), et
l'alerte SLO de prise est partie avant."""
from __future__ import annotations

import time
import unittest

from ameesh import backlog, work

from .test_789_slo_alerts import _Base as _SloBase
from .test_l119_backlog import HEURE
from .test_l804_prise_executeur import _Lots


class PlafondParPassageTest(_Lots):
    def test_un_passage_prend_un_lot_par_agent_libre(self):
        # 8 agents preneurs, 8 lots : le plafond du passage (8) dépasse le
        # plafond fixe de 6 ; tous partent au même passage.
        noms = ["a%d" % index for index in range(8)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        lots = [self.lot("lot %d" % index) for index in range(8)]
        out = self.take(set(noms))
        self.assertEqual(sorted(t["item"]["id"] for t in out),
                         sorted(lot["id"] for lot in lots))

    def test_le_second_arrivage_est_pris_dans_l_heure(self):
        # #11506 (avis bloquant de ameesh-cx2) : 11 preneurs, 11 prises,
        # leurs lots terminés et les agents de nouveau libres — un nouveau
        # lot part au passage suivant, sans attendre l'expiration des prises.
        noms = ["a%d" % index for index in range(11)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        premiers = [self.lot("premier %d" % index) for index in range(11)]
        out = self.take(set(noms))
        self.assertEqual(len(out), 11)
        self.assertEqual(sorted(t["item"]["id"] for t in out),
                         sorted(lot["id"] for lot in premiers))
        for lot in premiers:
            work.close(self.db, lot["id"], abandoned=True, force="test")
        # les courriers de prise sont lus par les agents, revenus au repos
        self.db.execute("UPDATE agent_mailbox SET delivered_at = now()"
                        " WHERE delivered_at IS NULL")
        second = self.lot("second arrivage")
        out = self.take(set(noms))
        self.assertEqual([t["item"]["id"] for t in out], [second["id"]])
        self.assertEqual(work.get(self.db, second["id"])["assignee"],
                         out[0]["agent"])

    def test_les_lots_en_attente_ne_bloquent_pas_le_second_arrivage(self):
        # Un lot passé en qa n'occupe plus son agent (L165b) : la prise ne
        # compte pas une prise passée dont le lot attend un autre.
        noms = ["a%d" % index for index in range(4)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        premiers = [self.lot("premier %d" % index) for index in range(4)]
        self.assertEqual(len(self.take(set(noms))), 4)
        for lot in premiers:
            self.db.execute("UPDATE work_items SET state = 'waiting_human' WHERE id = %s",
                            (lot["id"],))
        self.db.execute("UPDATE agent_mailbox SET delivered_at = now()"
                        " WHERE delivered_at IS NULL")
        second = self.lot("second arrivage")
        out = self.take(set(noms))
        self.assertEqual([t["item"]["id"] for t in out], [second["id"]])

    def test_le_plafond_fixe_borne_le_passage_sans_memoire_d_heure(self):
        noms = ["a%d" % index for index in range(8)]
        for nom in noms:
            self.agent(nom, team="nexlink", since_s=2 * HEURE)
        lots = [self.lot("lot %d" % index) for index in range(8)]
        out = self.take(set(noms), lot_max_per_hour=6, lot_per_agent=0)
        self.assertEqual(len(out), 6)
        # le passage suivant n'hérite pas de l'heure : les 2 lots restants
        # partent aussitôt, aux agents encore libres
        out2 = self.take(set(noms), lot_max_per_hour=6, lot_per_agent=0)
        self.assertEqual(len(out2), 2)
        self.assertEqual({t["item"]["id"] for t in out + out2},
                         {lot["id"] for lot in lots})

    def test_lot_cap_for(self):
        relevé = [{"name": "a"}, {"name": "b"}, {"name": "o"},
                  {"name": "e", "ephemeral": True}, {"name": "r", "retired_ts": 1.0},
                  {"name": "s", "mode": "attach"}]
        self.assertEqual(backlog.lot_takers(relevé, skip={"o"}), 2)
        self.assertEqual(backlog.lot_takers(relevé), 3)
        self.assertEqual(backlog.lot_cap_for(6, 1.0, relevé), 6)
        self.assertEqual(backlog.lot_cap_for(1, 1.0, relevé), 3)
        self.assertEqual(backlog.lot_cap_for(1, 0.5, relevé), 2)
        self.assertEqual(backlog.lot_cap_for(1, 0, relevé), 1)


class AlertePriseNommeL165Test(_SloBase):
    """#11506 (avis bloquant de ameesh-cx2) : l'alerte SLO de prise d'un lot
    sans porteur nomme le cycle de prise automatique (L165) comme cause ;
    rien ne garantit qu'il précède l'alerte s'il est retardé ou ne tourne pas."""

    def test_signal_assigned_nomme_le_cycle_l165_comme_cause(self):
        lot = work.add(self.db, title="sans porteur", app="nexlink")
        self.db.execute(
            "UPDATE work_items SET created_at = now() - make_interval(secs => %s)"
            " WHERE id = %s", (2 * HEURE, lot["id"]))
        self.db.execute(
            "UPDATE work_item_events SET created_at = now() - make_interval(secs => %s)"
            " WHERE work_item_id = %s", (2 * HEURE, lot["id"]))
        self.now = time.time()
        alerts = [a for a in self.slo()
                  if a.get("lot") == lot["id"] and a.get("step") == "signal_assigned"]
        self.assertEqual(len(alerts), 1, alerts)
        alert = alerts[0]
        self.assertEqual(alert.get("auto_take_cycle"), "L165")
        self.assertIn("cause: automatic take cycle (L165)", alert["detail"])
        out = self.briefs(alert)
        self.assertTrue(out)
        for text in out.values():
            self.assertIn("cause: automatic take cycle (L165)", text)


if __name__ == "__main__":
    unittest.main()
