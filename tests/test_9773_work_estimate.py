# SPDX-License-Identifier: AGPL-3.0-only
"""#9773 — `ameesh work estimate <lot> [--assignee X] [--explain]`.

The pure mapping turns delivered rows into `ameesh-estimate/1` observations;
the text form is checked against a synthetic engine body; the end-to-end test
runs the real command on the test database (delivered lots, measures, priced
and voided turns) and reads both the JSON contract and the text.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ameesh import decisions, work, work_estimate
from ameesh import estimation_engine as engine

from .support import PgTestCase

SHA = "0123456789abcdef0123456789abcdef01234567"


class ObservationTest(unittest.TestCase):
    def test_agent_observation_maps_every_field(self):
        row = {"id": 7, "app": "ameesh", "type": "evolution", "change_size": "s",
               "assignee": "dev-a", "created_ts": 1000.0, "started_ts": 2000.0,
               "merged_ts": 3700.0, "delivered_ts": 4000.0,
               "title": "Estimation : lots similaires",
               "body": "Cite src/ameesh/estimation_engine.py"}
        measure = {"agent_minutes": 120.0, "human_minutes": 30.0,
                   "review_minutes": 60.0, "ci_minutes": 20.0}
        turns = [
            {"id": 1, "agent": "dev-a", "model": "m", "effort": "high",
             "usd": 1.5, "void_reason": None, "at_ts": 2100.0},
            {"id": 2, "agent": "dev-a", "model": "m", "effort": "high",
             "usd": 100.0, "void_reason": "provider refund", "at_ts": 2200.0},
        ]
        obs = work_estimate.observation(row, measure, turns)
        self.assertEqual(obs["lot"], 7)
        self.assertEqual(obs["project"], "ameesh")
        self.assertEqual(obs["type"], "evolution")
        self.assertEqual(obs["size"], "s")
        self.assertEqual(obs["profile"], "m/high")
        self.assertEqual(obs["effort_minutes"], 120.0)
        self.assertEqual(obs["delay_minutes"], 50.0)      # request → delivery
        self.assertEqual(obs["cost_usd"], 1.5)          # the void line is out
        self.assertAlmostEqual(obs["stages"]["assignment"], 1000.0 / 60.0)
        self.assertEqual(obs["stages"]["work"], 120.0)
        self.assertEqual(obs["stages"]["human"], 30.0)
        self.assertEqual(obs["stages"]["review"], 60.0)
        self.assertEqual(obs["stages"]["ci"], 20.0)
        self.assertEqual(obs["stages"]["delivery"], 5.0)  # 4000 − 3700
        self.assertEqual(obs["delivered_ts"], 4000.0)     # the delivery
        # #9772: the text feeds the similar-lots search, never a quantile.
        self.assertEqual(obs["title"], "Estimation : lots similaires")
        self.assertEqual(obs["body"], "Cite src/ameesh/estimation_engine.py")

    def test_target_carries_the_text_for_similar_lots(self):
        item = {"id": 7, "app": "ameesh", "type": "evolution",
                "change_size": "m", "title": "a title", "body": "a body"}
        wanted = work_estimate.target(item, "m/high")
        self.assertEqual(wanted["title"], "a title")
        self.assertEqual(wanted["body"], "a body")
        # the engine echoes only the grouping dimensions in `target`
        self.assertNotIn("title", engine.target_key(wanted))

    def test_delay_ends_at_delivery_even_after_the_merge(self):
        row = {"id": 12, "app": "nexlink", "type": "evolution",
               "change_size": "m", "assignee": "dev-a", "created_ts": 0.0,
               "merged_ts": 3600.0, "delivered_ts": 7200.0}
        obs = work_estimate.observation(row)
        self.assertEqual(obs["delay_minutes"], 120.0)     # 2 h, not 1 h
        self.assertEqual(obs["stages"]["delivery"], 60.0)  # staging + prod
        self.assertEqual(obs["delivered_ts"], 7200.0)

    def test_delivery_before_the_merge_never_shortens_the_delay(self):
        row = {"id": 13, "app": "ameesh", "type": "evolution",
               "change_size": "s", "assignee": "dev-a", "created_ts": 0.0,
               "merged_ts": 3600.0, "delivered_ts": 1800.0}
        obs = work_estimate.observation(row)
        self.assertEqual(obs["delay_minutes"], 60.0)
        self.assertEqual(obs["stages"]["delivery"], 0.0)
        self.assertEqual(obs["delivered_ts"], 3600.0)

    def test_a_lot_delivered_without_a_merge_keeps_the_delay(self):
        row = {"id": 14, "app": "ameesh", "type": "evolution",
               "change_size": "s", "assignee": "dev-a", "created_ts": 0.0,
               "merged_ts": None, "delivered_ts": 3600.0}
        obs = work_estimate.observation(row)
        self.assertEqual(obs["delay_minutes"], 60.0)
        self.assertEqual(obs["delivered_ts"], 3600.0)
        self.assertNotIn("delivery", obs["stages"])  # no merge to subtract

    def test_profile_is_the_assignees_first_turn_not_another_agent(self):
        row = {"id": 8, "app": "ameesh", "type": "bug", "change_size": "m",
               "assignee": "dev-b", "created_ts": 0.0, "started_ts": 60.0,
               "merged_ts": 3600.0}
        turns = [
            {"id": 1, "agent": "dev-a", "model": "other", "effort": "low",
             "usd": 1.0, "void_reason": None, "at_ts": 120.0},
            {"id": 2, "agent": "dev-b", "model": "m", "effort": "max",
             "usd": 1.0, "void_reason": None, "at_ts": 180.0},
        ]
        obs = work_estimate.observation(row, None, turns)
        self.assertEqual(obs["profile"], "m/max")
        self.assertEqual(obs["effort_minutes"], None)      # no measure
        self.assertEqual(obs["cost_usd"], 2.0)             # all valid turns
        self.assertNotIn("work", obs["stages"])
        self.assertEqual(obs["stages"]["delivery"], 0.0)

    def test_human_profile_keeps_cost_and_effort_as_holes(self):
        row = {"id": 9, "app": "ameesh", "type": "evolution", "change_size": "l",
               "assignee": "human:smichea", "created_ts": 0.0,
               "started_ts": 60.0, "merged_ts": 3600.0}
        measure = {"agent_minutes": 120.0}
        turns = [{"id": 1, "agent": "dev-a", "model": "m", "effort": "high",
                  "usd": 3.0, "void_reason": None, "at_ts": 120.0}]
        obs = work_estimate.observation(row, measure, turns)
        self.assertEqual(obs["profile"], "human:smichea")
        self.assertIsNone(obs["effort_minutes"])
        self.assertIsNone(obs["cost_usd"])
        self.assertEqual(obs["stages"]["work"], 120.0)     # the lot's phase
        self.assertEqual(obs["delay_minutes"], 60.0)

    def test_no_turn_and_no_measure_keep_the_holes_visible(self):
        row = {"id": 10, "app": "", "workstream": "contoso", "type": "evolution",
               "change_size": None, "assignee": "", "created_ts": 0.0,
               "merged_ts": 600.0}
        obs = work_estimate.observation(row, None, ())
        self.assertEqual(obs["project"], "contoso")
        self.assertEqual(obs["size"], "?")
        self.assertEqual(obs["profile"], "?")
        self.assertIsNone(obs["effort_minutes"])
        self.assertIsNone(obs["cost_usd"])
        self.assertEqual(obs["delay_minutes"], 10.0)
        self.assertEqual(obs["stages"], {"delivery": 0.0})

    def test_all_void_turns_leave_the_cost_empty(self):
        row = {"id": 11, "app": "ameesh", "type": "evolution", "change_size": "s",
               "assignee": "dev-a", "created_ts": 0.0, "merged_ts": 60.0}
        turns = [{"id": 1, "agent": "dev-a", "model": "m", "effort": "high",
                  "usd": 4.0, "void_reason": "cancelled", "at_ts": 10.0}]
        obs = work_estimate.observation(row, None, turns)
        self.assertEqual(obs["profile"], "?")
        self.assertIsNone(obs["cost_usd"])


class VisibilityTest(unittest.TestCase):
    def test_human_performance_is_for_the_person_or_the_project_responsible(self):
        self.assertTrue(work_estimate.visible_to(
            "human:smichea", seen_by="human:smichea", responsible=None))
        # the project's responsible sees the people of that project
        self.assertTrue(work_estimate.visible_to(
            "human:alice", seen_by="human:smichea", responsible="human:smichea"))
        # another human, even with a responsible, sees nothing
        self.assertFalse(work_estimate.visible_to(
            "human:alice", seen_by="human:other", responsible="human:smichea"))
        self.assertFalse(work_estimate.visible_to(
            "human:alice", seen_by="", responsible="human:smichea"))
        self.assertTrue(work_estimate.visible_to(
            "deepseek-flash/max", seen_by="", responsible=None))

    def test_requester_only_trusts_a_verified_human_session(self):
        # an agent session, an announced name or an invalid binding: nothing
        with mock.patch.object(decisions, "agent_session_reason",
                               return_value="agent x (AGENT_MAIL_NAME)"), \
                mock.patch.object(decisions, "chat_session", return_value=None):
            self.assertEqual(work_estimate.requester(None, None), "")
        # a human terminal
        with mock.patch.object(decisions, "agent_session_reason", return_value=None), \
                mock.patch.object(decisions, "current_human",
                                  return_value="human:smichea"):
            self.assertEqual(work_estimate.requester(None, None), "human:smichea")
        # the owner's verified chat carries the human
        verified = decisions.Answerer("human:smichea", "chat", "smichea-chat")
        with mock.patch.object(decisions, "agent_session_reason",
                               return_value="chat session"), \
                mock.patch.object(decisions, "chat_session", return_value=verified):
            self.assertEqual(work_estimate.requester(None, None), "human:smichea")
        # a chat claim that fails verification authorizes nothing
        with mock.patch.object(decisions, "agent_session_reason",
                               return_value="chat session"), \
                mock.patch.object(decisions, "chat_session",
                                  side_effect=decisions.DecisionError("forged")):
            self.assertEqual(work_estimate.requester(None, None), "")


class FormatTest(unittest.TestCase):
    def _body(self):
        return {
            "schema": "ameesh-estimate/1",
            "target": {"lot": 7, "project": "ameesh", "type": "evolution",
                       "size": "m", "profile": "m/high"},
            "min_samples": 5,
            "observations": 42,
            "effort": {"unit": "minutes", "p50": 120.0, "p80": 240.0,
                       "samples": 12, "level": "project,type,size",
                       "group": {"project": "ameesh", "type": "evolution",
                                 "size": "m"},
                       "insufficient": False,
                       "fallback": [
                           {"level": "project,type,size,profile", "samples": 2,
                            "selected": False, "reason": "below_min_samples"},
                           {"level": "project,type,size", "samples": 12,
                            "selected": True, "reason": "selected"}]},
            "delay": {"unit": "minutes", "p50": 300.0, "p80": 720.0,
                      "samples": 40, "level": "project,type",
                      "group": {"project": "ameesh", "type": "evolution"},
                      "insufficient": False,
                      "fallback": [{"level": "project,type", "samples": 40,
                                    "selected": True, "reason": "selected"}],
                      "stages": {"assignment": {"p50": 10.0, "p80": 40.0,
                                                "samples": 40,
                                                "insufficient": False},
                                 "work": {"p50": 150.0, "p80": 300.0,
                                          "samples": 40, "insufficient": False},
                                 "human": {"p50": 0.0, "p80": 30.0,
                                           "samples": 40, "insufficient": False},
                                 "review": {"p50": 100.0, "p80": 400.0,
                                            "samples": 40, "insufficient": False},
                                 "ci": {"p50": 20.0, "p80": 45.0,
                                        "samples": 36, "insufficient": False},
                                 "delivery": {"p50": 20.0, "p80": 60.0,
                                              "samples": 40,
                                              "insufficient": False}}},
            "cost": {"unit": "USD", "p50": 1.2, "p80": 3.4, "samples": 30,
                     "level": "project,type",
                     "group": {"project": "ameesh", "type": "evolution"},
                     "insufficient": False,
                     "fallback": [{"level": "project,type", "samples": 30,
                                   "selected": True, "reason": "selected"}]},
            "similar": {"matches": 0, "lots": []},
        }

    def test_text_shows_the_three_metrics_and_the_delay_stages(self):
        text = work_estimate.format_estimate(
            self._body(), {"id": 7, "title": "a lot"},
            assignee="dev-a", explain=False)
        self.assertIn("effort  2 h p50 · 4 h p80", text)
        self.assertIn("delay   5 h p50 · 12 h p80", text)
        self.assertIn("cost    $1.20 p50 · $3.40 p80", text)
        self.assertIn("stages: assignment 10 min · work 2 h 30", text)
        self.assertNotIn("fallback:", text)
        self.assertNotIn("similar lots", text)

    def test_explain_shows_target_group_effectif_and_fallback(self):
        text = work_estimate.format_estimate(
            self._body(), {"id": 7, "title": "a lot"},
            assignee="dev-a", explain=True)
        self.assertIn("target: project ameesh · type evolution · size m · "
                      "profile m/high", text)
        self.assertIn("corpus: 42 delivered lots · min 5 per group", text)
        self.assertIn("group: project=ameesh, type=evolution, size=m", text)
        self.assertIn("fallback: project,type,size,profile (2, "
                      "below_min_samples) -> project,type,size (12, selected)",
                      text)
        self.assertIn("assignment 10 min / 40 min (40)", text)
        self.assertIn("similar lots: none", text)

    def test_explain_lists_the_similar_delivered_lots(self):
        body = self._body()
        body["similar"] = {
            "matches": 2,
            "lots": [
                {"lot": 9772, "title": "Estimation 5/8 : lots similaires",
                 "motifs": ["même fichier src/ameesh/estimation_engine.py"],
                 "common_words": 6, "effort_minutes": 230.0,
                 "delay_minutes": 392.0, "cost_usd": 4.1},
                {"lot": 9771, "title": "Estimation 2/8 : moteur",
                 "motifs": ["titre proche (estimation, lots, profil)"],
                 "common_words": 3, "effort_minutes": None,
                 "delay_minutes": 90.0, "cost_usd": None},
            ]}
        text = work_estimate.format_estimate(
            body, {"id": 7, "title": "a lot"}, assignee="dev-a", explain=True)
        self.assertIn("similar lots: 2 delivered (text #9772)", text)
        self.assertIn("#9772 « Estimation 5/8 : lots similaires » — même "
                      "fichier src/ameesh/estimation_engine.py · effort 3 h 50, "
                      "delay 6 h 32, cost $4.10", text)
        self.assertIn("#9771 « Estimation 2/8 : moteur » — titre proche "
                      "(estimation, lots, profil) · delay 1 h 30", text)
        # no invented value for a hole
        self.assertNotIn("effort —", text)
        self.assertNotIn("cost —", text)

    def test_insufficient_metric_says_so(self):
        body = self._body()
        body["effort"] = {"unit": "minutes", "p50": None, "p80": None,
                          "samples": 0, "level": None, "group": None,
                          "insufficient": True,
                          "fallback": [{"level": "type", "samples": 0,
                                        "selected": False,
                                        "reason": "below_min_samples"}]}
        text = work_estimate.format_estimate(
            body, {"id": 7, "title": "a lot"}, assignee=None, explain=False)
        self.assertIn("effort  insufficient data", text)
        self.assertIn("assignee: unassigned", text)

    def test_a_restricted_human_profile_is_said_in_the_text(self):
        body = self._body()
        body["target"]["profile"] = "?"
        text = work_estimate.format_estimate(
            body, {"id": 7, "title": "a lot"},
            assignee="human:smichea", restricted=True)
        self.assertIn("human profile hidden: visible to the person and the "
                      "project's responsible only", text)
        self.assertIn("(?)", text.splitlines()[1])


class EstimateCommandTest(PgTestCase):
    """End-to-end on the test database: six delivered lots and one target."""

    def _delivered(self, title, *, assignee="dev-a", size="s", typ="evolution",
                   app="ameesh", minutes=120.0, usd=1.0, model="deepseek-flash",
                   effort="max", void_usd=0.0):
        lot = work.add(self.db, title=title, type=typ, app=app, size=size,
                       actor="orch")
        work.close_merged(self.db, lot["id"], sha=SHA, actor="orch")
        self.db.execute(
            "UPDATE work_items SET assignee = %s,"
            " created_at = now() - interval '2 days',"
            " started_at = now() - interval '1 day 12 hours' WHERE id = %s",
            (assignee, lot["id"]))
        self.db.execute(
            "UPDATE work_item_milestones SET at = now() - interval '1 day'"
            " WHERE work_item_id = %s AND kind = 'merged'", (lot["id"],))
        self.db.execute(
            "INSERT INTO work_item_measures (work_item_id, started_at, merged_at,"
            " total_minutes, agent_minutes, ci_minutes, review_minutes,"
            " human_minutes) VALUES (%s, now() - interval '1 day 12 hours',"
            " now() - interval '1 day', 1440, %s, 20, 60, 30)",
            (lot["id"], minutes))
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, turn, model, effort, usd,"
            " recorded_at, work_item_id, started_at) VALUES (%s, 'deepseek', %s,"
            " %s, %s, %s, now() - interval '1 day', %s,"
            " now() - interval '1 day 6 hours')",
            (assignee, "turn-%s" % lot["id"], model, effort, usd, lot["id"]))
        if void_usd:
            self.db.execute(
                "INSERT INTO turn_costs (agent, harness, turn, model, effort, usd,"
                " recorded_at, work_item_id, started_at, void_reason) VALUES"
                " (%s, 'deepseek', %s, %s, %s, %s, now() - interval '1 day', %s,"
                " now() - interval '1 day 6 hours', 'provider refund')",
                (assignee, "void-%s" % lot["id"], model, effort, void_usd,
                 lot["id"]))
        return lot

    def _target(self, *, assignee="dev-a", size="s"):
        lot = work.add(self.db, title="the target", type="evolution",
                       app="ameesh", size=size, actor="orch")
        self.db.execute("UPDATE work_items SET assignee = %s WHERE id = %s",
                        (assignee, lot["id"]))
        return lot

    def _responsible_package(self):
        self.db.execute(
            "INSERT INTO work_packages (id, kind, title, responsible, team,"
            " canon_ref) VALUES ('ameesh-test', 'epic', 'ameesh',"
            " 'human:smichea', 'ameesh', 'test')")

    def setUp(self):
        super().setUp()
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        self.register("dev-b", "codex", model="gpt-6.1-sol", cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET effort = 'max' WHERE name = 'dev-a'")
        self.db.execute("UPDATE agent_registry SET effort = 'high' WHERE name = 'dev-b'")
        minutes = (120, 180, 240, 300, 360, 420)
        for index, value in enumerate(minutes, start=1):
            self._delivered("delivered %d" % index, minutes=float(value),
                            usd=float(index), void_usd=100.0 if index == 1 else 0.0)
        self.target = self._target()

    def _run(self, *extra):
        return self.mesh("work", "estimate", str(self.target["id"]), *extra)

    def test_json_follows_the_contract_with_the_finest_group(self):
        proc = self._run("--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body["schema"], "ameesh-estimate/1")
        self.assertEqual(body["target"], {
            "lot": self.target["id"], "project": "ameesh",
            "type": "evolution", "size": "s",
            "profile": "deepseek-flash/max"})
        self.assertEqual(body["observations"], 6)
        self.assertEqual(body["min_samples"], 5)
        for name, p50, p80 in (("effort", 270.0, 360.0),
                               ("delay", 1440.0, 1440.0),
                               ("cost", 3.5, 5.0)):
            with self.subTest(metric=name):
                metric = body[name]
                self.assertEqual(metric["level"], "project,type,size,profile")
                self.assertEqual(metric["samples"], 6)
                self.assertFalse(metric["insufficient"])
                self.assertAlmostEqual(metric["p50"], p50)
                self.assertAlmostEqual(metric["p80"], p80)
                self.assertEqual(metric["group"]["profile"], "deepseek-flash/max")
                self.assertEqual(metric["fallback"][-1]["reason"], "selected")
        self.assertEqual(sorted(body["delay"]["stages"]),
                         ["assignment", "ci", "delivery", "human", "review",
                          "work"])

    def test_text_and_explain_render_the_estimate(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("effort  4 h 30 p50 · 6 h p80", proc.stdout)
        self.assertIn("delay   1 d 0 h p50 · 1 d 0 h p80", proc.stdout)
        self.assertIn("cost    $3.50 p50 · $5.00 p80", proc.stdout)
        explained = self._run("--explain")
        self.assertEqual(explained.returncode, 0, explained.stderr)
        self.assertIn("group: project=ameesh, type=evolution, size=s, "
                      "profile=deepseek-flash/max", explained.stdout)
        self.assertIn("fallback: project,type,size,profile (6, selected)",
                      explained.stdout)
        self.assertIn("similar lots: none", explained.stdout)

    def test_explain_lists_a_similar_delivered_lot(self):
        similar = self._delivered("estimation estimate alpha beta", minutes=90.0)
        self.db.execute(
            "UPDATE work_items SET title = 'estimation estimate alpha gamma',"
            " body = 'Voir docs/design/estimation-engine.md' WHERE id = %s",
            (self.target["id"],))
        self.db.execute(
            "UPDATE work_items SET body = 'Voir docs/design/estimation-engine.md'"
            " WHERE id = %s", (similar["id"],))
        explained = self._run("--explain")
        self.assertEqual(explained.returncode, 0, explained.stderr)
        self.assertIn("similar lots: 1 delivered (text #9772)", explained.stdout)
        self.assertIn("#%s « estimation estimate alpha beta » — même fichier "
                      "docs/design/estimation-engine.md; titre proche"
                      % similar["id"], explained.stdout)
        body = json.loads(self._run("--json").stdout)
        self.assertEqual(body["similar"]["matches"], 1)
        self.assertEqual(body["similar"]["lots"][0]["lot"], similar["id"])
        self.assertEqual(body["similar"]["lots"][0]["effort_minutes"], 90.0)

    def test_another_assignee_falls_back_to_a_broader_group(self):
        proc = self._run("--assignee", "dev-b", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body["target"]["profile"], "gpt-6.1-sol/high")
        for name in ("effort", "delay", "cost"):
            metric = body[name]
            self.assertEqual(metric["level"], "project,type,size")
            self.assertEqual(metric["samples"], 6)
            self.assertEqual(metric["fallback"][0]["reason"],
                             "below_min_samples")

    def test_a_human_assignee_is_one_profile_and_has_no_observation(self):
        proc = self._run("--assignee", "human:smichea", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        # an agent requester may not see the person's performance (§8): the
        # profile stays a hole and the broader team group answers.
        self.assertEqual(body["target"]["profile"], "?")
        self.assertEqual(body["effort"]["level"], "project,type,size")
        text = self._run("--assignee", "human:smichea")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("human profile hidden", text.stdout)

    def test_the_person_and_the_responsible_see_the_human_profile(self):
        self._responsible_package()
        self.target = self._target(assignee="human:smichea")
        body, item, label, restricted = work_estimate.estimate(
            self.db, self.target["id"], cfg=self.cfg, seen_by="human:smichea")
        self.assertFalse(restricted)
        self.assertEqual(body["target"]["profile"], "human:smichea")
        self.assertEqual(label, "human:smichea")
        hidden, _, _, restricted = work_estimate.estimate(
            self.db, self.target["id"], cfg=self.cfg, seen_by="human:someone-else")
        self.assertTrue(restricted)
        self.assertEqual(hidden["target"]["profile"], "?")
        self.assertEqual(hidden["effort"]["level"], "project,type,size")

    def test_human_profiles_stay_holes_for_a_plain_requester(self):
        self._responsible_package()
        lot = self._delivered("human delivered", assignee="human:smichea")
        hidden = work_estimate.observations(
            self.db, cfg=self.cfg, seen_by="")
        hidden_row = next(o for o in hidden if o["lot"] == lot["id"])
        self.assertEqual(hidden_row["profile"], "?")
        # §8: no text either, so the similar-lots search cannot surface it
        self.assertEqual(hidden_row["title"], "")
        self.assertEqual(hidden_row["body"], "")
        shown = work_estimate.observations(
            self.db, cfg=self.cfg, seen_by="human:smichea")
        self.assertEqual([o["profile"] for o in shown if o["lot"] == lot["id"]],
                         ["human:smichea"])
        self.assertEqual(next(o for o in shown
                              if o["lot"] == lot["id"])["title"],
                         "human delivered")

    def test_a_hidden_human_lot_is_not_a_similar_neighbour(self):
        self._responsible_package()
        human = self._delivered("estimation estimate alpha beta",
                                assignee="human:smichea", minutes=90.0)
        self.db.execute(
            "UPDATE work_items SET title = 'estimation estimate alpha gamma'"
            " WHERE id = %s", (self.target["id"],))
        # an agent requester gets no id, title nor individual delay of the
        # person's lot
        body = json.loads(self._run("--json").stdout)
        self.assertEqual(body["similar"]["matches"], 0)
        self.assertEqual(body["similar"]["lots"], [])
        explained = self._run("--explain")
        self.assertEqual(explained.returncode, 0, explained.stderr)
        self.assertNotIn("#%s" % human["id"], explained.stdout)
        self.assertNotIn("estimation estimate alpha beta", explained.stdout)
        # the person sees their own delivered lot as a neighbour
        shown, _, _, _ = work_estimate.estimate(
            self.db, self.target["id"], cfg=self.cfg, seen_by="human:smichea")
        self.assertEqual(shown["similar"]["matches"], 1)
        self.assertEqual(shown["similar"]["lots"][0]["lot"], human["id"])

    def test_an_agent_cannot_borrow_a_human_name(self):
        # AGENT_MAIL_NAME=smichea does not make the session the human: the
        # agent session stays restricted (finding #50770/#50771).
        proc = self.mesh(
            "work", "estimate", str(self.target["id"]),
            "--assignee", "human:smichea", "--json",
            env=self.env(AGENT_MAIL_NAME="smichea"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body["target"]["profile"], "?")
        self.assertEqual(body["effort"]["level"], "project,type,size")

    def test_delay_includes_the_delivery_after_the_merge(self):
        # six lots merged 1 day ago, delivered (staging/prod) 2 h later: the
        # total delay is request → delivery, not request → merge.
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, at)"
            " SELECT id, 'delivered', now() - interval '22 hours'"
            " FROM work_items WHERE state = 'delivered'")
        explained = self._run("--explain")
        self.assertEqual(explained.returncode, 0, explained.stderr)
        self.assertIn("delay   1 d 2 h p50", explained.stdout)
        self.assertIn("delivery 2 h / 2 h (6)", explained.stdout)

    def test_missing_half_of_the_profile_comes_from_the_last_turn(self):
        self.register("dev-c", "deepseek", model="deepseek-flash", cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET effort = NULL WHERE name = 'dev-c'")
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, turn, model, effort, usd,"
            " recorded_at) VALUES ('dev-c', 'deepseek', 'profile-turn',"
            " 'deepseek-flash', 'max', 0.5, now())")
        proc = self._run("--assignee", "dev-c", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["target"]["profile"],
                         "deepseek-flash/max")

    def test_unknown_lot_and_assignee_are_refused(self):
        missing = self.mesh("work", "estimate", "999999", "--json")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("not found", missing.stderr)
        unknown = self._run("--assignee", "nobody-xyz")
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("unknown agent or human", unknown.stderr)
