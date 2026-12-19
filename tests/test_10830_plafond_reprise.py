# SPDX-License-Identifier: AGPL-3.0-only
"""#10830 — plafond du coût d'un tour de reprise, alerte au pilote.

Le canon peut plafonner un tour de **reprise** en coût estimé
(`session.resume_max_usd`) ou en taille connue de la session
(`session.resume_max_input_tokens`). Le runner juge avant de reprendre, sur la
taille de session connue (`last_turn_context` de la session courante), tout
tour de travail qui reprend une session (idle, prompt, mail, urgent, suite) ;
les tours internes de rotation (résumé, compaction) gardent leur propre seuil.
Au-delà, il oublie la session (fencé par le bail) et ouvre une session neuve
sur le brief déterministe, sans couper de tour ; un événement
`agent.resume_cost_capped` alimente l'alerte `resume_turn_cost_capped` au
pilote du projet (lot, agent, taille, coût estimé), construite puis routée
jusqu'à lui. Sans clé au canon, le comportement reste la reprise ordinaire.
"""
from __future__ import annotations

import dataclasses
import json
import os
import unittest
from unittest import mock

from ameesh import (adapters, alert_briefs, exploitation, mechanics, registry, reprise,
                    storage, work)
from ameesh.runner import AgentWorker, Runner

from .support import FAKEBIN, PgTestCase

BLOC_VIDE = """
schema: ameesh-mechanics/1
timezone: Europe/Paris
cutoffs: ["11:00", "23:00"]
build: {max_in_build: 2}
ci:
  packet: full
  incident_label: ci-full
  environment_red: does_not_block
  faulty_lot: removed_without_new_review
reviews:
  families: [claude, codex, deepseek]
  exclude_author_family: true
  distinct_families: true
  light_reviews: 1
merge:
  named_fire: false
  repeat_freeze: false
  on_green_packet: true
  post_merge_red: forward_or_revert
"""


def document(session_block: str = "") -> mechanics.Document:
    return mechanics.compile_document(BLOC_VIDE + session_block)


class CanonPlafondRepriseTest(unittest.TestCase):
    def test_plafond_absent_comportement_inchange(self):
        doc = document("session:\n  max_tokens: 150000\n")
        self.assertIsNone(doc.session.resume_max_usd)
        self.assertIsNone(doc.session.resume_max_input_tokens)
        self.assertEqual(doc.to_dict()["session"], {"max_tokens": 150000})

    def test_plafonds_lus_et_serialises(self):
        doc = document("session:\n  max_tokens: 150000\n"
                       "  resume_max_usd: 2.5\n"
                       "  resume_max_input_tokens: 500000\n")
        self.assertEqual(doc.session.resume_max_usd, 2.5)
        self.assertEqual(doc.session.resume_max_input_tokens, 500_000)
        self.assertEqual(doc.to_dict()["session"],
                         {"max_tokens": 150000, "resume_max_usd": 2.5,
                          "resume_max_input_tokens": 500_000})

    def test_valeurs_invalides_refusees(self):
        for bloc in (
                "session:\n  max_tokens: 150000\n  resume_max_usd: 0\n",
                "session:\n  max_tokens: 150000\n  resume_max_usd: -1\n",
                "session:\n  max_tokens: 150000\n  resume_max_usd: abc\n",
                "session:\n  max_tokens: 150000\n  resume_max_input_tokens: 0\n",
                "session:\n  max_tokens: 150000\n  resume_max_input_tokens: 1.5\n",
                "session:\n  max_tokens: 150000\n  resume_max_tokens: 1000\n"):
            with self.subTest(bloc=bloc):
                with self.assertRaises(mechanics.MechanicsError):
                    document(bloc)


class _Base(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE turn_costs, spend_pending CASCADE")
        self.cfg = dataclasses.replace(self.cfg, session_min_turns=3,
                                       context_max_tokens=0.0,
                                       session_max_tokens=150000.0)
        self.prices_path = os.path.join(self.tmp, "prices.json")
        with open(self.prices_path, "w", encoding="utf-8") as fh:
            json.dump({"claude-opus-5-5": [10.0, 1.0, 50.0]}, fh)

    def _worker(self, name: str, *, model: str | None = None):
        runner = Runner(self.cfg, self.db, once=True)
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, "claude", cwd=cwd)
        if model:
            self.db.execute(
                "UPDATE agent_registry SET model = %s WHERE name = %s", (model, name))
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return worker

    def _env(self, *, reread: int = 0, new_session: str = "sess-10830-a"):
        return {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
                "AMEESH_SESSION_STORE_CHECK": "0",
                "AMEESH_TEST_NEW_SESSION": new_session,
                "AMEESH_PRICES": self.prices_path,
                "AMEESH_TEST_CLAUDE_CALLS": json.dumps([{"reread": reread}])}

    def _tour(self, worker: AgentWorker, *, kind: str = "prompt", reread: int = 0,
              new_session: str = "sess-10830-a", lot: str | None = None,
              model: str | None = None):
        env = self._env(reread=reread, new_session=new_session)
        spec = {"kind": kind, "ids": [],
                "prompt": "travail" if kind == "prompt" else adapters.RETRY_PROMPT}
        if lot is not None:
            spec["lot"] = lot
        if model:
            worker.agent["model"] = model
        with mock.patch.dict(os.environ, env, clear=False):
            return worker.run_turn(spec)

    def _events(self, agent: str) -> list[dict]:
        return storage.of(self.db).events.recent_type(
            AgentWorker.RESUME_CAP_EVENT, 1, 20, object="agent:" + agent)


class PlafondRepriseRunnerTest(_Base):
    def test_sans_plafond_au_canon_la_reprise_continue(self):
        worker = self._worker("cap-sans")
        self.assertTrue(self._tour(worker, reread=600_000))
        self.assertTrue(self._tour(worker, kind="idle", reread=600_000))
        argv = self.turns()[-1]["argv"]
        self.assertIn("--resume", argv)
        self.assertEqual(self._events("cap-sans"), [])

    def test_sous_le_plafond_la_reprise_continue(self):
        worker = self._worker("cap-sous")
        with mock.patch.object(mechanics, "configured", return_value=document(
                "session:\n  max_tokens: 150000\n"
                "  resume_max_input_tokens: 1000000\n")):
            self.assertTrue(self._tour(worker, reread=600_000))
            self.assertTrue(self._tour(worker, kind="idle", reread=600_000))
        argv = self.turns()[-1]["argv"]
        self.assertIn("--resume", argv)
        self.assertIn("sess-10830-a", argv)
        self.assertEqual(self._events("cap-sous"), [])

    def test_au_dessus_du_plafond_brief_neuf_et_alerte_pilote(self):
        worker = self._worker("cap-sur")
        lot = work.add(self.db, title="lot 10830", assignee="cap-sur", force="test")["id"]
        with mock.patch.object(mechanics, "configured", return_value=document(
                "session:\n  max_tokens: 150000\n"
                "  resume_max_input_tokens: 500000\n")):
            self.assertTrue(self._tour(worker, reread=800_000, lot=str(lot)))
            self.assertTrue(self._tour(worker, kind="idle", reread=800_000,
                                       new_session="sess-10830-b", lot=str(lot)))
        argv = self.turns()[-1]["argv"]
        self.assertNotIn("--resume", argv, "un brief neuf ouvre la session, pas l'ancienne")
        self.assertEqual(registry.get(self.db, "cap-sur")["session_id"], "sess-10830-b")
        events = self._events("cap-sur")
        self.assertEqual(len(events), 1)
        data = events[0]["data"]
        if isinstance(data, str):
            data = json.loads(data)
        self.assertEqual((data["agent"], data["lot"]), ("cap-sur", str(lot)))
        self.assertEqual(data["size_tokens"], 800_000)
        self.assertEqual(data["cap_input_tokens"], 500_000)
        self.assertIsNotNone(data["estimated_usd"])
        self.assertGreater(data["estimated_usd"], 0)
        alerts = [a for a in exploitation.resume_cost_capped_alerts(self.db)
                  if a["agent"] == "cap-sur"]
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["type"], "resume_turn_cost_capped")
        self.assertEqual((alert["lot"], alert["size_tokens"]),
                         (str(lot), 800_000))
        self.assertIn("cap-sur", alert["detail"])
        self.assertIn("#%s" % lot, alert["detail"])
        self.assertIn("800000", alert["detail"])

    _CAP_DOC = ("session:\n  max_tokens: 150000\n"
                "  resume_max_input_tokens: 500000\n")

    def _differe(self, name: str, patcher) -> None:
        # B ameesh-cx2 #56669, mty-amh-docs-01 #56670 : plafond dépassé et brief
        # non gardé — session gardée, tour coûteux non lancé (différé, consigne
        # remise), événement de plafond et alerte au pilote.
        worker = self._worker(name)
        with mock.patch.object(mechanics, "configured",
                               return_value=document(self._CAP_DOC)):
            self.assertTrue(self._tour(worker, reread=800_000))
            lances = len(self.turns())
            with patcher:
                self.assertFalse(self._tour(worker, kind="idle", reread=800_000,
                                            new_session="sess-10830-b"))
        self.assertEqual(len(self.turns()), lances, "aucune reprise lancée")
        self.assertEqual(registry.get(self.db, name)["session_id"], "sess-10830-a")
        self.assertEqual(worker.current_session(), "sess-10830-a")
        events = self._events(name)
        self.assertEqual(len(events), 1)
        data = events[0]["data"]
        if isinstance(data, str):
            data = json.loads(data)
        self.assertTrue(data["deferred"])
        self.assertEqual(data["size_tokens"], 800_000)
        alerts = [a for a in exploitation.resume_cost_capped_alerts(self.db)
                  if a["agent"] == name]
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0]["deferred"])
        self.assertIn("turn deferred", alerts[0]["detail"])

    def test_brief_indisponible_session_gardee_tour_differe(self):
        self._differe("cap-sans-brief", mock.patch.object(
            reprise, "deterministic_brief", side_effect=RuntimeError("panne")))

    def test_brief_non_persiste_session_gardee_tour_differe(self):
        self._differe("cap-sans-disque", mock.patch.object(
            AgentWorker, "_resume_keep", return_value=False))

    def test_brief_sur_disque_avant_l_oubli(self):
        # B ameesh-cx2 #56665 : un arrêt juste après l'oubli retrouve le brief.
        worker = self._worker("cap-panne")
        pending = worker._path(AgentWorker.RESUME_PENDING)
        vu = []
        real_clear = registry.clear_session

        def clear(*args, **kwargs):
            with open(pending, encoding="utf-8") as fh:
                vu.append(json.load(fh))
            return real_clear(*args, **kwargs)

        with mock.patch.object(mechanics, "configured",
                               return_value=document(self._CAP_DOC)):
            self.assertTrue(self._tour(worker, reread=800_000))
            with mock.patch.object(registry, "clear_session", side_effect=clear):
                self.assertTrue(worker._resume_turn_over_cap(
                    {"kind": "idle"}, "sess-10830-a", "claude", ""))
        self.assertEqual(len(vu), 1)
        self.assertEqual(vu[0]["origin"], "ameesh")
        self.assertTrue(vu[0]["continuation"])
        self.assertTrue(vu[0]["resume"])
        # redémarrage : le worker relit le brief resté en attente
        worker.resume_summary = ""
        worker._resume_load()
        self.assertEqual(worker.resume_summary, vu[0]["resume"])

    def test_le_plafond_touche_toute_reprise_de_tour_de_travail(self):
        for index, kind in enumerate(("prompt", "mail", "urgent", "suite", "idle")):
            name = "cap-kind-%d" % index
            with self.subTest(kind=kind):
                worker = self._worker(name)
                with mock.patch.object(mechanics, "configured", return_value=document(
                        "session:\n  max_tokens: 150000\n"
                        "  resume_max_input_tokens: 100000\n")):
                    self.assertTrue(self._tour(worker, reread=800_000))
                    self.assertTrue(self._tour(worker, kind=kind, reread=800_000,
                                               new_session="sess-%s-b" % name))
                self.assertNotIn("--resume", self.turns()[-1]["argv"])
                self.assertEqual(registry.get(self.db, name)["session_id"],
                                 "sess-%s-b" % name)
                self.assertEqual(len(self._events(name)), 1)

    def test_resume_de_rotation_de_compte_non_plafonne(self):
        # B auditeur : le résumé de rotation de compte/harnais est un tour
        # interne ; au-dessus du plafond, il doit reprendre la session visée
        # (`--resume`), sans l'oublier ni alerter le pilote.
        from ameesh import account_turn, accounts, auth_failure, provider_credits
        worker = self._worker("cap-rotation")
        self.assertTrue(self._tour(worker, reread=800_000))
        self.assertEqual(registry.get(self.db, "cap-rotation")["session_id"],
                         "sess-10830-a")
        old = accounts.Profile("claude", "primaire",
                               path=os.path.join(self.tmp, "compte-old"))
        new = accounts.Profile("claude", "secondaire",
                               path=os.path.join(self.tmp, "compte-new"))
        with mock.patch.object(mechanics, "configured", return_value=document(
                "session:\n  max_tokens: 150000\n"
                "  resume_max_input_tokens: 500000\n")), \
                mock.patch.object(accounts, "profiles", return_value=[old, new]), \
                mock.patch.object(accounts, "check", return_value=[]), \
                mock.patch.object(account_turn, "summary_possible",
                                  return_value=(True, "")), \
                mock.patch.object(auth_failure, "failing", return_value={}), \
                mock.patch.object(provider_credits, "exhausted", return_value=None), \
                mock.patch.dict(os.environ, self._env(reread=800_000), clear=False):
            self.assertTrue(account_turn.rotate(
                worker, "claude", old, new, "sess-10830-a"))
        argv = self.turns()[-1]["argv"]
        self.assertIn("--resume", argv)
        self.assertIn("sess-10830-a", argv)
        self.assertEqual(argv[-1], adapters.SUMMARY_PROMPT)
        self.assertEqual(self._events("cap-rotation"), [])

    def test_plafond_en_dollars_et_taille_estimee(self):
        worker = self._worker("cap-usd", model="claude-opus-5-5")
        with mock.patch.object(mechanics, "configured", return_value=document(
                "session:\n  max_tokens: 150000\n  resume_max_usd: 1\n")):
            self.assertTrue(self._tour(worker, reread=600_000,
                                       model="claude-opus-5-5"))
            self.assertTrue(self._tour(worker, kind="idle", reread=600_000,
                                       new_session="sess-10830-c",
                                       model="claude-opus-5-5"))
        argv = self.turns()[-1]["argv"]
        self.assertNotIn("--resume", argv)
        events = self._events("cap-usd")
        self.assertEqual(len(events), 1)
        data = events[0]["data"]
        if isinstance(data, str):
            data = json.loads(data)
        # 600 000 jetons × 10 USD/M (tarif d'entrée fixé par le test) = 6 USD
        self.assertAlmostEqual(data["estimated_usd"], 6.0, places=2)
        alert = exploitation.resume_cost_capped_alerts(self.db)[0]
        self.assertEqual(alert["type"], "resume_turn_cost_capped")
        self.assertEqual((alert["value"], alert["threshold"]), (6.0, 1.0))

    def test_plafond_dollars_sous_le_seuil_reprend(self):
        worker = self._worker("cap-usd-sous", model="claude-opus-5-5")
        with mock.patch.object(mechanics, "configured", return_value=document(
                "session:\n  max_tokens: 150000\n  resume_max_usd: 10\n")):
            self.assertTrue(self._tour(worker, reread=600_000,
                                       model="claude-opus-5-5"))
            self.assertTrue(self._tour(worker, kind="idle", reread=600_000,
                                       model="claude-opus-5-5"))
        self.assertIn("--resume", self.turns()[-1]["argv"])
        self.assertEqual(self._events("cap-usd-sous"), [])

    def test_deux_depassements_du_meme_agent_une_seule_alerte(self):
        events = storage.of(self.db).events
        for lot, tokens in (("1", 600_000), ("2", 800_000)):
            events.record(exploitation.RESUME_CAP_EVENT, "agent:cap-double",
                          "ameesh", {"agent": "cap-double", "lot": lot,
                                     "size_tokens": tokens,
                                     "cap_input_tokens": 500_000})
        alerts = [a for a in exploitation.resume_cost_capped_alerts(self.db)
                  if a["agent"] == "cap-double"]
        self.assertEqual([(a["type"], a["value"], a["lot"]) for a in alerts],
                         [("resume_turn_cost_capped", 800_000, "2")])

    def test_alerte_construite_porte_le_pilote_et_le_brief_l_atteint(self):
        worker = self._worker("cap-pilote")
        self.db.execute("UPDATE agent_registry SET team = 'ameesh' WHERE name = 'cap-pilote'")
        worker.agent["team"] = "ameesh"
        self.register("pilot-10830", "claude", cwd=os.path.join(self.tmp, "work", "pilot"))
        self.db.execute("UPDATE agent_registry SET team = 'ameesh' WHERE name = 'pilot-10830'")
        self.assertIsNotNone(registry.claim(
            self.db, "pilot-10830", worker.runner.runner_id, 3600))
        lot = work.add(self.db, title="lot 10830 pilote", assignee="cap-pilote",
                       force="test")["id"]
        with mock.patch.object(mechanics, "configured", return_value=document(
                "session:\n  max_tokens: 150000\n"
                "  resume_max_input_tokens: 500000\n")):
            self.assertTrue(self._tour(worker, reread=800_000, lot=str(lot)))
            self.assertTrue(self._tour(worker, kind="idle", reread=800_000,
                                       new_session="sess-10830-p", lot=str(lot)))
        alerts = [a for a in exploitation.alerts(
            self.cfg, self.db, orchestrators_declared=["pilot-10830"])
            if a["type"] == "resume_turn_cost_capped" and a["agent"] == "cap-pilote"]
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertIn("pilot-10830", alert.get("orchestrators") or ())
        listing = storage.of(self.db).operations.listing()
        briefs = alert_briefs.briefs(alert, listing, auditor_names=[],
                                     orchestrator_names=["pilot-10830"])
        self.assertIn("pilot-10830", briefs)
        self.assertIn("cap-pilote", briefs["pilot-10830"])


class RoutagePiloteTest(unittest.TestCase):
    def test_alerte_briefee_au_pilote_du_projet(self):
        listing = [{"name": "orch", "team": "ameesh", "roles": []},
                   {"name": "dev", "team": "ameesh", "roles": []},
                   {"name": "auditeur", "team": "", "roles": ["auditeur"]}]
        alert = {"type": "resume_turn_cost_capped", "agent": "dev",
                 "lot": "42", "project": "ameesh",
                 "detail": "Resume turn over cost cap for dev (lot #42)",
                 "orchestrators": ["orch"]}
        out = alert_briefs.briefs(alert, listing, auditor_names=["auditeur"])
        self.assertIn("orch", out)
        self.assertIn("lot #42", out["orch"])
        self.assertIn("resume_turn_cost_capped", alert_briefs.BRIEFED_TYPES)


if __name__ == "__main__":
    unittest.main()
