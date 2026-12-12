# SPDX-License-Identifier: AGPL-3.0-only
"""#9775 — automatic estimate at `work add` and assignment, human divergence.

The module estimates a new lot (effort p50/p80) and again at each assignment
for the real assignee. A human estimate stays in force, both lines are kept in
`work_item_estimates` (`kind = module`), and `work show` / `work plan` display
the module beside the human one when it leaves the p50–p80 interval or falls
below half the p50. The estimate obligation of an agent is satisfied by the
module estimate; without module data the old refusal remains.

#10185: the module also persists the delay (request → delivery) as a field
distinct from the effort; the two are never read as one another.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import estimates, storage, work, work_estimate

from .support import PgTestCase

SHA = "0123456789abcdef0123456789abcdef01234567"


class DivergenceTest(unittest.TestCase):
    """The two owner thresholds (spec #7034 §11), as a pure function."""

    def _view(self, minutes, source="design"):
        return {"minutes": minutes, "source": source}

    def _module(self, p50=240, p80=360):
        return {"minutes": p50, "p80_minutes": p80, "metric": "effort"}

    def test_inside_the_p50_p80_interval_is_not_a_divergence(self):
        self.assertIsNone(estimates.divergence(
            self._view(300), self._module()))

    def test_above_p80_is_a_divergence(self):
        div = estimates.divergence(self._view(600), self._module())
        self.assertEqual(div["reason"], "above p80")
        self.assertEqual(div["p50_minutes"], 240)
        self.assertEqual(div["p80_minutes"], 360)

    def test_below_p50_is_a_divergence(self):
        div = estimates.divergence(self._view(200), self._module())
        self.assertEqual(div["reason"], "below p50")

    def test_below_half_of_p50_is_the_stronger_divergence(self):
        div = estimates.divergence(self._view(100), self._module())
        self.assertEqual(div["reason"], "below 50% of p50")

    def test_the_module_in_force_is_not_compared_with_itself(self):
        self.assertIsNone(estimates.divergence(
            self._view(100, source="module"), self._module()))

    def test_no_module_means_no_divergence(self):
        self.assertIsNone(estimates.divergence(self._view(10), None))
        self.assertIsNone(estimates.divergence(self._view(None), self._module()))

    def test_a_human_duration_compares_to_the_module_delay_when_present(self):
        # #10185: a human estimate is a work duration, so it is compared to
        # the module's delay (for the dates), never to its effort.
        module = dict(self._module(), delay_minutes=8640, delay_p80_minutes=9000)
        self.assertIsNone(estimates.divergence(self._view(8700), module))
        # 8000 is above the effort p80 (360) but below the delay p50 (8640):
        # the comparison follows the delay, never the effort.
        div = estimates.divergence(self._view(8000), module)
        self.assertEqual(div["metric"], "delay")
        self.assertEqual(div["reason"], "below p50")
        self.assertEqual((div["p50_minutes"], div["p80_minutes"]), (8640, 9000))

    def test_an_old_module_row_still_compares_to_its_effort(self):
        div = estimates.divergence(self._view(600), self._module())
        self.assertEqual(div["metric"], "effort")


class AutomaticPrivacyTest(unittest.TestCase):
    def test_persisted_estimate_never_uses_visible_human_profile(self):
        engine = mock.Mock()
        engine.estimate.return_value = {"effort": {"p50": 120, "p80": 180}}
        with (mock.patch.object(work_estimate, "assignee_profile",
                                return_value=("human:alice", "human:alice")),
              mock.patch.object(work_estimate, "observations", return_value=[]) as corpus,
              mock.patch.object(work_estimate.engine, "build", return_value=engine)):
            result = work_estimate.automatic(
                object(), project="team", assignee="human:alice",
                seen_by="human:alice")
        self.assertEqual(result["minutes"], 120)
        self.assertEqual(engine.estimate.call_args.args[0]["profile"], "?")
        self.assertEqual(corpus.call_args.kwargs["seen_by"], "")


class AutomaticMetricsTest(unittest.TestCase):
    """#10185: the module estimate carries effort and delay as two distinct
    fields (owner decision #250096); a missing delay never blocks the effort."""

    def _run(self, body):
        engine = mock.Mock()
        engine.estimate.return_value = body
        with (mock.patch.object(work_estimate, "observations", return_value=[]),
              mock.patch.object(work_estimate.engine, "build", return_value=engine)):
            return work_estimate.automatic(object(), project="team",
                                           type="evolution")

    def test_effort_and_delay_are_two_distinct_fields(self):
        result = self._run({
            "effort": {"p50": 45, "p80": 78, "samples": 54,
                       "group": {"type": "evolution"}},
            "delay": {"p50": 8640, "p80": 8700, "samples": 54,
                      "group": {"type": "evolution"}}})
        self.assertEqual((result["minutes"], result["p80_minutes"]), (45, 78))
        self.assertEqual((result["delay_minutes"], result["delay_p80_minutes"]),
                         (8640, 8700))
        self.assertEqual(result["metric"], "effort")

    def test_missing_delay_does_not_block_the_effort(self):
        result = self._run({"effort": {"p50": 45, "p80": 78}})
        self.assertEqual(result["minutes"], 45)
        self.assertIsNone(result["delay_minutes"])
        self.assertIsNone(result["delay_p80_minutes"])

    def test_a_delay_p80_without_p50_is_dropped(self):
        result = self._run({"effort": {"p50": 45, "p80": 78},
                            "delay": {"p80": 9000}})
        self.assertEqual(result["minutes"], 45)
        self.assertIsNone(result["delay_minutes"])
        self.assertIsNone(result["delay_p80_minutes"])


class AutoEstimateTest(PgTestCase):
    """End-to-end on the test database: five delivered lots of dev-a make the
    project/type/size group (effort p50 4 h, p80 6 h)."""

    def _delivered(self, title, *, assignee="dev-a", minutes=120.0, usd=1.0,
                   model="deepseek-flash", effort="max"):
        lot = work.add(self.db, title=title, type="evolution", app="ameesh",
                       size="s", actor="orch")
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
        return lot

    def setUp(self):
        super().setUp()
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        self.register("dev-b", "codex", model="gpt-6.1-sol", cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET effort = 'max' WHERE name = 'dev-a'")
        self.db.execute("UPDATE agent_registry SET effort = 'high' WHERE name = 'dev-b'")
        for index, value in enumerate((120, 180, 240, 300, 360), start=1):
            self._delivered("delivered %d" % index, minutes=float(value),
                            usd=float(index))

    def _new(self, **kwargs):
        fields = dict(title="automatic lot", type="evolution", app="ameesh",
                      size="s", actor="dev-a", require_estimate=True)
        fields.update(kwargs)
        return work.add(self.db, **fields)

    def test_creation_by_an_agent_is_estimated_by_the_module(self):
        item = self._new()
        self.assertEqual(item["estimate_minutes"], 240)
        self.assertEqual(item["estimate_source"], "module")
        self.assertEqual(item["estimate_by"], "module")
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["module"])
        self.assertEqual(rows[0]["minutes"], 240)
        self.assertEqual(rows[0]["p80_minutes"], 312)
        self.assertEqual(rows[0]["metric"], "effort")
        # #10185: the delay (request → delivery) is a distinct field; the five
        # delivered lots span two days from creation to the merge.
        self.assertEqual(rows[0]["delay_minutes"], 1440)
        self.assertEqual(rows[0]["delay_p80_minutes"], 1440)

    def test_creation_keeps_both_the_human_and_the_module_estimate(self):
        item = self._new(estimate="3h", estimate_source="design")
        self.assertEqual(item["estimate_minutes"], 180)
        self.assertEqual(item["estimate_source"], "design")
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["human", "module"])
        self.assertEqual(rows[0]["minutes"], 180)
        self.assertEqual(rows[1]["minutes"], 240)
        self.assertEqual(rows[1]["p80_minutes"], 312)
        self.assertEqual(rows[1]["delay_minutes"], 1440)

    def test_without_module_data_an_agent_estimate_is_still_required(self):
        with self.assertRaises(work.WorkError) as caught:
            self._new(title="no corpus", type="bug", app="empty-project", size="l")
        self.assertIn("estimate required", str(caught.exception))

    def test_module_failure_without_estimate_keeps_the_old_refusal(self):
        # Revue B1 : sans aucune estimation, le refus d'agent de L157 demeure ;
        # seule la création est protégée par le module, pas l'obligation.
        with mock.patch("ameesh.work_estimate.automatic",
                        side_effect=RuntimeError("corpus unavailable")):
            with self.assertRaises(work.WorkError) as caught:
                self._new(title="module down")
        self.assertIn("estimate required", str(caught.exception))

    def test_module_failure_keeps_the_human_estimate(self):
        with mock.patch("ameesh.work_estimate.automatic",
                        side_effect=RuntimeError("corpus unavailable")):
            item = self._new(title="human stays", estimate="3h",
                             estimate_source="design")
        self.assertEqual(item["estimate_minutes"], 180)
        self.assertEqual(item["estimate_source"], "design")
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["human"])
        self.assertIn("module estimate unavailable", item["estimate_warning"])

    def test_module_failure_without_message_still_names_the_failure(self):
        # B de cx2 sur 3a75dcaf4 : `type` est le paramètre du type de lot ;
        # `type(exc)` levait TypeError et défaisait la création quand
        # l'exception n'avait pas de message.
        with mock.patch("ameesh.work_estimate.automatic",
                        side_effect=RuntimeError()):
            item = self._new(title="module silent", estimate="3h",
                             estimate_source="design")
        self.assertEqual(item["estimate_minutes"], 180)
        self.assertEqual(item["estimate_warning"],
                         "module estimate unavailable: RuntimeError")

    def test_module_failure_keeps_a_human_creation(self):
        # Un humain n'est jamais refusé faute d'estimation : le lot est créé,
        # sans module, et l'avertissement est sur le lot rendu.
        with mock.patch("ameesh.work_estimate.automatic",
                        side_effect=RuntimeError("corpus unavailable")):
            item = work.add(self.db, title="human module down", type="evolution",
                            app="ameesh", size="s", actor="human:smichea",
                            require_estimate=True)
        self.assertIsNone(item.get("estimate_minutes"))
        self.assertEqual(item["estimate_warning"],
                         "module estimate unavailable: corpus unavailable")
        self.assertEqual(storage.of(self.db).work.estimates(item["id"]), [])

    def test_internal_creation_does_not_build_the_corpus(self):
        # Un appelant interne (empreinte, incident, paquet) peut tenir ses
        # propres verrous : il ne paie pas la construction du corpus.
        with mock.patch("ameesh.work_estimate.automatic") as automatic:
            with self.db.transaction() as tx:
                item = work.add(tx, title="internal incident", type="bug",
                                app="ameesh", actor="orch", priority=1)
        automatic.assert_not_called()
        self.assertEqual(item["state"], "intake")
        self.assertIsNone(item.get("estimate_minutes"))

    def test_internal_creation_already_assigned_is_estimated(self):
        # B de cx2 sur 4caf57cd6 : un lot créé déjà assigné (porteur de
        # requalification du train) est une assignation à la création ; le
        # module l'estime pour cet assigné même sans require_estimate.
        item = work.add(self.db, title="assigned at creation", type="evolution",
                        app="ameesh", size="s", actor="orch", assignee="dev-a")
        self.assertEqual(item["assignee"], "dev-a")
        self.assertEqual(item["estimate_source"], "module")
        self.assertEqual(item["estimate_minutes"], 240)
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["module"])
        self.assertEqual(rows[0]["minutes"], 240)

    def test_internal_assigned_creation_holds_when_the_module_fails(self):
        with mock.patch("ameesh.work_estimate.automatic",
                        side_effect=RuntimeError("corpus unavailable")):
            item = work.add(self.db, title="assigned module down", type="evolution",
                            app="ameesh", size="s", actor="orch", assignee="dev-a")
        self.assertEqual(item["assignee"], "dev-a")
        self.assertIn("module estimate unavailable", item["estimate_warning"])
        self.assertEqual(storage.of(self.db).work.estimates(item["id"]), [])

    def test_assignment_estimates_for_the_real_assignee(self):
        # a second corpus for dev-b: effort p50 2 h (60..180)
        for index, value in enumerate((60, 90, 120, 150, 180), start=1):
            self._delivered("dev-b %d" % index, assignee="dev-b",
                            minutes=float(value), effort="high",
                            model="gpt-6.1-sol")
        item = self._new(title="assigned lot", assignee=None)
        self.assertEqual(item["estimate_source"], "module")
        out = work.assign(self.db, item["id"], "dev-b", actor="orch", cfg=self.cfg)
        assigned = out["item"]
        self.assertEqual(assigned["assignee"], "dev-b")
        self.assertEqual(assigned["estimate_source"], "module")
        self.assertEqual(assigned["estimate_minutes"], 120)
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["module", "module"])
        self.assertEqual(rows[-1]["minutes"], 120)
        self.assertEqual(rows[-1]["p80_minutes"], 156)
        self.assertEqual(rows[-1]["delay_minutes"], 1440)

    def test_show_prints_the_module_delay_distinct_from_effort(self):
        item = self._new(title="effort and delay")
        proc = self.mesh("work", "show", str(item["id"]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # the effort line stays; the delay line says it is not the load
        self.assertIn("estimated 4 h of effort", proc.stdout)
        self.assertIn("delay    : 1 d 0 h p50 · 1 d 0 h p80 (for dates, not load)",
                      proc.stdout)

    def test_assignment_does_not_overwrite_a_human_estimate(self):
        item = self._new(title="human estimate", estimate="5h",
                         estimate_source="design")
        out = work.assign(self.db, item["id"], "dev-b", actor="orch", cfg=self.cfg)
        self.assertEqual(out["item"]["estimate_minutes"], 300)
        self.assertEqual(out["item"]["estimate_source"], "design")
        rows = storage.of(self.db).work.estimates(item["id"])
        # creation: human + module; assignment: a second module row for dev-b
        self.assertEqual([row["kind"] for row in rows],
                         ["human", "module", "module"])

    def test_show_prints_the_module_beside_a_diverging_human_estimate(self):
        item = self._new(title="too optimistic", estimate="30m",
                         estimate_source="design")
        proc = self.mesh("work", "show", str(item["id"]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # #10185: the human duration is compared to the module delay, not effort
        self.assertIn("module   : delay 1 d 0 h p50 · 1 d 0 h p80", proc.stdout)
        self.assertIn("human estimate 30 min is below 50% of p50", proc.stdout)

    def test_show_keeps_the_module_line_out_when_the_human_is_inside(self):
        item = self._new(title="inside the interval", estimate="1d",
                         estimate_source="design")
        proc = self.mesh("work", "show", str(item["id"]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("module   :", proc.stdout)

    def test_plan_prints_the_module_when_it_diverges(self):
        item = self._new(title="planned too long", estimate="4d",
                         estimate_source="design")
        proc = self.mesh("work", "plan", str(item["id"]),
                         "--start", "2026-12-10")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("module   : delay 1 d 0 h p50 · 1 d 0 h p80", proc.stdout)
        self.assertIn("human estimate 4 d 0 h is above p80", proc.stdout)
