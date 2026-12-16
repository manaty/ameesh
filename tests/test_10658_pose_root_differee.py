# SPDX-License-Identifier: AGPL-3.0-only
"""#10658 : une pose root différée par décision du pilote, datée et motivée.

Constat (#10606, 16/12) : mesh-design a différé la pose du helper root et
levé le hold du lot livré ; la sonde l'a reposé à la même minute, et le lot
livré est resté une attente de plus de 2 h jusqu'à la borne globale. Les
témoins : le différé lève la retenue du lot livré et la porte, en « attente
owner », sur le lot de pose ; une release postérieure reste couverte ; un
différé échu ou une version posée qui régresse rendent la retenue au lot
livré ; seul un pilote décide.
"""
from __future__ import annotations

import datetime as dt
import types
import unittest
from unittest import mock

from ameesh import deployed_components as dc
from ameesh import planned_waits
from ameesh import undeployed_holds as uh

from tests.test_10439_undeployed_holds import (BOUNDS, MAP, REGISTRY, lot,
                                               pair, release, report,
                                               touched)

NOW = 2000.0
DAY = 86400.0
NOTE = ("unhold: pose différée — vm-adapter jusqu'au 2026-12-23 : le delta "
        "n'ajoute que du chronométrage ; pose groupée au prochain geste root")


def deferral(*, until=NOW + DAY, ident=10439, by="mesh-design"):
    return {ident: {"vm-adapter": uh.Deferral(ident, "vm-adapter", by,
                                              NOW - 60.0, until, "motif")}}


def behind(observed=None):
    value = pair("bg", "vm-adapter", dc.BEHIND, age_s=100.0)
    return value if observed is None else value.__class__(
        **dict(value.__dict__, observed=observed))


def plans_for(*, held=True, deferrals=None, pose_holds=None, forward=None,
              rel=None, pairs=None, lots=None):
    impact = touched("deploy/root/x.py")
    return uh.assess(
        lots or [lot(impact)],
        report=report(pairs or [behind()], rel=rel), bounds=BOUNDS,
        registry=REGISTRY,
        current={10439: {"vm-adapter": NOW - 30.0}} if held else {},
        now=NOW, footprint_lots={("bg", "vm-adapter"): 777},
        deferrals=deferrals, pose_holds=pose_holds, forward=forward)


def by_action(plans, component="vm-adapter"):
    out = {}
    for plan in plans:
        if plan.component == component:
            out.setdefault(plan.action, []).append(plan)
    return out


class GrammarTest(unittest.TestCase):
    def test_dated_and_motivated_decision_parses(self):
        name, until, reason = uh.parse_deferral(NOTE)
        self.assertEqual("vm-adapter", name)
        end = dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(end, until)            # fin du jour, UTC
        self.assertIn("chronométrage", reason)
        self.assertTrue(planned_waits.is_lift_note(NOTE))

    def test_english_and_time_forms(self):
        parsed = uh.parse_deferral(
            "unhold: deferred install - adapter-reinstall until "
            "2026-12-20T12:00Z : grouped with the next owner root gesture")
        self.assertEqual("adapter-reinstall", parsed[0])
        self.assertEqual(dt.datetime(2026, 12, 20, 12, tzinfo=dt.timezone.utc)
                         .timestamp(), parsed[1])

    def test_undated_or_unmotivated_note_is_not_a_decision(self):
        self.assertIsNone(uh.parse_deferral(
            "unhold: pose différée — vm-adapter : motif"))
        self.assertIsNone(uh.parse_deferral(
            "unhold: pose différée — vm-adapter jusqu'au 2026-12-23 :"))
        self.assertIsNone(uh.parse_deferral(
            "unhold: pilot, decision (b). grouped with next root gesture"))

    def test_only_a_pilot_decides_and_the_latest_wins(self):
        events = [
            {"id": 1, "work_item_id": 10606, "actor": "impl-3",
             "created_ts": 10.0, "note": NOTE},
            {"id": 2, "work_item_id": 10606, "actor": "mesh-design",
             "created_ts": 20.0, "note": NOTE},
            {"id": 3, "work_item_id": 10606, "actor": "mesh-design",
             "created_ts": 30.0,
             "note": NOTE.replace("2026-12-23", "2026-12-30")}]
        out = uh.deferrals_from_events(
            events, lambda who: who == "mesh-design")
        found = out[10606]["vm-adapter"]
        self.assertEqual(("mesh-design", 30.0), (found.by, found.since))
        self.assertEqual({}, uh.deferrals_from_events(
            events[:1], lambda who: who == "mesh-design"))


class AssessDeferralTest(unittest.TestCase):
    def test_deferral_holds_the_pose_lot_not_the_delivered_lot(self):
        # Témoin rouge avant le correctif : la sonde reposait la retenue sur
        # le lot livré au passage qui suivait la levée du pilote.
        plans = by_action(plans_for(held=False, deferrals=deferral()))
        self.assertNotIn("pose", plans)
        [defer] = plans["defer"]
        self.assertEqual((777,), defer.footprint_lots)
        self.assertEqual(10439, defer.lot)
        external = planned_waits.external_hold(defer.note)
        self.assertEqual("owner", external["executor"])
        self.assertTrue(external["due"])
        self.assertEqual("?", uh.baseline_of(defer.note))

    def test_a_reposed_hold_is_lifted_by_the_mechanical_actor(self):
        plans = by_action(plans_for(held=True, deferrals=deferral()))
        [lift] = plans["lift"]
        self.assertTrue(lift.note.startswith("unhold: différé du pilote"))
        self.assertIsNone(uh.parse_deferral(lift.note))
        self.assertEqual(1, len(plans["defer"]))

    def test_a_later_release_stays_covered(self):
        held = {("bg", "vm-adapter"): {"lot": 777, "baseline": "abc1234"}}
        plans = plans_for(held=False, deferrals=deferral(), pose_holds=held,
                          rel=release(sha="c" * 40, version="2.36.0"),
                          pairs=[behind("abc1234def0")])
        self.assertEqual([], [p for p in plans if p.component == "vm-adapter"])

    def test_expired_decision_returns_the_hold_to_the_delivered_lot(self):
        held = {("bg", "vm-adapter"): {"lot": 777, "baseline": "?"}}
        plans = by_action(plans_for(held=False,
                                    deferrals=deferral(until=NOW - 1.0),
                                    pose_holds=held))
        self.assertEqual(1, len(plans["pose"]))
        [undefer] = plans["undefer"]
        self.assertEqual((777,), undefer.footprint_lots)
        self.assertIn("échue", undefer.note)

    def test_regressed_install_returns_the_hold(self):
        held = {("bg", "vm-adapter"): {"lot": 777, "baseline": "abc1234"}}
        plans = by_action(plans_for(
            held=False, deferrals=deferral(), pose_holds=held,
            pairs=[behind("0001111")], forward=lambda base, seen: False))
        self.assertEqual(1, len(plans["pose"]))
        self.assertIn("régressée", plans["undefer"][0].note)
        # Une version prouvée postérieure reste couverte.
        plans = plans_for(held=False, deferrals=deferral(), pose_holds=held,
                          pairs=[behind("0001111")],
                          forward=lambda base, seen: True)
        self.assertEqual([], list(plans))

    def test_tag_baseline_regression_is_detected(self):
        # B de docs-01 : un composant root à empreinte publie son tag.
        defer = by_action(plans_for(held=False, deferrals=deferral(),
                                    pairs=[behind("v2.32.4")]))["defer"][0]
        self.assertEqual("v2.32.4", uh.baseline_of(defer.note))
        held = {("bg", "vm-adapter"): {"lot": 777, "baseline": "v2.32.4"}}
        plans = by_action(plans_for(
            held=False, deferrals=deferral(), pose_holds=held,
            pairs=[behind("v2.31.0")], forward=lambda base, seen: True))
        self.assertEqual(1, len(plans["pose"]))
        plans = plans_for(held=False, deferrals=deferral(), pose_holds=held,
                          pairs=[behind("v2.33.0")],
                          forward=lambda base, seen: False)
        self.assertEqual([], list(plans))

    def test_shared_pose_lot_stays_held_while_another_decision_covers(self):
        impact = touched("deploy/root/x.py")
        decisions = dict(deferral(ident=1, until=NOW - 1.0))
        decisions.update(deferral(ident=2))
        held = {("bg", "vm-adapter"): {"lot": 777, "baseline": "?"}}
        plans = by_action(plans_for(
            held=False, deferrals=decisions, pose_holds=held,
            lots=[lot(impact, ident=1), lot(impact, ident=2)]))
        self.assertNotIn("undefer", plans)
        self.assertEqual([1], [p.lot for p in plans["pose"]])

    def test_without_decision_nothing_changes(self):
        plans = by_action(plans_for(held=False))
        self.assertEqual(1, len(plans["pose"]))
        self.assertIn("pose différée", plans["pose"][0].note)
        self.assertNotIn("defer", plans)


class DebitDeferralTest(unittest.TestCase):
    """B de docs-01 : l'attente owner du lot de pose est une attente externe
    du débit, avec son échéance lisible."""

    def note(self):
        return by_action(plans_for(held=False, deferrals=deferral()))[
            "defer"][0].note

    def test_probe_owner_wait_is_external_with_a_readable_due(self):
        from tests.test_10410_debit_hold_livre import LOT, hold_report
        result = hold_report(state="intake", merged=False, milestones=[],
                             note=self.note(), pilot=False,
                             actor=uh.actor("vm-adapter"))
        self.assertEqual([LOT], [row["lot"]
                                 for row in result["external_waits"]])
        self.assertEqual([], [line for line in result.get("unreadable", ())
                              if "lot %d" % LOT in line])

    def test_same_note_by_an_ordinary_agent_stays_an_agent_wait(self):
        from tests.test_10410_debit_hold_livre import hold_report
        result = hold_report(state="intake", merged=False, milestones=[],
                             note=self.note(), pilot=False, actor="deepseek3")
        self.assertEqual([], result["external_waits"])


class ReconcileDeferralTest(unittest.TestCase):
    def test_defer_writes_on_the_pose_lot_with_open_states(self):
        impact = touched("deploy/root/x.py")
        document = types.SimpleNamespace(deployed=BOUNDS)
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=document), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(REGISTRY, MAP)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10439: {"activated_at": 1000.0}}), \
             mock.patch.object(uh, "_lot_inputs", return_value=lot(impact)), \
             mock.patch.object(uh, "_current_holds", return_value={}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_deferrals", return_value=deferral()), \
             mock.patch.object(uh, "_pose_holds", return_value={}), \
             mock.patch.object(uh, "_forward", return_value=None), \
             mock.patch.object(uh, "_pose_lot", return_value=888) as pose_lot, \
             mock.patch.object(uh, "_write", return_value=True) as write:
            outcome = uh.reconcile_from_db(object(), object(),
                                           report([behind()]), now=NOW)
        [action] = outcome["actions"]
        self.assertEqual(("defer", 888, True), (action["action"],
                                                action["target"],
                                                action["written"]))
        pose_lot.assert_called_once()
        self.assertEqual(888, write.call_args.args[1])
        self.assertTrue(write.call_args.args[2].startswith(
            "hold: attente owner :"))
        self.assertEqual(uh.component_drift.OCCUPIED_STATES,
                         write.call_args.kwargs["states"])


if __name__ == "__main__":
    unittest.main()
