# SPDX-License-Identifier: AGPL-3.0-only
"""#10369 : la prise spontanée respecte l'hôte d'un lot lié à un hôte, et un
lot rendu deux fois après une prise spontanée attend une attribution
nominative (constat #10365 : cinq prises/rendus en 4 min par un autre hôte)."""
from __future__ import annotations

import unittest

from ameesh import backlog, take_refusals, work

from .test_l165_prise_lots import _Lots


class LotLieAUnHoteTest(unittest.TestCase):
    REGISTRE = [{"name": "a", "host": "ag2"}, {"name": "b", "host": "ag3"}]

    def test_capacite_exigee(self):
        item = {"required_capabilities": ["host:AG2", "propose"]}
        self.assertEqual(backlog.bound_hosts(item), {"ag2"})
        self.assertEqual(backlog._required(item), {"propose"})

    def test_titre_pour_un_hote_du_registre_seulement(self):
        lie = {"title": "Ménage disque (hôte : ag2)"}
        self.assertEqual(backlog.bound_hosts(lie, self.REGISTRE), {"ag2"})
        self.assertEqual(backlog.bound_hosts({"title": "host: ag3, ménage"},
                                             self.REGISTRE), {"ag3"})
        # une faute de frappe ou un mot ordinaire ne fige pas le lot
        self.assertEqual(backlog.bound_hosts({"title": "Hôte : panne du runner"},
                                             self.REGISTRE), set())
        self.assertEqual(backlog.bound_hosts({"title": "l'hôte d'un lot"},
                                             self.REGISTRE), set())
        self.assertEqual(backlog.bound_hosts(lie), set())

    def test_fits_exige_l_hote(self):
        item = {"required_capabilities": ["host:ag2"]}
        agent = {"name": "a", "capabilities": ["propose"], "host": "ag3"}
        self.assertFalse(backlog.fits(item, agent, others=self.REGISTRE))
        self.assertTrue(backlog.fits(item, dict(agent, host="ag2"), others=self.REGISTRE))


class PriseSelonHoteTest(_Lots):
    def test_lot_lie_n_est_pris_que_par_un_agent_de_l_hote(self):
        self.agent("ailleurs1", team="nexlink", host="ag3")
        lot = self.lot("ménage disque", priority=1)
        self.db.execute("UPDATE work_items SET required_capabilities = '{host:ag2}'"
                        " WHERE id = %s", (lot["id"],))
        self.assertEqual(self.take(), [])
        self.agent("local1", team="nexlink", host="ag2")
        taken = self.take()
        self.assertEqual([(t["item"]["id"], t["agent"]) for t in taken],
                         [(lot["id"], "local1")])

    def test_titre_lie_au_hote_du_registre(self):
        self.agent("ailleurs1", team="nexlink", host="ag3")
        self.agent("local1", team="nexlink", host="ag2", since_s=600 * 3)
        lot = self.lot("ménage disque (hôte : ag2)")
        self.assertEqual([t["agent"] for t in self.take()], ["local1"])
        self.assertEqual(work.get(self.db, lot["id"])["assignee"], "local1")


class RenduHorsPorteeTest(_Lots):
    def _prend_et_rend(self, lot_id, name):
        # un preneur neuf par prise, comme au constat (le courrier de prise
        # non lu occupe le précédent)
        self.agent(name, team="nexlink")
        taken = self.take()
        self.assertEqual([(t["item"]["id"], t["agent"]) for t in taken], [(lot_id, name)])
        work.return_to_queue(self.db, lot_id, actor=name, cfg=self.cfg,
                             reason="hors portée")

    def test_deux_rendus_sortent_le_lot_jusqu_a_l_attribution_nominative(self):
        lot = self.lot("hors portée")
        self._prend_et_rend(lot["id"], "claude1")
        self._prend_et_rend(lot["id"], "claude2")
        self.agent("claude3", team="nexlink")
        self.assertEqual(self.take(), [])
        rows = {row["id"]: row for row in take_refusals.explain(
            self.cfg, self.db, now=self.now)}
        self.assertEqual(rows[lot["id"]]["reason"], "returned")
        self.assertFalse(rows[lot["id"]]["startable"])
        # l'attribution nominative remet le compte à zéro
        work.assign(self.db, lot["id"], "human:proprio")
        work.return_to_queue(self.db, lot["id"], actor="human:proprio", cfg=self.cfg)
        self.assertEqual([t["item"]["id"] for t in self.take()], [lot["id"]])

    def test_rendu_du_balayage_d_en_cours_ne_compte_pas(self):
        lot = self.lot("rendu par le balayage")
        self._prend_et_rend(lot["id"], "claude1")
        self.agent("claude2", team="nexlink")
        self.assertEqual([t["agent"] for t in self.take()], ["claude2"])
        self.db.execute("UPDATE work_items SET assignee = NULL WHERE id = %s", (lot["id"],))
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, 'intake', %s, 'ameesh')",
            (lot["id"], "returned to the queue by ameesh (§4: 3 lots in build, at most 2"
                        " kept) — least recently active"))
        self.assertEqual(backlog.spontaneous_returns(
            backlog.storage.of(self.db).work, [lot["id"]]), {lot["id"]: 1})
        self.agent("claude3", team="nexlink")
        self.assertEqual([t["item"]["id"] for t in self.take()], [lot["id"]])


if __name__ == "__main__":
    unittest.main()
