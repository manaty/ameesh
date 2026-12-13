# SPDX-License-Identifier: AGPL-3.0-only
"""#10418 — un panier ouvert va dès sa création à un agent réveillable au repos.

Constat de l'auditeur (13/12) : depuis #10379, chaque panier (#10413, #10417…)
attendait jusqu'à une heure le geste du pilote, « assigner les paniers »,
pendant que 5 à 14 agents dormaient. Témoins : panier libre et agent au repos
→ assigné ; panier retenu par l'empreinte → non assigné ; aucun agent au repos
→ inchangé ; préférence au forfait qui perd le plus au reset.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import backlog, basket_assign, registry, storage, work

from .test_2584_backlog_panier import _Base

PATH = "src/ameesh/storage/interface.py"


class RankTest(unittest.TestCase):
    def test_le_forfait_qui_perd_le_plus_puis_le_moins_charge(self):
        losses = basket_assign.harness_losses([
            {"harness": "claude", "account": "a", "lost": 0.94},
            {"harness": "claude", "account": "b", "lost": 0.2},
            {"harness": "codex", "account": "c", "lost": 0.5},
            {"harness": "codex", "account": "d", "lost": 0.99, "stale": True},
            {"harness": "deepseek", "account": None, "lost": None}])
        self.assertEqual(losses, {"claude": 0.94, "codex": 0.5})
        rows = [{"name": "ds", "harness": "deepseek"},
                {"name": "cx", "harness": "codex"},
                {"name": "cl2", "harness": "claude"},
                {"name": "cl1", "harness": "claude"}]
        ranked = basket_assign.rank(rows, losses=losses,
                                    builds={"cl2": 1, "cl1": 0})
        self.assertEqual([row["name"] for row in ranked], ["cl1", "cl2", "cx", "ds"])
        # sans jauge lisible : le moins chargé d'abord
        ranked = basket_assign.rank(rows, losses={}, builds={"ds": 1, "cl2": 1, "cl1": 1})
        self.assertEqual(ranked[0]["name"], "cx")


class AssignAtCreationTest(_Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(work, "build_limit", return_value=2)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("ameesh.auditor.load_all", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        # sans canon, un verdict de rôle inconnu vaut critique (fail-safe) :
        # les agents du banc ne sont ni pilotes ni auditeurs
        patcher = mock.patch("ameesh.sous_utilisation.critical_verdict",
                             return_value=(False, False))
        patcher.start()
        self.addCleanup(patcher.stop)
        # le projet est connu par un lot (`work_projects.creation_project`)
        known = self.lot("projet connu")
        self.db.execute("UPDATE work_items SET state = 'validated', assignee = 'devb0' WHERE id = %s",
                        (int(known["id"]),))

    def idle(self, name, harness="deepseek"):
        registry.upsert(self.db, name, harness=harness, host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET status = 'idle', team = 'ameesh',"
            " lease_owner = %s, lease_expires_at = now() + interval '1 hour',"
            " responsible = 'human:proprio',"
            " roles = ARRAY['implementation']::text[],"
            " status_since = now() - interval '2 hours',"
            " last_turn_at = now() - interval '2 hours' WHERE name = %s",
            ("runner-%s@h" % name, name))

    def basket(self, **kw):
        kw.setdefault("estimate", "30m")
        return self.element("N : nommer la colonne", 10, **kw)

    def notes(self, ident):
        return [row["note"] for row in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (int(ident),))]

    def test_panier_libre_et_agent_au_repos_assigne(self):
        self.idle("dev1")
        item = self.basket()
        self.assertTrue(item["basket_opened"])
        self.assertEqual(item.get("assignee"), "dev1")
        self.assertEqual(work.get(self.db, item["id"])["assignee"], "dev1")
        self.assertTrue(any(("assigné à la création (#%d)" % item["id"]) in note
                            for note in self.notes(item["id"])))

    def test_une_ligne_ajoutee_a_un_panier_ouvert_ne_reassigne_pas(self):
        first = self.basket()
        self.idle("dev1")
        second = self.element("N : autre défaut", 10, estimate="30m")
        self.assertEqual(second["id"], first["id"])
        self.assertFalse(second.get("basket_opened"))
        self.assertIsNone(work.get(self.db, first["id"])["assignee"])

    def test_aucun_agent_au_repos_inchange(self):
        item = self.basket()
        self.assertIsNone(work.get(self.db, item["id"])["assignee"])

    def test_agent_en_pause_ou_auth_blocked_ecarte(self):
        self.idle("dev1")
        self.idle("dev2")
        self.db.execute("UPDATE agent_registry SET operator_paused = true,"
                        " operator_pause_reason = 'owner' WHERE name = 'dev1'")
        self.db.execute("UPDATE agent_registry SET status_text = 'auth_blocked: x'"
                        " WHERE name = 'dev2'")
        item = self.basket()
        self.assertIsNone(work.get(self.db, item["id"])["assignee"])

    def test_panier_retenu_par_empreinte_non_assigne(self):
        self.idle("dev1")
        holder = self.lot("tenant")
        self.db.execute("UPDATE work_items SET state = 'validated', assignee = 'devb0'"
                        " WHERE id = %s", (int(holder["id"]),))
        storage.of(self.db).work_footprints.replace(
            int(holder["id"]), "manual", [PATH], actor="test")
        with mock.patch("ameesh.work_footprints.analyze_for_creation",
                        return_value={"footprint": [PATH], "unknown": False,
                                      "status": "known"}), \
                mock.patch.object(backlog, "_record_impact"):
            item = self.basket(body="toucher %s" % PATH)
        self.assertIsNone(work.get(self.db, item["id"])["assignee"])

    def test_preference_au_forfait_sous_utilise(self):
        self.idle("ds1", harness="deepseek")
        self.idle("cl1", harness="claude")
        losses = [{"harness": "claude", "account": "a", "lost": 0.9}]
        with mock.patch("ameesh.debit.plan_losses", return_value=losses):
            item = self.basket()
        self.assertEqual(work.get(self.db, item["id"])["assignee"], "cl1")

    def test_une_panne_ne_fait_pas_tomber_la_creation(self):
        self.idle("dev1")
        with mock.patch.object(basket_assign, "candidates", side_effect=RuntimeError("x")):
            item = self.basket()
        self.assertIsNone(work.get(self.db, item["id"])["assignee"])


if __name__ == "__main__":
    unittest.main()

