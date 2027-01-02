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
    LOSSES = [{"harness": "claude", "account": "a", "lost": 0.94},
              {"harness": "claude", "account": "b", "lost": 0.2},
              {"harness": "codex", "account": "c", "lost": 0.5},
              {"harness": "codex", "account": "d", "lost": 0.99, "stale": True},
              {"harness": "deepseek", "account": None, "lost": None}]

    def test_la_perte_est_lue_par_compte(self):
        losses = basket_assign.account_losses(self.LOSSES)
        self.assertEqual(losses, {("claude", "a"): 0.94, ("claude", "b"): 0.2,
                                  ("codex", "c"): 0.5})

    def test_deux_comptes_du_meme_harnais_chacun_sa_perte(self):
        # B de cx2 : la perte du compte « a » (un autre humain) ne profite
        # pas à l'agent du compte « b » du même harnais
        losses = basket_assign.account_losses(self.LOSSES)
        rows = [{"name": "clb", "harness": "claude", "session_account": "b"},
                {"name": "cx", "harness": "codex", "session_account": "c"},
                {"name": "cla", "harness": "claude", "session_account": "a"},
                {"name": "ds", "harness": "deepseek"}]
        ranked = basket_assign.rank(rows, losses=losses, builds={})
        self.assertEqual([row["name"] for row in ranked], ["cla", "cx", "clb", "ds"])
        self.assertEqual(basket_assign.agent_loss(rows[0], losses), 0.2)

    def test_compte_inconnu_sans_preference_sauf_compte_par_defaut(self):
        losses = basket_assign.account_losses(self.LOSSES)
        self.assertEqual(basket_assign.agent_loss(
            {"name": "x", "harness": "claude"}, losses), 0.0)
        losses = basket_assign.account_losses(
            [{"harness": "claude", "account": None, "lost": 0.7}])
        self.assertEqual(basket_assign.agent_loss(
            {"name": "x", "harness": "claude"}, losses), 0.7)

    def test_a_perte_egale_le_moins_charge(self):
        rows = [{"name": "ds", "harness": "deepseek"},
                {"name": "cx", "harness": "codex"},
                {"name": "cl", "harness": "claude"}]
        ranked = basket_assign.rank(rows, losses={}, builds={"ds": 1, "cl": 1})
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
        # #11743 : un occupant validated est empilé d'office ; un occupant en qa retient encore
        self.db.execute("UPDATE work_items SET state = 'qa', assignee = 'devb0'"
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
        self.idle("cl0", harness="claude")
        self.idle("cl1", harness="claude")
        registry.set_session(self.db, "cl0", "s-cl0", "b")
        registry.set_session(self.db, "cl1", "s-cl1", "a")
        # « cl0 » passe avant « cl1 » à perte égale (nom) : seule la perte
        # de SON compte « a » fait choisir « cl1 »
        losses = [{"harness": "claude", "account": "a", "lost": 0.9},
                  {"harness": "claude", "account": "b", "lost": 0.1}]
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

