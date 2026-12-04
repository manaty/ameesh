# SPDX-License-Identifier: AGPL-3.0-only
"""#9774 : table de référence v2 (`ameesh-estimate-reference/2`), produite
par le moteur d'estimation (#9771) et publiée par maillage : effort, délai et
coût p50/p80 par type et par exécutant, avec l'effectif de chaque groupe.

Fini quand : table v2 publiée sur la base de test, lecture v1 non cassée,
alerte `estimate_bias` conservée. Tests sans base (observation, construction,
lecture), puis sur Postgres réel (publication, `work show`, `work add`,
alerte, table v1 encore lisible).
"""
from __future__ import annotations

import json
import unittest

from ameesh import estimates, exploitation, registry, storage, work

from .support import PgTestCase

NOW = 1_800_000_000.0


def _obs(i, *, type_="evolution", app="ameesh", model="opus-5.5", effort="high",
         assignee="dev1", agent=30.0, delay_min=120.0, usd=1.5):
    created = NOW - delay_min * 60
    return {"id": i, "app": app, "workstream": None, "type": type_,
            "change_size": "m", "assignee": assignee, "created_ts": created,
            "started_ts": created + 600, "delivered_ts": NOW,
            "delivery_minutes": None, "agent_minutes": agent,
            "review_minutes": 10.0, "ci_minutes": 5.0, "human_minutes": 0.0,
            "cost_usd": usd, "model": model, "effort": effort}


class ObservationTest(unittest.TestCase):

    def test_agent_humain_et_trous(self):
        o = estimates.observation(_obs(1, delay_min=90))
        self.assertEqual((o["project"], o["profile"], o["effort_minutes"]),
                         ("ameesh", "opus-5.5/high", 30.0))
        self.assertEqual((o["delay_minutes"], o["assignment_minutes"]), (90.0, 10.0))
        self.assertIsNone(o["delivery_minutes"])
        # un humain : son profil, jamais un couple modèle/effort
        self.assertEqual(estimates.observation(
            _obs(2, assignee="human:ana", model=None, effort=None))["profile"],
            "human:ana")
        # aucun tour de l'auteur : profil inconnu, pas inventé
        self.assertEqual(estimates.observation(
            _obs(3, model=None, effort=None))["profile"], "?")
        # effort absent du tour : le trou reste visible
        self.assertEqual(estimates.observation(_obs(4, effort=None))["profile"],
                         "opus-5.5/?")


class BuildV2Test(unittest.TestCase):

    def setUp(self) -> None:
        self.obs = ([_obs(i, agent=10.0 * i, delay_min=60.0 * i) for i in range(1, 6)]
                    + [_obs(10 + i, model="deepseek", effort="max") for i in range(2)]
                    + [_obs(20 + i, assignee="human:ana", model=None, effort=None)
                       for i in range(5)]
                    + [_obs(30 + i, type_="fix", app="nexlink") for i in range(5)])
        self.v1_rows = [{"id": 1, "type": "evolution", "change_size": "m",
                         "assignee": "dev1", "started_ts": NOW - 600,
                         "merged_ts": NOW, "estimate_minutes": 100,
                         "estimate_by": "orch", "late": False}]
        self.body = estimates.build_reference_v2(
            self.v1_rows, {}, self.obs, mesh={"identity": "mesh:x", "name": "manaty"},
            now=NOW)

    def test_v1_conservee(self):
        v1 = estimates.build_reference(self.v1_rows, {}, now=NOW)
        b = self.body
        self.assertEqual(b["schema"], "ameesh-estimate-reference/2")
        for key in ("groups", "estimators", "bias", "min_lots", "bias_range",
                    "delivered", "measured"):
            self.assertEqual(b[key], v1[key], key)
        # la lecture v1 trouve toujours son groupe dans une table v2
        self.assertEqual(estimates.lookup(dict(b, min_lots=1), type="evolution")["lots"], 1)

    def test_tables_par_type_et_executant(self):
        engine = self.body["engine"]
        self.assertEqual(engine["levels"], ["type", "type,profile", "project,type",
                                            "project,type,profile"])
        self.assertEqual(engine["observations"], 17)
        by_type = {r["type"]: r for r in engine["tables"]["type"]}
        evo = by_type["evolution"]
        self.assertEqual((evo["lots"], evo["effort"]["samples"],
                          evo["delay"]["samples"], evo["cost"]["samples"]),
                         (12, 12, 12, 12))
        self.assertIn("p80", evo["effort"])
        self.assertIn("review", evo["stages"])
        prof = {r["profile"]: r for r in engine["tables"]["type,profile"]}
        self.assertEqual(prof["opus-5.5/high"]["effort"]["p50"], 30.0)
        self.assertFalse(prof["opus-5.5/high"]["effort"]["insufficient"])
        self.assertEqual(prof["deepseek/max"]["lots"], 2)
        self.assertTrue(prof["deepseek/max"]["effort"]["insufficient"])
        self.assertEqual(self.body["mesh"], {"identity": "mesh:x", "name": "manaty"})

    def test_aucun_groupe_personnel_publie(self):
        engine = self.body["engine"]
        for level, rows in engine["tables"].items():
            for row in rows:
                self.assertFalse(str(row.get("profile", "")).startswith("human:"), level)
        # type,profile et project,type,profile : un groupe chacun
        self.assertEqual(engine["private_groups_omitted"], 2)
        # le temps de la personne reste dans les groupes sans profil
        by_type = {r["type"]: r for r in engine["tables"]["type"]}
        self.assertEqual(by_type["evolution"]["lots"], 12)

    def test_lecture_v2_et_repli_par_grandeur(self):
        b = self.body
        found = estimates.lookup_v2(b, project="ameesh", type="evolution",
                                    profile="opus-5.5/high")
        self.assertEqual(found["effort"]["level"], "project,type,profile")
        self.assertEqual(found["effort"]["samples"], 5)
        # profil trop mince : on remonte au projet × type
        found = estimates.lookup_v2(b, project="ameesh", type="evolution",
                                    profile="deepseek/max")
        self.assertEqual(found["delay"]["level"], "project,type")
        self.assertEqual(found["delay"]["samples"], 12)
        # projet inconnu de la table : la table par type
        found = estimates.lookup_v2(b, project="tpk", type="fix")
        self.assertEqual((found["effort"]["level"], found["effort"]["group"]),
                         ("type", {"type": "fix"}))
        self.assertIsNone(estimates.lookup_v2(b, type="docs"))
        # une table v1 n'a pas de lecture v2
        self.assertIsNone(estimates.lookup_v2(
            estimates.build_reference(self.v1_rows, {}, now=NOW), type="evolution"))

    def test_libelles(self):
        p = dict(estimates.lookup_v2(self.body, project="ameesh", type="evolution"),
                 id=7, published_ts=NOW, published_by="auditeur", mesh="manaty")
        text = estimates.proposal_v2_label(p)
        self.assertIn("effort p50", text)
        self.assertIn("delay p50", text)
        self.assertIn("(ameesh, evolution, 12 lots)", text)
        self.assertIn("table #7 of", text)
        self.assertIn("mesh manaty", text)
        self.assertIn("none", estimates.proposal_v2_label(None))
        out = estimates.format_published({"id": 3, "body": self.body})
        self.assertIn("v2 (ameesh-estimate-reference/2, mesh manaty): 17 observation(s)",
                      out)
        self.assertIn("2 personal group(s) not published", out)

    def test_contenu_stable(self):
        again = estimates.build_reference_v2(
            self.v1_rows, {}, list(reversed(self.obs)),
            mesh={"identity": "mesh:x", "name": "manaty"}, now=NOW + 60)
        self.assertEqual(estimates._content(again), estimates._content(self.body))


class ReferenceV2PgTest(PgTestCase):

    def setUp(self) -> None:
        super().setUp()
        for name in ("orch", "dev1", "dev2", "dev3", "auditeur"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)

    def _deliver(self, lot_id, *, minutes, agent="dev1", model="opus-5.5", effort="high",
                 agent_minutes=None):
        work.assign(self.db, lot_id, agent)
        work.move(self.db, lot_id, "build")
        work.close_merged(self.db, lot_id, sha="abcdef1")
        at = float(self.db.query(
            "SELECT extract(epoch from now())::float8 AS at_epoch")[0]["at_epoch"])
        self.db.execute(
            "UPDATE work_items SET started_at = to_timestamp(%s) - make_interval(mins => %s),"
            "       created_at = to_timestamp(%s) - make_interval(mins => %s)"
            " WHERE id = %s", (at, int(minutes), at, int(minutes) + 30, int(lot_id)))
        self.db.execute(
            "UPDATE work_item_estimates SET at = to_timestamp(%s) - make_interval(mins => %s)"
            " WHERE work_item_id = %s", (at, int(minutes) + 5, int(lot_id)))
        self.db.execute(
            "UPDATE work_item_milestones SET at = to_timestamp(%s) WHERE work_item_id = %s"
            " AND kind = 'merged'", (at, int(lot_id)))
        self.db.execute(
            "INSERT INTO work_item_measures (work_item_id, started_at, merged_at,"
            " total_minutes, agent_minutes, review_minutes, human_minutes, ci_minutes,"
            " agent_source)"
            " VALUES (%s, to_timestamp(%s) - make_interval(mins => %s), to_timestamp(%s),"
            "         %s, %s, 0, 0, 1, 'turns')",
            (int(lot_id), at, int(minutes), at, minutes,
             minutes / 2 if agent_minutes is None else agent_minutes))
        for usd in (0.5, 0.25):
            self.db.execute(
                "INSERT INTO turn_costs (agent, harness, model, effort, usd, work_item_id)"
                " VALUES (%s, 'claude', %s, %s, %s, %s)",
                (agent, model, effort, usd, int(lot_id)))
        # un tour annulé ne compte ni dans le coût ni dans le profil
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, model, effort, usd, work_item_id,"
            " void_reason) VALUES (%s, 'claude', 'x', 'y', 9, %s, 'test')",
            (agent, int(lot_id)))

    def test_publication_v2_lecture_v1_et_alerte(self):
        for minutes in (20, 30, 40, 50, 60):
            lot = work.add(self.db, title="lot %d" % minutes, actor="orch",
                           estimate=minutes * 10, size="m", app="ameesh")
            self._deliver(lot["id"], minutes=minutes)

        rows = storage.of(self.db).work.estimate_observations(limit=100)
        self.assertEqual(len(rows), 5)
        row = rows[0]
        self.assertEqual((row["model"], row["effort"], row["cost_usd"]),
                         ("opus-5.5", "high", 0.75))
        self.assertIsNone(row["delivery_minutes"])

        proc = self.mesh("work", "estimates", "--publish", "--actor", "human:smichea",
                         "--mesh", "manaty")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("v2 (ameesh-estimate-reference/2, mesh manaty)", proc.stdout)
        ref = estimates.current_reference(self.db)
        body = ref["body"]
        self.assertEqual(body["schema"], "ameesh-estimate-reference/2")
        self.assertEqual(body["mesh"]["name"], "manaty")
        prof = {r["profile"]: r for r in body["engine"]["tables"]["type,profile"]}
        group = prof["opus-5.5/high"]
        self.assertEqual((group["lots"], group["effort"]["samples"],
                          group["cost"]["p50"]), (5, 5, 0.75))
        self.assertEqual(group["effort"]["p50"], 20.0)        # 10..30 min d'agent
        self.assertEqual(group["delay"]["p50"], 70.0)         # 40 + 30 d'attente

        # l'alerte estimate_bias vient toujours de la table publiée
        bias = [a for a in exploitation.alerts(self.cfg, self.db)
                if a["type"] == "estimate_bias"]
        self.assertEqual([(a["agent"], a["lot_count"]) for a in bias], [("orch", 5)])

        proc = self.mesh("work", "add", "--title", "neuf", "--actor", "orch",
                         "--estimate", "1h", "--size", "m", "--app", "ameesh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reference v2: effort p50 20 min", proc.stdout)
        new = [i for i in work.list_items(self.db) if i["title"] == "neuf"][0]
        shown = json.loads(self.mesh("work", "show", str(new["id"]), "--json").stdout)
        self.assertEqual(shown["estimate_reference_v2"]["delay"]["samples"], 5)
        self.assertEqual(shown["estimate_reference"]["lots"], 5)       # v1, même table
        self.assertIn("reference v2:", self.mesh("work", "show", str(new["id"])).stdout)

        # republier la même table n'écrit rien
        again = estimates.publish(self.db, actor="human:smichea", mesh_name="manaty")
        self.assertTrue(again["unchanged"])

        # transition : une table v1 publiée reste lisible, sans lecture v2
        v1 = estimates.build_reference(
            storage.of(self.db).work.estimate_history(app=None, limit=100), {})
        storage.of(self.db).work.publish_reference(v1, actor="auditeur")
        self.assertEqual(estimates.current_reference(self.db)["body"]["schema"],
                         "ameesh-estimate-reference/1")
        self.assertEqual(estimates.proposal(self.db, type="evolution", size="m")["lots"], 5)
        self.assertIsNone(estimates.proposal_v2(self.db, app="ameesh", type="evolution"))
        shown = json.loads(self.mesh("work", "show", str(new["id"]), "--json").stdout)
        self.assertIsNone(shown["estimate_reference_v2"])

    def test_lecture_par_executant_et_repli(self):
        # deux exécutants aux efforts bien distincts, cinq lots chacun
        for minutes in (20, 30, 40, 50, 60):
            lot = work.add(self.db, title="o%d" % minutes, actor="orch",
                           estimate=60, size="m", app="ameesh")
            self._deliver(lot["id"], minutes=minutes, agent_minutes=10)
            lot = work.add(self.db, title="d%d" % minutes, actor="orch",
                           estimate=60, size="m", app="ameesh")
            self._deliver(lot["id"], minutes=minutes, agent="dev2",
                          model="deepseek", effort="max", agent_minutes=100)
        self.assertEqual(estimates.assignee_profile(self.db, "dev2"), "deepseek/max")
        self.assertEqual(estimates.assignee_profile(self.db, "human:ana"), "human:ana")
        self.assertIsNone(estimates.assignee_profile(self.db, "dev3"))   # aucun tour
        self.assertIsNone(estimates.assignee_profile(self.db, None))
        estimates.publish(self.db, actor="human:smichea", mesh_name="manaty")

        # work add : le profil de l'assigné choisit son groupe
        proc = self.mesh("work", "add", "--title", "pour dev2", "--actor", "orch",
                         "--estimate", "1h", "--size", "m", "--app", "ameesh",
                         "--assignee", "dev2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("reference v2: effort p50 1 h 40 · p80 1 h 40 "
                      "(ameesh, evolution, deepseek/max, 5 lots)", proc.stdout)

        # work show : l'autre exécutant, l'autre groupe
        lot = work.add(self.db, title="pour dev1", actor="orch", estimate=60,
                       size="m", app="ameesh", assignee="dev1")
        shown = json.loads(self.mesh("work", "show", str(lot["id"]), "--json").stdout)
        ref = shown["estimate_reference_v2"]
        self.assertEqual((ref["effort"]["level"], ref["effort"]["p50"],
                          ref["effort"]["samples"]),
                         ("project,type,profile", 10.0, 5))
        self.assertEqual(ref["effort"]["group"]["profile"], "opus-5.5/high")
        self.assertIn("(ameesh, evolution, opus-5.5/high, 5 lots)",
                      self.mesh("work", "show", str(lot["id"])).stdout)

        # profil inconnu (aucun tour) : repli sur le projet × type
        lot = work.add(self.db, title="pour dev3", actor="orch", estimate=60,
                       size="m", app="ameesh", assignee="dev3")
        shown = json.loads(self.mesh("work", "show", str(lot["id"]), "--json").stdout)
        ref = shown["estimate_reference_v2"]
        self.assertEqual((ref["effort"]["level"], ref["effort"]["samples"]),
                         ("project,type", 10))
        # un humain : son profil est résolu, mais son groupe n'est pas publié
        # (#7034 §8) : repli sur le projet × type
        ref = estimates.proposal_v2(self.db, app="ameesh", type="evolution",
                                    assignee="human:ana")
        self.assertEqual((ref["effort"]["level"], ref["delay"]["level"]),
                         ("project,type", "project,type"))


if __name__ == "__main__":
    unittest.main()
