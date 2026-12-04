# SPDX-License-Identifier: AGPL-3.0-only
"""#9772 — moteur d'estimation : lots similaires, coût de reprise, abandon.

Données synthétiques uniquement : une chaîne remplacé → remplaçant, un
découpage, un abandon, et l'effet de chacun sur p50/p80 (#7034 §§3, 11).
"""
from __future__ import annotations

import builtins
import copy
import socket
import unittest
from unittest import mock

from ameesh import estimation_engine as engine

TARGET = {"project": "p1", "type": "evolution", "size": "m",
          "profile": "m/high"}


def _lot(lot, effort=None, cost=None, *, profile="m/high", project="p1",
         **extra):
    row = {"lot": lot, "project": project, "type": "evolution", "size": "m",
           "profile": profile}
    if effort is not None:
        row["effort_minutes"] = effort
        row["delay_minutes"] = effort * 2
    if cost is not None:
        row["cost_usd"] = cost
    row.update(extra)
    return row


def _delivered():
    """Cinq lots livrés : efforts 60..100, coûts 1..5."""
    return [_lot(100 + i, 60 + 10 * i, float(1 + i)) for i in range(5)]


class ReworkChainTest(unittest.TestCase):

    def test_superseded_lot_is_carried_by_its_successor(self):
        rows = _delivered() + [
            _lot(90, 200, 4.0, close_reason="superseded", superseded_by=104)]
        model = engine.build(rows)
        self.assertEqual(len(model), 5)
        self.assertEqual(len(model.ended), 1)
        successor = [m for m in model.observations if m["lot"] == 104][0]
        self.assertEqual(successor["effort_minutes"], 300.0)
        self.assertEqual(successor["effort_own_minutes"], 100.0)
        self.assertEqual(successor["cost_usd"], 9.0)
        self.assertEqual(successor["rework"], {"lots": [90],
                                               "effort_minutes": 200.0,
                                               "cost_usd": 4.0})
        self.assertEqual(model.rework_pending, [])

    def test_rework_moves_p50_and_p80(self):
        base = engine.build(_delivered()).estimate(TARGET)
        out = engine.build(_delivered() + [
            _lot(90, 200, 4.0, close_reason="superseded", superseded_by=104),
            _lot(91, 100, 2.0, close_reason="superseded", superseded_by=103),
        ]).estimate(TARGET)
        # efforts 60, 70, 80, 90+100, 100+200
        self.assertEqual((base["effort"]["p50"], base["effort"]["p80"]),
                         (80.0, 92.0))
        self.assertEqual((out["effort"]["p50"], out["effort"]["p80"]),
                         (80.0, 212.0))
        self.assertEqual(out["effort"]["samples"], 5)
        self.assertEqual(out["effort"]["rework"],
                         {"lots": 2, "p50_without": 80.0, "p80_without": 92.0})
        # coûts 1, 2, 3, 4+2, 5+4
        self.assertEqual(out["cost"]["p50"], 3.0)
        self.assertEqual(out["cost"]["p80"], 6.6)
        self.assertEqual(out["cost"]["rework"]["p80_without"], 4.2)
        # le délai ne reçoit pas de reprise : il est mesuré depuis la demande
        self.assertEqual(out["delay"]["p80"], base["delay"]["p80"])
        self.assertEqual(base["effort"]["rework"],
                         {"lots": 0, "p50_without": 80.0, "p80_without": 92.0})

    def test_chain_of_two_replacements(self):
        rows = _delivered() + [
            _lot(80, 30, 1.0, close_reason="superseded", superseded_by=81),
            _lot(81, 50, 2.0, close_reason="superseded", superseded_by="#104")]
        model = engine.build(rows)
        successor = [m for m in model.observations if m["lot"] == 104][0]
        self.assertEqual(successor["effort_minutes"], 180.0)
        self.assertEqual(successor["cost_usd"], 8.0)
        self.assertEqual(successor["rework"]["lots"], [80, 81])

    def test_split_shares_the_cost_equally(self):
        rows = _delivered() + [
            _lot(70, 60, 3.0, close_reason="split", superseded_by=[103, 104])]
        model = engine.build(rows)
        by_lot = {m["lot"]: m for m in model.observations}
        self.assertEqual(by_lot[103]["effort_minutes"], 120.0)
        self.assertEqual(by_lot[104]["effort_minutes"], 130.0)
        self.assertEqual(by_lot[103]["rework"]["cost_usd"], 1.5)
        self.assertEqual(by_lot[104]["cost_usd"], 6.5)
        self.assertNotIn("rework", by_lot[100])

    def test_successor_without_known_end_keeps_the_share_pending(self):
        rows = _delivered() + [
            _lot(60, 40, 1.0, close_reason="superseded", superseded_by=[104, 999]),
            _lot(61, 10, None, close_reason="superseded"),
            _lot(62, 10, None, close_reason="superseded", superseded_by=63),
            _lot(63, 10, None, close_reason="superseded", superseded_by=62),
            _lot(64, 20, None, close_reason="superseded", superseded_by=65),
            _lot(65, 5, None, close_reason="abandoned")]
        model = engine.build(rows)
        reasons = sorted((p["lot"], p["reason"]) for p in model.rework_pending)
        self.assertEqual(reasons, [(60, "unknown_successor"),
                                   (61, "no_successor"), (62, "cycle"),
                                   (63, "cycle"), (64, "abandoned_successor")])
        pending = [p for p in model.rework_pending if p["lot"] == 60][0]
        self.assertEqual((pending["successor"], pending["share"],
                          pending["effort_minutes"]), (999, 0.5, 20.0))
        successor = [m for m in model.observations if m["lot"] == 104][0]
        self.assertEqual(successor["effort_minutes"], 120.0)
        out = model.estimate(TARGET)
        self.assertEqual(out["rework_pending"], 5)

    def test_own_hole_stays_a_hole(self):
        rows = [_lot(1, None, 1.0),
                _lot(2, 30, None, close_reason="superseded", superseded_by=1)]
        member = engine.build(rows).observations[0]
        self.assertIsNone(member["effort_minutes"])
        self.assertEqual(member["rework"]["effort_minutes"], 30.0)
        self.assertEqual(member["cost_usd"], 1.0)
        self.assertIsNone(member["rework"]["cost_usd"])

    def test_successors_without_reason_mean_superseded(self):
        obs = engine.observation(_lot(5, 10, replaced_by="7, 6"))
        self.assertEqual(obs["outcome"], "superseded")
        self.assertEqual(obs["superseded_by"], (6, 7))

    def test_outcome_aliases_and_refusal(self):
        self.assertEqual(engine.observation(_lot(1, close_reason="Découpé"))
                         ["outcome"], "split")
        self.assertEqual(engine.observation(_lot(1, outcome="abandonné"))
                         ["outcome"], "abandoned")
        self.assertEqual(engine.observation(_lot(1))["outcome"], "delivered")
        with self.assertRaises(engine.EstimationError):
            engine.observation(_lot(1, close_reason="lost"))
        with self.assertRaises(engine.EstimationError):
            engine.observation(_lot(1, superseded_by="abc"))
        with self.assertRaises(engine.EstimationError):
            engine.observation(_lot(1, superseded_by=[True]))


class AbandonmentTest(unittest.TestCase):

    def rows(self):
        return _delivered() + [
            _lot(50, 500, 20.0, close_reason="abandoned"),
            _lot(51, 10, 1.0, close_reason="superseded", superseded_by=100),
            _lot(52, 10, 1.0, close_reason="abandoned", profile="other/low"),
            _lot(53, 10, 1.0, close_reason="abandoned", profile="?/?")]

    def test_abandoned_lot_stays_out_of_the_quantiles(self):
        base = engine.build(_delivered()).estimate(TARGET)
        out = engine.build(_delivered() + [
            _lot(50, 500, 20.0, close_reason="abandoned")]).estimate(TARGET)
        for metric in ("effort", "delay", "cost"):
            self.assertEqual(out[metric]["p50"], base[metric]["p50"])
            self.assertEqual(out[metric]["p80"], base[metric]["p80"])
        self.assertEqual(out["observations"], 5)

    def test_rate_by_profile(self):
        model = engine.build(self.rows())
        self.assertEqual(model.abandonment("m/high"),
                         {"profile": "m/high", "lots": 7, "abandoned": 1,
                          "rate": 0.1429, "insufficient": False})
        self.assertEqual(model.abandonment(),
                         [{"profile": "m/high", "lots": 7, "abandoned": 1,
                           "rate": 0.1429, "insufficient": False},
                          {"profile": "other/low", "lots": 1, "abandoned": 1,
                           "rate": 1.0, "insufficient": True}])

    def test_estimate_carries_the_target_profile_rate(self):
        out = engine.build(self.rows()).estimate(TARGET)
        self.assertEqual(out["abandonment"]["rate"], 0.1429)
        unknown = engine.build(self.rows()).estimate(dict(TARGET, profile="?"))
        self.assertEqual(unknown["abandonment"],
                         {"profile": "?", "lots": 0, "abandoned": 0,
                          "rate": None, "insufficient": True})


class SimilarTest(unittest.TestCase):

    def rows(self):
        return [
            _lot(1, 60, 1.0, title="Estimation des lots par profil d'exécutant"),
            _lot(2, 90, 2.0, title="Moteur estimation : lots livrés par profil",
                 body="voir src/ameesh/estimates.py"),
            _lot(3, 30, 0.5, title="Page d'accueil",
                 body="corrige src/ameesh/estimates.py:120"),
            _lot(4, 45, 0.7, title="Rien à voir"),
            _lot(5, 80, 1.5, title="Estimation des lots par profil d'exécutant",
                 project="p2"),
        ]

    def target(self, **extra):
        return {**TARGET, "lot": 9,
                "title": "Estimation des lots par profil livrés",
                "body": "dans src/ameesh/estimates.py", **extra}

    def test_title_and_path_like_work_add(self):
        out = engine.build(self.rows()).similar(self.target())
        self.assertEqual([lot["lot"] for lot in out["lots"]], [2, 3, 1])
        self.assertEqual(out["matches"], 3)
        first = out["lots"][0]
        self.assertEqual(first["motifs"][0], "même fichier src/ameesh/estimates.py")
        self.assertTrue(first["motifs"][1].startswith("titre proche ("))
        self.assertEqual((first["effort_minutes"], first["delay_minutes"],
                          first["cost_usd"]), (90.0, 180.0, 2.0))
        self.assertEqual(out["effort"]["samples"], 3)
        self.assertEqual(out["effort"]["p50"], 60.0)
        self.assertTrue(out["effort"]["insufficient"])

    def test_same_project_only_and_self_excluded(self):
        out = engine.build(self.rows()).similar(self.target(lot=2))
        self.assertNotIn(2, [lot["lot"] for lot in out["lots"]])
        self.assertNotIn(5, [lot["lot"] for lot in out["lots"]])
        anywhere = engine.build(self.rows()).similar(self.target(project="?"))
        self.assertIn(5, [lot["lot"] for lot in anywhere["lots"]])

    def test_limit_keeps_the_count(self):
        out = engine.build(self.rows()).similar(self.target(), limit=1)
        self.assertEqual([lot["lot"] for lot in out["lots"]], [2])
        self.assertEqual(out["matches"], 3)

    def test_no_text_no_similar(self):
        out = engine.build(self.rows()).estimate(TARGET)
        self.assertEqual(out["similar"]["matches"], 0)
        self.assertEqual(out["similar"]["lots"], [])
        self.assertIsNone(out["similar"]["effort"]["p50"])

    def test_similar_lots_show_their_rework_and_do_not_pick_the_group(self):
        rows = self.rows() + [
            _lot(0, 40, 1.0, close_reason="superseded", superseded_by=2,
                 title="Estimation des lots par profil livrés")]
        out = engine.build(rows, min_samples=4).estimate(self.target())
        lots = {lot["lot"]: lot for lot in out["similar"]["lots"]}
        self.assertNotIn(0, lots)  # un lot remplacé n'est pas un lot livré
        self.assertEqual(lots[2]["effort_minutes"], 130.0)
        self.assertEqual(lots[2]["rework"]["lots"], [0])
        self.assertEqual(out["effort"]["level"], "project,type,size,profile")
        self.assertEqual(out["effort"]["samples"], 4)


class PurityTest(unittest.TestCase):

    def rows(self):
        return _delivered() + [
            _lot(90, 200, 4.0, close_reason="split", superseded_by=[103, 104],
                 title="Estimation des lots", body="src/ameesh/estimates.py"),
            _lot(50, 10, 1.0, close_reason="abandoned")]

    def test_inputs_are_not_mutated(self):
        rows = self.rows()
        before = copy.deepcopy(rows)
        engine.build(rows).estimate(dict(TARGET, title="Estimation des lots"))
        self.assertEqual(rows, before)

    def test_no_network_no_file_no_clock(self):
        rows = self.rows()
        with mock.patch.object(socket, "socket",
                               side_effect=AssertionError("network access")), \
                mock.patch.object(builtins, "open",
                                  side_effect=AssertionError("file access")), \
                mock.patch("time.time",
                           side_effect=AssertionError("clock read")):
            out = engine.estimate(rows, dict(TARGET, title="Estimation lots",
                                             body="src/ameesh/estimates.py"))
        self.assertEqual(out["effort"]["rework"]["lots"], 2)

    def test_deterministic(self):
        target = dict(TARGET, title="Estimation des lots par profil")
        self.assertEqual(engine.build(self.rows()).estimate(target),
                         engine.build(self.rows()).estimate(target))


if __name__ == "__main__":
    unittest.main()
