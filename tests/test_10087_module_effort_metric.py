# SPDX-License-Identifier: AGPL-3.0-only
"""#10087 : l'estimation du module est un EFFORT (p50 d'effort agent) ; le
biais par auteur (`work estimates`, table de référence → `estimate_bias`) et
le dépassement de `work show` la comparaient à la DURÉE (début → livraison),
d'où un biais ×19 et des OVERRUN ×22 fictifs. Chaque estimation se compare
désormais au réel de même nature : l'effort mesuré pour le module, la durée
pour les autres.
"""
from __future__ import annotations

import unittest

from ameesh import estimates, storage, work

from .support import PgTestCase

NOW = 1_800_000_000.0


def _row(i, by, est, duration, *, source=None, metric=None, effort=None):
    merged = NOW + i
    row = {"id": i, "type": "bug", "app": "p", "title": "lot %d" % i,
           "change_size": "s", "assignee": "dev1",
           "started_ts": merged - duration * 60, "merged_ts": merged,
           "estimate_minutes": est, "estimate_by": by, "estimate_source": source,
           "estimate_metric": metric, "late": False, "revisions": 1}
    if effort is not None:
        row["effort_minutes"] = effort
    return row


def _module(i, effort=None):
    # 10 min d'effort estimées, livré en 2 h pour `effort` min d'effort mesuré
    return _row(i, "module", 10, 120, source="module", metric="effort", effort=effort)


class SameMetricTest(unittest.TestCase):

    def test_metric(self):
        self.assertEqual(estimates.estimate_metric({"estimate_source": "module"}), "effort")
        self.assertEqual(estimates.estimate_metric({"estimate_source": "design"}),
                         "duration")
        self.assertEqual(estimates.estimate_metric({"estimate_metric": "effort"}), "effort")

    def test_report_compares_effort_to_effort(self):
        rows = [_module(1, 12), _module(2, 12), _module(3, 12), _module(4),
                _row(5, "orch", 60, 90)]
        rep = estimates.build(rows, now=NOW)
        by = {g["key"]: g for g in rep["by_author"]}
        # ×1,2 (12 / 10), pas ×12 (120 / 10)
        self.assertEqual(by["module"]["median"], 1.2)
        self.assertEqual(by["module"]["lots"], 3)
        self.assertEqual(by["orch"]["median"], 1.5)
        lot = next(l for l in rep["lots"] if l["id"] == 1)
        self.assertEqual((lot["metric"], lot["actual_minutes"]), ("effort", 12.0))
        # sans effort mesuré, le lot est écarté, pas comparé à sa durée
        self.assertEqual(rep["excluded"]["no_effort"], 1)
        self.assertEqual(rep["excluded"]["no_effort_ids"], [4])
        self.assertIn("1 estimated in effort without a measured effort",
                      estimates.format_report(rep))

    def test_reference_bias_compares_effort_to_effort(self):
        rows = [_module(i, 12) for i in range(1, 6)] + [_module(6)]
        body = estimates.build_reference(rows, {}, now=NOW)
        module = next(e for e in body["estimators"] if e["estimator"] == "module")
        self.assertEqual(module["lots"], 5)
        self.assertEqual(module["median_ratio"], 1.2)
        self.assertFalse(module["biased"])
        self.assertEqual(body["bias"], [])
        # les groupes de durée restent des durées (2 h)
        self.assertTrue(body["groups"])
        self.assertTrue(all(g["median_minutes"] == 120.0 for g in body["groups"]))

    def test_view_no_overrun_against_elapsed_time(self):
        item = {"estimate_minutes": 12, "estimate_source": "module",
                "state": "build", "started_ts": NOW - 4 * 3600}
        v = estimates.view(item, now=NOW)
        self.assertEqual(v["metric"], "effort")
        self.assertFalse(v["overrun"])
        self.assertIsNone(v["ratio"])
        self.assertNotIn("OVERRUN", v["label"])
        self.assertIn("estimated 12 min of effort", v["label"])
        self.assertEqual(estimates.cell(v), "4h/12m")
        # une estimation humaine en durée garde son dépassement
        human = estimates.view(dict(item, estimate_source="design"), now=NOW)
        self.assertTrue(human["overrun"])

    def test_view_delivered_with_measured_effort(self):
        item = {"estimate_minutes": 10, "estimate_source": "module",
                "state": "merged", "started_ts": NOW - 7200, "effort_minutes": 12}
        v = estimates.view(item, merged_ts=NOW)
        self.assertEqual((v["actual_minutes"], v["effort_minutes"]), (120.0, 12.0))
        self.assertEqual((v["ratio"], v["gap_minutes"]), (1.2, 2.0))
        self.assertIn("effort 12 min (+2 min, ×1.2)", v["label"])


class ModuleEffortPgTest(PgTestCase):

    def test_history_carries_metric_and_report_reads_effort(self):
        lot = work.add(self.db, title="module estimated", type="bug", app="p")
        st = storage.of(self.db).work
        st.record_module_estimate(lot["id"], minutes=10, p80=20, metric="effort")
        work.move(self.db, lot["id"], "build")
        work.close_merged(self.db, lot["id"], sha="abcdef1")

        history = st.estimate_history(app="p", limit=10)
        self.assertEqual((history[0]["estimate_minutes"], history[0]["estimate_source"],
                          history[0]["estimate_metric"]), (10, "module", "effort"))

        # pas encore d'effort mesuré : écarté, jamais comparé à la durée
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["lots"], [])
        self.assertEqual(report["excluded"]["no_effort_ids"], [lot["id"]])

        st.save_measure(lot["id"], dict(started_ts=1000.0, merged_ts=8200.0,
                                        total_minutes=120.0, agent_minutes=12.0,
                                        ci_minutes=None, review_minutes=0.0,
                                        human_minutes=0.0, agent_source="turns"))
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["lots"][0]["actual_minutes"], 12.0)
        self.assertEqual(report["lots"][0]["ratio"], 1.2)

    def test_human_estimate_has_no_metric(self):
        lot = work.add(self.db, title="human estimated", type="bug", app="p",
                       actor="dev5", estimate="2h", estimate_source="design")
        work.move(self.db, lot["id"], "build")
        work.close_merged(self.db, lot["id"], sha="abcdef1")
        history = storage.of(self.db).work.estimate_history(app="p", limit=10)
        self.assertIsNone(history[0]["estimate_metric"])
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["lots"][0]["metric"], "duration")


if __name__ == "__main__":
    unittest.main()
