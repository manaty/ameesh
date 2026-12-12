# SPDX-License-Identifier: AGPL-3.0-only
"""#10183 — the widest-level (`type`) fallback is in force automatically.

Owner decision #250095 (human:smichea, 2026-12-12, signed) chose ``auto``:
a lot with no estimate whose best group is the widest level (the type alone)
receives that fallback automatically, in force; its level and samples are
exposed by #10181 so a client can show it as low confidence without dropping
the lot.

The corpus below has five delivered ``evolution`` lots spread over four
projects, so a lot of project ``corpus-a`` has a project/type group of only
two samples (below the threshold) while the type group carries all five.
The fallback path therefore climbs to the type-only level, exactly the shape
of the unsized backlog targeted by issue #7323 §1.
"""
from __future__ import annotations

from ameesh import storage, work, work_estimate

from .support import PgTestCase

SHA = "0123456789abcdef0123456789abcdef01234567"


class TypeFallbackAutoTest(PgTestCase):
    """Five delivered evolutions make the type group; no project-level group
    reaches the threshold."""

    def _delivered(self, title, *, app, minutes, effort="max"):
        lot = work.add(self.db, title=title, type="evolution", app=app,
                       size="s", actor="orch")
        work.close_merged(self.db, lot["id"], sha=SHA, actor="orch")
        self.db.execute(
            "UPDATE work_items SET assignee = 'dev-a',"
            " created_at = now() - interval '2 days',"
            " started_at = now() - interval '1 day 12 hours' WHERE id = %s",
            (lot["id"],))
        self.db.execute(
            "UPDATE work_item_milestones SET at = now() - interval '1 day'"
            " WHERE work_item_id = %s AND kind = 'merged'", (lot["id"],))
        self.db.execute(
            "INSERT INTO work_item_measures (work_item_id, started_at,"
            " merged_at, total_minutes, agent_minutes, ci_minutes,"
            " review_minutes, human_minutes) VALUES (%s,"
            " now() - interval '1 day 12 hours', now() - interval '1 day',"
            " 1440, %s, 20, 60, 30)", (lot["id"], minutes))
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, turn, model, effort, usd,"
            " recorded_at, work_item_id, started_at) VALUES"
            " ('dev-a', 'deepseek', %s, 'deepseek-flash', %s, 1.0,"
            " now() - interval '1 day', %s, now() - interval '1 day 6 hours')",
            ("turn-%s" % lot["id"], effort, lot["id"]))
        return lot

    def setUp(self):
        super().setUp()
        self.register("dev-a", "deepseek", model="deepseek-flash", cwd=self.tmp)
        self.db.execute(
            "UPDATE agent_registry SET effort = 'max' WHERE name = 'dev-a'")
        # 60, 90, 120, 150, 180 minutes: type-level p50 120, p80 156.
        self._delivered("corpus a1", app="corpus-a", minutes=60.0)
        self._delivered("corpus a2", app="corpus-a", minutes=90.0)
        self._delivered("corpus b1", app="corpus-b", minutes=120.0)
        self._delivered("corpus c1", app="corpus-c", minutes=150.0)
        self._delivered("corpus d1", app="corpus-d", minutes=180.0)

    def _automatic(self, **kwargs):
        fields = dict(project="corpus-a", type="evolution", size="",
                      cfg=self.cfg)
        fields.update(kwargs)
        return work_estimate.automatic(self.db, **fields)

    def test_the_fallback_climbs_to_the_type_level_and_names_its_group(self):
        module = self._automatic()
        self.assertEqual(module["group"], {"type": "evolution"})
        self.assertEqual(module["samples"], 5)
        self.assertEqual(module["minutes"], 120)
        self.assertEqual(module["p80_minutes"], 156)
        self.assertEqual(module["metric"], "effort")

    def test_creation_poses_the_type_fallback_in_force(self):
        # No declared size: the project/type group (2 samples) is below the
        # threshold and the type group (5) is selected — the issue #7323
        # §1 shape.
        item = work.add(self.db, title="unsized evolution", type="evolution",
                        app="corpus-a", actor="dev-a", require_estimate=True)
        self.assertEqual(item["estimate_minutes"], 120)
        self.assertEqual(item["estimate_source"], "module")
        self.assertEqual(item["estimate_by"], "module")
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["module"])
        self.assertEqual(rows[0]["minutes"], 120)
        self.assertEqual(rows[0]["p80_minutes"], 156)
        self.assertEqual(rows[0]["metric"], "effort")

    def test_a_human_estimate_stays_in_force_in_front_of_the_type_fallback(self):
        item = work.add(self.db, title="human estimate", type="evolution",
                        app="corpus-a", actor="dev-a",
                        estimate="30m", estimate_source="design",
                        require_estimate=True)
        self.assertEqual(item["estimate_minutes"], 30)
        self.assertEqual(item["estimate_source"], "design")
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["human", "module"])
        self.assertEqual(rows[1]["minutes"], 120)

    def test_assignment_poses_the_type_fallback_for_the_real_assignee(self):
        item = work.add(self.db, title="internal unassigned", type="evolution",
                        app="corpus-a", actor="orch")
        self.assertIsNone(item.get("estimate_minutes"))
        out = work.assign(self.db, item["id"], "dev-a", actor="orch",
                          cfg=self.cfg)
        self.assertEqual(out["item"]["assignee"], "dev-a")
        self.assertEqual(out["item"]["estimate_minutes"], 120)
        self.assertEqual(out["item"]["estimate_source"], "module")
        rows = storage.of(self.db).work.estimates(item["id"])
        self.assertEqual([row["kind"] for row in rows], ["module"])

    def test_without_any_group_the_lot_stays_unestimated(self):
        # The decision only covers a fallback the corpus can place: a type
        # with no delivered lot keeps the former refusal.
        with self.assertRaises(work.WorkError) as caught:
            work.add(self.db, title="no corpus", type="bug", app="corpus-a",
                     actor="dev-a", require_estimate=True)
        self.assertIn("estimate required", str(caught.exception))
