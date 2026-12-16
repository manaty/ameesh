# SPDX-License-Identifier: AGPL-3.0-only
"""#10658 : un pilote diffère une pose root par une décision datée et motivée.

Constat (#10606, 16/12) : le pilote a levé la retenue `hold_undeployed` d'un
helper root que seul l'owner pose ; la sonde l'a reposée à la même minute,
puis à chaque release, jusqu'à la borne globale. Les témoins : la décision
porte l'attente sur le lot de pose et non sur le lot livré, une release
postérieure reste couverte, et la retenue revient quand la décision échoit
ou que la version posée régresse.
"""
from __future__ import annotations

from dataclasses import replace
import types
import unittest
from unittest import mock

from ameesh import debit
from ameesh import deployed_components as dc
from ameesh import planned_waits
from ameesh import undeployed_holds as uh

from tests.test_10439_undeployed_holds import (
    BOUNDS, MAP, REGISTRY, lot, pair, release, report, touched)

DAY = 86400.0
#: 2026-12-16 00:27Z, l'heure de la décision du constat.
DECIDED = 1797380820.0


def deferral(*, until="2027-01-15", at=DECIDED, by="mesh-design",
             component="vm-adapter", ident=10439):
    end = planned_waits.hold_end(until)
    return uh.Deferral(ident, component, until,
                       min(end, at + uh.DEFERRAL_MAX_DAYS * DAY), by, at,
                       "le delta n'ajoute que du chronométrage")


def observed(pair_, value):
    return replace(pair_, observed=value)


def assess(pairs, *, now, deferrals, current=None, installs=None,
           footprints=None, rel=None, released=None):
    impact = touched("deploy/root/x.py")
    return uh.assess([lot(impact, activated_at=DECIDED - 3600.0)],
                     report=report(pairs, rel=rel, now=now), bounds=BOUNDS,
                     registry=REGISTRY, current=current or {}, now=now,
                     footprint_lots=footprints or {},
                     deferrals={10439: deferrals}, install_holds=installs,
                     install_released=released)


class DeferralAssessTest(unittest.TestCase):
    def test_deferral_holds_the_install_lot_not_the_delivered_lot(self):
        pairs = [pair("bg", "vm-adapter", dc.INCONCLUSIVE),
                 pair("bg", "adapter-catchup", dc.UP_TO_DATE)]
        for rel in (release(version="2.34.1"),
                    release(sha="c" * 40, version="2.35.0",
                            activated_at=DECIDED + DAY)):
            plans = assess(pairs, now=DECIDED + 2 * DAY, rel=rel,
                           deferrals={"vm-adapter": deferral()})
            self.assertEqual([], [p for p in plans if p.action == "pose"],
                             rel.version)
            (defer,) = [p for p in plans if p.action == "defer"]
            self.assertEqual(("bg",), defer.hosts)
            self.assertTrue(defer.note.startswith("hold: attente owner"))
            self.assertIn("#10439", defer.note)

    def test_hold_reposed_before_the_decision_is_lifted(self):
        plans = assess([pair("bg", "vm-adapter", dc.BEHIND, age_s=60.0)],
                       now=DECIDED + 60.0,
                       current={10439: {"vm-adapter": DECIDED}},
                       deferrals={"vm-adapter": deferral()})
        (lift,) = [p for p in plans if p.action == "lift"]
        self.assertTrue(lift.note.startswith("unhold: différé du pilote"))
        self.assertIsNone(uh.parse_deferral(lift.note))

    def test_install_lot_already_waiting_is_left_alone(self):
        note = uh.install_note(deferral(), "bg", "v2.32.4")
        plans = assess([observed(pair("bg", "vm-adapter", dc.BEHIND),
                                 "v2.33.0")],
                       now=DECIDED + DAY, deferrals={"vm-adapter": deferral()},
                       footprints={("bg", "vm-adapter"): 77},
                       installs={77: note})
        self.assertEqual((), plans)

    def test_expired_decision_reposes_within_the_bound(self):
        now = DECIDED + 40 * DAY
        plans = assess([pair("bg", "vm-adapter", dc.BEHIND)],
                       now=now, deferrals={"vm-adapter": deferral()},
                       footprints={("bg", "vm-adapter"): 77},
                       installs={77: uh.install_note(deferral(), "bg", None)})
        (pose,) = [p for p in plans if p.action == "pose"]
        self.assertEqual(10439, pose.lot)
        self.assertIn("décision échue", pose.note)
        (release_,) = [p for p in plans if p.action == "release"]
        self.assertEqual(77, release_.lot)
        self.assertTrue(release_.note.startswith("unhold:"))

    def test_expired_decision_beyond_the_bound_gives_back_to_the_bound(self):
        # B de docs-01 : échue, la décision n'intercepte plus le composant ;
        # au-delà de `root_age_seconds`, la retenue est levée (issue 4) et
        # n'est jamais reposée.
        now = DECIDED + 40 * DAY
        pairs = [pair("bg", "vm-adapter", dc.BEHIND, age_s=40 * DAY)]
        for current in ({}, {10439: {"vm-adapter": now - 60.0}}):
            plans = assess(pairs, now=now, current=current,
                           deferrals={"vm-adapter": deferral()},
                           footprints={("bg", "vm-adapter"): 77},
                           installs={77: uh.install_note(deferral(), "bg",
                                                         None)})
            self.assertEqual([], [p for p in plans if p.action == "pose"])
            lifts = [p for p in plans if p.action == "lift"]
            self.assertEqual(1 if current else 0, len(lifts))
            if lifts:
                self.assertIn("issue 4", lifts[0].reason)
                self.assertIn("#77", lifts[0].note)

    def test_poste_component_is_not_deferred(self):
        # B de docs-01 : le différé ne vaut que pour un composant root.
        impact = touched("src/x.py")
        plans = uh.assess(
            [lot(impact, activated_at=DECIDED - 3600.0)],
            report=report([pair("pc", "runtime-poste", dc.BEHIND,
                                placement="poste")], now=DECIDED + 60.0),
            bounds=BOUNDS, registry=REGISTRY, current={}, now=DECIDED + 60.0,
            footprint_lots={},
            deferrals={10439: {"runtime-poste": deferral(
                component="runtime-poste")}}, install_holds={})
        self.assertEqual([], [p for p in plans if p.action == "defer"])
        (pose,) = [p for p in plans if p.action == "pose"]
        self.assertEqual("runtime-poste", pose.component)

    def test_regressed_version_reposes(self):
        note = uh.install_note(deferral(), "bg", "v2.32.4")
        plans = assess([observed(pair("bg", "vm-adapter", dc.BEHIND),
                                 "v2.31.0")],
                       now=DECIDED + DAY, deferrals={"vm-adapter": deferral()},
                       footprints={("bg", "vm-adapter"): 77},
                       installs={77: note})
        (pose,) = [p for p in plans if p.action == "pose"]
        self.assertIn("régressée", pose.note)

    def test_regression_is_not_forgotten_on_the_next_pass(self):
        # B de docs-01 : au passage suivant l'attente owner est levée ; la
        # décision rompue ne doit ni lever la retenue reposée ni recréer une
        # attente qui prendrait la version régressée pour référence.
        seen = [observed(pair("bg", "vm-adapter", dc.BEHIND, age_s=DAY),
                         "v2.31.0")]
        plans = assess(seen, now=DECIDED + DAY + 600.0,
                       deferrals={"vm-adapter": deferral()},
                       current={10439: {"vm-adapter": DECIDED + DAY}},
                       footprints={("bg", "vm-adapter"): 77}, installs={},
                       released={77: DECIDED + DAY})
        self.assertEqual((), plans)
        # Sans retenue sur le lot livré, la pose ordinaire revient, annotée.
        plans = assess(seen, now=DECIDED + DAY + 600.0,
                       deferrals={"vm-adapter": deferral()},
                       footprints={("bg", "vm-adapter"): 77}, installs={},
                       released={77: DECIDED + DAY})
        (pose,) = plans
        self.assertEqual(("pose", 10439), (pose.action, pose.lot))
        self.assertIn("décision rompue sur bg", pose.note)

    def test_a_newer_decision_renews_a_broken_one(self):
        renewed = deferral(at=DECIDED + 2 * DAY)
        plans = assess([observed(pair("bg", "vm-adapter", dc.BEHIND),
                                 "v2.31.0")],
                       now=DECIDED + 2 * DAY + 60.0,
                       deferrals={"vm-adapter": renewed},
                       footprints={("bg", "vm-adapter"): 77}, installs={},
                       released={77: DECIDED + DAY})
        (defer,) = plans
        self.assertEqual("defer", defer.action)
        self.assertIn("[observé v2.31.0]", defer.note)

    def test_up_to_date_probe_still_lifts_issue_1(self):
        plans = assess([pair("bg", "vm-adapter", dc.UP_TO_DATE)],
                       now=DECIDED + DAY,
                       current={10439: {"vm-adapter": DECIDED}},
                       deferrals={"vm-adapter": deferral()})
        (lift,) = plans
        self.assertIn("déploiement constaté", lift.note)


class DeferralParseTest(unittest.TestCase):
    NOTE = ("unhold: pose différée — vm-adapter jusqu'au 2027-01-15 : le "
            "delta n'ajoute que du chronométrage")

    def events(self, *notes):
        return [{"id": i, "work_item_id": 10439, "state": "delivered",
                 "created_ts": DECIDED + i, "actor": who, "note": note}
                for i, (who, note) in enumerate(notes)]

    def test_note_is_a_pilot_lift_with_component_date_and_reason(self):
        self.assertTrue(planned_waits.is_lift_note(self.NOTE))
        self.assertEqual({"component": "vm-adapter", "until": "2027-01-15",
                          "reason": "le delta n'ajoute que du chronométrage"},
                         uh.parse_deferral(self.NOTE))
        self.assertIsNone(uh.parse_deferral(
            "unhold: pose différée — vm-adapter : sans date"))
        self.assertIsNone(uh.parse_deferral(
            "unhold: pose différée — vm-adapter jusqu'au 2027-01-15 :"))

    def test_only_a_pilot_decides_and_the_latest_wins(self):
        later = self.NOTE.replace("2027-01-15", "2026-12-20")
        found = uh.deferrals_of(
            self.events(("mesh-design", self.NOTE), ("impl", later)),
            allowed=lambda who: who == "mesh-design")
        self.assertEqual("2027-01-15", found[10439]["vm-adapter"].until)
        found = uh.deferrals_of(
            self.events(("mesh-design", self.NOTE), ("human:o", later)),
            allowed=lambda who: who in ("mesh-design", "human:o"))
        self.assertEqual("human:o", found[10439]["vm-adapter"].by)

    def test_far_date_is_capped(self):
        far = self.NOTE.replace("2027-01-15", "2030-01-01")
        (item,) = uh.deferrals_of(self.events(("p", far)),
                                  allowed=lambda who: True)[10439].values()
        self.assertEqual(DECIDED + uh.DEFERRAL_MAX_DAYS * DAY, item.until_ts)

    def test_install_note_is_an_external_owner_wait(self):
        note = uh.install_note(deferral(), "bg", None)
        declared = planned_waits.external_hold(note)
        self.assertEqual("owner", declared["executor"])
        self.assertEqual("2027-01-15 00:27 UTC", declared["due"])  # borne de 30 j
        self.assertIsNotNone(debit.parse_wake_due("(due %s)" % declared["due"]))
        self.assertIsNone(debit._UNDEPLOYED.search(note))


class DeferralDebitTest(unittest.TestCase):
    """B de docs-01 : l'attente owner du lot de pose, lue par le débit avec
    ses retenues reconstruites, est une attente externe à échéance lisible."""

    def test_probe_owner_wait_is_external_with_a_readable_due(self):
        from tests.test_10410_debit_hold_livre import LOT, hold_report
        result = hold_report(state="intake", merged=False, milestones=[],
                             note=uh.install_note(deferral(), "bg", None),
                             pilot=False, actor=uh.actor("vm-adapter"))
        self.assertEqual([LOT], [row["lot"]
                                 for row in result["external_waits"]])
        self.assertEqual([], [line for line in result.get("unreadable", ())
                              if "lot %d" % LOT in line])

    def test_same_note_by_an_ordinary_agent_stays_an_agent_wait(self):
        from tests.test_10410_debit_hold_livre import hold_report
        result = hold_report(state="intake", merged=False, milestones=[],
                             note=uh.install_note(deferral(), "bg", None),
                             pilot=False, actor="deepseek3")
        self.assertEqual([], result["external_waits"])


class DeferralReconcileTest(unittest.TestCase):
    def test_defer_writes_on_the_install_lot(self):
        impact = touched("deploy/root/x.py")
        pairs = [pair("bg", "vm-adapter", dc.INCONCLUSIVE)]
        with mock.patch.object(uh.mechanics, "configured",
                               return_value=types.SimpleNamespace(
                                   deployed=BOUNDS)), \
             mock.patch.object(uh, "_registry_and_map",
                               return_value=(REGISTRY, MAP)), \
             mock.patch.object(uh, "_attestations", return_value=[]), \
             mock.patch.object(uh, "_candidates",
                               return_value={10439: {"activated_at": 1.0}}), \
             mock.patch.object(uh, "_lot_inputs",
                               return_value=lot(impact,
                                                activated_at=DECIDED)), \
             mock.patch.object(uh, "_current_holds", return_value={}), \
             mock.patch.object(uh, "_footprint_lots", return_value={}), \
             mock.patch.object(uh, "_deferrals", return_value={
                 10439: {"vm-adapter": deferral()}}), \
             mock.patch.object(uh, "_install_holds", return_value={}), \
             mock.patch.object(uh, "_install_released", return_value={}), \
             mock.patch.object(uh, "_install_lot",
                               return_value=88) as install, \
             mock.patch.object(uh, "_write", return_value=True) as write:
            outcome = uh.reconcile_from_db(
                object(), object(), report(pairs, now=DECIDED + 60.0),
                now=DECIDED + 60.0)
        (action,) = outcome["actions"]
        self.assertEqual(("defer", 88), (action["action"], action["target"]))
        install.assert_called_once()
        self.assertEqual(88, write.call_args.args[1])
        self.assertTrue(write.call_args.args[2].startswith("hold: attente owner"))
        self.assertEqual({"10439": ["vm-adapter"]}, outcome["deferrals"])


if __name__ == "__main__":
    unittest.main()
