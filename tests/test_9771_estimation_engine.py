# SPDX-License-Identifier: AGPL-3.0-only
"""#9771 — moteur statistique d'estimation : quantiles, groupes, repli.

Tests purs, sur données synthétiques : aucun accès à la base, au réseau ou à
l'horloge. Ils fixent le contrat `ameesh-estimate/1` (voir
`docs/design/estimation-engine.md`) et le comportement du repli : effectif par
grandeur, dimensions inconnues, étapes lues dans le groupe du délai.
"""
from __future__ import annotations

import builtins
import copy
import socket
import unittest
from unittest import mock

from ameesh import estimation_engine as engine


def _obs(project="p1", type_="evolution", size="m", profile="m/high",
         effort=None, delay=None, cost=None, stages=None, **extra):
    row = {"project": project, "type": type_, "size": size,
           "profile": profile}
    if effort is not None:
        row["effort_minutes"] = effort
    if delay is not None:
        row["delay_minutes"] = delay
    if cost is not None:
        row["cost_usd"] = cost
    if stages is not None:
        row["stages"] = stages
    row.update(extra)
    return row


def _many(project="p1", type_="evolution", size="m", profile="m/high",
          efforts=(), *, delay_shift=0, cost_shift=0.0, stages=None):
    return [_obs(project, type_, size, profile, effort=effort,
                 delay=effort + delay_shift, cost=effort / 100.0 + cost_shift,
                 stages=stages)
            for effort in efforts]


class QuantileTest(unittest.TestCase):

    def test_empty(self):
        self.assertIsNone(engine.quantile([], 0.5))

    def test_single_value(self):
        self.assertEqual(engine.quantile([10], 0.5), 10.0)
        self.assertEqual(engine.quantile([10], 0.8), 10.0)

    def test_median_interpolates(self):
        self.assertEqual(engine.quantile([10, 20], 0.5), 15.0)

    def test_p80_interpolates(self):
        self.assertEqual(engine.quantile([10, 20], 0.8), 18.0)
        self.assertEqual(engine.quantile([0, 10, 20, 30, 40], 0.8), 32.0)

    def test_six_values(self):
        values = [60, 70, 80, 90, 100, 120]
        self.assertEqual(engine.quantile(values, 0.5), 85.0)
        self.assertEqual(engine.quantile(values, 0.8), 100.0)

    def test_bounds(self):
        self.assertEqual(engine.quantile([10, 20], -1), 10.0)
        self.assertEqual(engine.quantile([10, 20], 2), 20.0)

    def test_digits_for_money(self):
        self.assertEqual(engine.quantile([0.1234567], 0.5, digits=6), 0.123457)


class ObservationTest(unittest.TestCase):

    def test_aliases_and_normalization(self):
        row = {"app": " AMEESH ", "type": "Evolution", "change_size": "Medium",
               "assignee": "a", "model": "deepseek-flash", "effort": "high",
               "agent_minutes": "95.5", "delay_minutes": 320,
               "usd": "1.234567", "id": 7,
               "assignment_minutes": "10", "work_minutes": 95.5,
               "stages": {"human": 5, "review": 100, "ci": None,
                          "delivery": 20}}
        out = engine.observation(row)
        self.assertEqual(out["project"], "ameesh")
        self.assertEqual(out["type"], "evolution")
        self.assertEqual(out["size"], "m")
        self.assertEqual(out["profile"], "deepseek-flash/high")
        self.assertEqual(out["effort_minutes"], 95.5)
        self.assertEqual(out["delay_minutes"], 320.0)
        self.assertEqual(out["cost_usd"], 1.234567)
        self.assertEqual(out["lot"], 7)
        self.assertEqual(out["stages"], {"assignment": 10.0, "work": 95.5,
                                         "human": 5.0, "review": 100.0,
                                         "delivery": 20.0})

    def test_flat_stage_key_wins_over_nested(self):
        out = engine.observation(_obs(stages={"ci": 10, "review": 20},
                                      ci_minutes=30))
        self.assertEqual(out["stages"]["ci"], 30.0)
        self.assertEqual(out["stages"]["review"], 20.0)

    def test_missing_and_invalid_values_are_holes(self):
        row = _obs(size="huge", effort=-1, delay=float("nan"), cost=True,
                   stages={"ci": -2, "review": "x", "human": 0})
        out = engine.observation(row)
        self.assertEqual(out["size"], engine.UNKNOWN)
        self.assertIsNone(out["effort_minutes"])
        self.assertIsNone(out["delay_minutes"])
        self.assertIsNone(out["cost_usd"])
        self.assertEqual(out["stages"], {"human": 0.0})

    def test_size_aliases(self):
        for raw, expected in (("s", "s"), ("Small", "s"), ("m", "m"),
                              ("MEDIUM", "m"), ("large", "l"), ("xl", "?")):
            self.assertEqual(engine.observation(_obs(size=raw))["size"], expected)

    def test_profile_is_derived_when_absent(self):
        out = engine.observation({"assignee": "a", "model": "m", "effort": "high"})
        self.assertEqual(out["profile"], "m/high")
        out = engine.observation({"assignee": "human:alice"})
        self.assertEqual(out["profile"], "human:alice")

    def test_incomplete_profile_is_unknown(self):
        for raw in ("?", "?/?", "m/?", "?/high", "human:?"):
            self.assertEqual(engine.observation(_obs(profile=raw))["profile"],
                             engine.UNKNOWN)

    def test_explicit_profile_wins(self):
        row = _obs(profile="explicit/high", assignee="a", model="other",
                   effort="low")
        self.assertEqual(engine.observation(row)["profile"], "explicit/high")

    def test_non_mapping_is_refused(self):
        with self.assertRaises(engine.EstimationError):
            engine.observation(["not", "a", "mapping"])
        with self.assertRaises(engine.EstimationError):
            engine.target_key(None)

    def test_observation_does_not_mutate_its_input(self):
        row = _obs(effort=10, delay=20, cost=3, stages={"ci": 1})
        before = copy.deepcopy(row)
        engine.observation(row)
        self.assertEqual(row, before)


class FallbackTest(unittest.TestCase):

    def _ladder(self):
        """2 exact, 4 same size, 4 same type, 5 another project."""
        rows = _many(efforts=(60, 70))
        rows += _many(profile="m/low", efforts=(80, 90, 100, 110))
        rows += _many(size="l", efforts=(200, 210, 220, 230))
        rows += _many(project="p2", efforts=(300, 310, 320, 330, 340))
        return rows

    def test_exact_group_is_used_when_enough(self):
        rows = _many(efforts=(60, 70, 80, 90, 100, 120))
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        for metric in ("effort", "delay", "cost"):
            self.assertEqual(out[metric]["level"], "project,type,size,profile")
            self.assertEqual(out[metric]["samples"], 6)
            self.assertFalse(out[metric]["insufficient"])
        self.assertEqual(out["effort"]["p50"], 85.0)
        self.assertEqual(out["effort"]["p80"], 100.0)

    def test_first_broader_group_is_selected(self):
        out = engine.build(self._ladder()).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        effort = out["effort"]
        self.assertEqual(effort["level"], "project,type,size")
        self.assertEqual(effort["group"], {"project": "p1", "type": "evolution",
                                          "size": "m"})
        self.assertEqual(effort["samples"], 6)
        self.assertEqual(effort["p50"], 85.0)
        self.assertEqual(effort["p80"], 100.0)
        self.assertEqual(len(effort["fallback"]), 2)
        self.assertEqual(effort["fallback"][0]["samples"], 2)
        self.assertFalse(effort["fallback"][0]["selected"])
        self.assertEqual(effort["fallback"][0]["reason"], "below_min_samples")
        self.assertEqual(effort["fallback"][1]["samples"], 6)
        self.assertTrue(effort["fallback"][1]["selected"])

    def test_fallback_continues_to_project_type(self):
        rows = _many(efforts=(60, 70))
        rows += _many(profile="m/low", efforts=(80, 90))
        rows += _many(size="l", efforts=(200, 210))
        rows += _many(project="p2", efforts=(300, 310, 320, 330, 340))
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["effort"]["level"], "project,type")
        self.assertEqual(out["effort"]["samples"], 6)
        self.assertEqual([e["samples"] for e in out["effort"]["fallback"]],
                         [2, 4, 6])

    def test_last_resort_is_the_type_table(self):
        rows = _many(project="p1", efforts=(60, 70))
        rows += _many(project="p2", efforts=(300, 310, 320, 330, 340))
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["effort"]["level"], "type")
        self.assertEqual(out["effort"]["samples"], 7)
        self.assertEqual(len(out["effort"]["fallback"]), 4)

    def test_insufficient_data_stays_visible(self):
        rows = _many(project="p2", type_="fix", efforts=(1, 2, 3, 4, 5))
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        effort = out["effort"]
        self.assertTrue(effort["insufficient"])
        self.assertIsNone(effort["p50"])
        self.assertIsNone(effort["p80"])
        self.assertEqual(effort["samples"], 0)
        self.assertIsNone(effort["level"])
        self.assertIsNone(effort["group"])
        self.assertEqual(len(effort["fallback"]), 4)
        self.assertTrue(all(not e["selected"] for e in effort["fallback"]))

    def test_effectif_is_per_metric(self):
        rows = []
        for i in range(6):
            rows.append(_obs(effort=60 + i * 10, delay=100 + i * 10,
                             cost=(1 + i * 0.1) if i < 2 else None))
        rows += [_obs(profile="m/low", effort=80 + i, delay=120 + i,
                      cost=2.0 + i) for i in range(4)]
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["effort"]["level"], "project,type,size,profile")
        self.assertEqual(out["delay"]["level"], "project,type,size,profile")
        self.assertEqual(out["cost"]["level"], "project,type,size")
        self.assertEqual(out["effort"]["samples"], 6)
        self.assertEqual(out["cost"]["samples"], 6)
        self.assertEqual(out["cost"]["fallback"][0]["samples"], 2)
        self.assertEqual(out["cost"]["fallback"][1]["samples"], 6)

    def test_unknown_size_skips_the_size_levels(self):
        out = engine.build(self._ladder()).estimate(
            {"project": "p1", "type": "evolution", "size": "?",
             "profile": "m/high"})
        self.assertEqual(out["effort"]["level"], "project,type")
        self.assertEqual(out["effort"]["fallback"][0]["reason"],
                         "unknown_dimension")
        self.assertEqual(out["effort"]["fallback"][0]["missing"], ["size"])
        self.assertEqual(out["effort"]["fallback"][1]["missing"], ["size"])

    def test_unknown_profile_skips_the_exact_level(self):
        out = engine.build(self._ladder()).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "?/?"})
        self.assertEqual(out["effort"]["level"], "project,type,size")
        self.assertEqual(out["effort"]["fallback"][0]["missing"], ["profile"])

    def test_unknown_project_falls_back_to_type(self):
        out = engine.build(self._ladder()).estimate(
            {"project": "?", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["effort"]["level"], "type")
        self.assertEqual([e["missing"] for e in out["effort"]["fallback"][:3]],
                         [["project"], ["project"], ["project"]])

    def test_unknown_type_has_no_table(self):
        out = engine.build(self._ladder()).estimate(
            {"project": "p1", "type": "?", "size": "m", "profile": "m/high"})
        self.assertTrue(out["effort"]["insufficient"])
        self.assertEqual([e["reason"] for e in out["effort"]["fallback"]],
                         ["unknown_dimension"] * 4)
        self.assertTrue(all(e["missing"] == ["type"]
                            for e in out["effort"]["fallback"]))

    def test_min_samples_is_configurable(self):
        rows = _many(efforts=(60, 70))
        out = engine.build(rows, min_samples=2).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["effort"]["level"], "project,type,size,profile")
        self.assertEqual(out["effort"]["samples"], 2)
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertTrue(out["effort"]["insufficient"])

    def test_invalid_min_samples(self):
        for bad in (0, -1, True, 1.5, "5"):
            with self.assertRaises(engine.EstimationError):
                engine.build([], min_samples=bad)


class StageTest(unittest.TestCase):

    def test_stages_are_read_in_the_delay_group(self):
        rows = []
        for i in range(2):
            rows.append(_obs(effort=60 + i, delay=100 + i,
                             stages={"human": 5 + i, "review": 10 + i}))
        for i in range(4):
            rows.append(_obs(profile="m/low", effort=70 + i, delay=110 + i,
                             stages={"human": 7 + i if i < 2 else None,
                                     "review": 12 + i}))
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["delay"]["level"], "project,type,size")
        self.assertEqual(out["delay"]["stages"]["human"]["samples"], 4)
        self.assertTrue(out["delay"]["stages"]["human"]["insufficient"])
        self.assertEqual(out["delay"]["stages"]["review"]["samples"], 6)
        self.assertFalse(out["delay"]["stages"]["review"]["insufficient"])

    def test_absent_stage_is_empty_never_invented(self):
        rows = _many(efforts=(60, 70, 80, 90, 100))
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        stages = out["delay"]["stages"]
        self.assertEqual(list(stages), list(engine.STAGES))
        for stage in engine.STAGES:
            self.assertEqual(stages[stage]["samples"], 0)
            self.assertIsNone(stages[stage]["p50"])
            self.assertTrue(stages[stage]["insufficient"])

    def test_stage_quantiles(self):
        values = (10, 20, 30, 40, 50, 60)
        rows = [_obs(effort=100 + i, delay=200 + i,
                     stages={"ci": value, "human": 0})
                for i, value in enumerate(values)]
        out = engine.build(rows).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        ci = out["delay"]["stages"]["ci"]
        self.assertEqual(ci["samples"], 6)
        self.assertEqual(ci["p50"], 35.0)
        self.assertEqual(ci["p80"], 50.0)
        self.assertEqual(out["delay"]["stages"]["human"]["p50"], 0.0)


class SchemaTest(unittest.TestCase):

    def setUp(self):
        self.rows = _many(efforts=(60, 70, 80, 90, 100, 120))
        self.target = {"lot": 9812, "project": "p1", "type": "evolution",
                       "size": "m", "profile": "m/high"}

    def test_shape(self):
        out = engine.build(self.rows).estimate(self.target)
        self.assertEqual(out["schema"], "ameesh-estimate/1")
        self.assertEqual(out["target"], self.target)
        self.assertEqual(out["min_samples"], engine.MIN_SAMPLES)
        self.assertEqual(out["observations"], 6)
        for metric in ("effort", "delay", "cost"):
            self.assertIn(metric, out)
            keys = {"unit", "p50", "p80", "samples", "level", "group",
                    "insufficient", "fallback"}
            if metric == "delay":
                keys.add("stages")
            else:
                keys.add("rework")  # #9772
            self.assertEqual(set(out[metric]), keys)
        self.assertEqual(out["effort"]["unit"], "minutes")
        self.assertEqual(out["delay"]["unit"], "minutes")
        self.assertEqual(out["cost"]["unit"], "USD")
        self.assertEqual(set(out["delay"]["stages"]), set(engine.STAGES))

    def test_no_clock_unless_given(self):
        model = engine.build(self.rows)
        self.assertNotIn("generated_ts", model.estimate(self.target))
        out = model.estimate(self.target, now=1_800_000_000.1234)
        self.assertEqual(out["generated_ts"], 1_800_000_000.123)

    def test_deterministic(self):
        model = engine.build(self.rows)
        self.assertEqual(model.estimate(self.target), model.estimate(self.target))

    def test_convenience_function(self):
        self.assertEqual(
            engine.estimate(self.rows, self.target),
            engine.build(self.rows).estimate(self.target))

    def test_cost_precision(self):
        rows = [_obs(effort=1, delay=2, cost=0.1234567)]
        out = engine.build(rows, min_samples=1).estimate(
            {"project": "p1", "type": "evolution", "size": "m",
             "profile": "m/high"})
        self.assertEqual(out["cost"]["p50"], 0.123457)


class TableTest(unittest.TestCase):

    def test_table_by_type_and_profile(self):
        rows = _many(efforts=(60, 70, 80))
        rows += _many(profile="m/low", efforts=(90, 100, 110))
        rows += _many(project="p2", profile="m/high", efforts=(200, 210))
        table = engine.build(rows, min_samples=3).table(("type", "profile"))
        self.assertEqual(len(table), 2)
        first = table[0]
        self.assertEqual(first["type"], "evolution")
        self.assertEqual(first["profile"], "m/high")
        self.assertEqual(first["level"], "type,profile")
        self.assertEqual(first["lots"], 5)
        self.assertEqual(first["effort"]["samples"], 5)
        self.assertEqual(first["effort"]["p50"], 80.0)
        self.assertFalse(first["effort"]["insufficient"])
        second = table[1]
        self.assertEqual(second["profile"], "m/low")
        self.assertEqual(second["lots"], 3)
        self.assertEqual(set(second["stages"]), set(engine.STAGES))

    def test_string_level_and_global_table(self):
        rows = _many(efforts=(60, 70, 80, 90, 100))
        model = engine.build(rows)
        self.assertEqual(model.table("project,type")[0]["lots"], 5)
        self.assertEqual(model.table(())[0]["lots"], 5)
        self.assertEqual(model.table(())[0]["level"], "*")
        self.assertEqual(model.table("type")[0]["type"], "evolution")

    def test_unknown_dimension_is_not_a_group(self):
        rows = _many(efforts=(60, 70)) + _many(profile="?/?", efforts=(80, 90))
        table = engine.build(rows).table(("profile",))
        self.assertEqual([row["profile"] for row in table], ["m/high"])
        self.assertEqual(table[0]["lots"], 2)

    def test_invalid_levels(self):
        model = engine.build([])
        for bad in ("nope", ("type", "type"), ("type", "nope"), 5):
            with self.assertRaises(engine.EstimationError):
                model.table(bad)

    def test_empty_table(self):
        self.assertEqual(engine.build([]).table(("type",)), [])


class PurityTest(unittest.TestCase):

    def test_inputs_are_not_mutated(self):
        rows = [_obs(effort=60 + i, delay=100 + i, cost=1 + i,
                     stages={"ci": i}) for i in range(5)]
        before = copy.deepcopy(rows)
        model = engine.build(rows)
        model.estimate({"project": "p1", "type": "evolution", "size": "m",
                        "profile": "m/high"})
        model.table(("type",))
        self.assertEqual(rows, before)

    def test_no_network_no_file_no_clock(self):
        rows = _many(efforts=(60, 70, 80, 90, 100))
        with mock.patch.object(socket, "socket",
                               side_effect=AssertionError("network access")), \
                mock.patch.object(builtins, "open",
                                  side_effect=AssertionError("file access")), \
                mock.patch("time.time",
                           side_effect=AssertionError("clock read")):
            model = engine.build(rows)
            out = model.estimate({"project": "p1", "type": "evolution",
                                  "size": "m", "profile": "m/high"})
            model.table(("type",))
            engine.estimate(rows, {"project": "p1", "type": "evolution",
                                   "size": "m", "profile": "m/high"})
        self.assertEqual(out["effort"]["samples"], 5)


if __name__ == "__main__":
    unittest.main()
