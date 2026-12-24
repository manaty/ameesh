# SPDX-License-Identifier: AGPL-3.0-only
"""#11104 : un paquet de train vert retiré de la promotion n'est pas oublié.

nexlink 24/12 : integration/train-20261224-2015 (#11094) a vu sa preuve
d'admission bouger pendant sa CI (`draining`), puis sa CI complète finir verte
à 20:56Z : plan `invalidated`, et rien jusqu'au rythme `interval_s` (21:15Z),
puis une CI neuve ; l'orchestrateur a promu à la main à 21:22Z. Le message ne
nommait ni le lot ni le champ qui avait bougé.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import exploitation, plan_cli, train

from .test_1467_train import MemoryPorts, row


class DriftPorts(MemoryPorts):
    """MemoryPorts dont la preuve porte une porte d'avis par membre."""

    def __init__(self, rows):
        super().__init__(rows)
        self.accepted = [58224]

    def qualify(self, rows, base, mode):
        proof = super().qualify(rows, base, mode)
        proof["members"] = [
            dict(admission=tuple(member),
                 history={"reviews": {"gate": {"ok": True,
                                               "accepted": list(self.accepted)}}})
            for member in proof["members"]]
        return proof


class GreenDrainedTest(unittest.TestCase):
    def setUp(self):
        self.ports = DriftPorts([row(11094)])
        self.engine = train.Engine(self.ports, source="github.com/o/r", target="main",
                                   policy=train.Policy(enabled=True))

    def drain_green(self):
        self.assertEqual(self.engine.step(3600)["result"], "ci")
        first = self.ports.load()["plan"]
        self.ports.accepted = [58224, 58230]
        refused = self.engine.step(3700)
        self.assertEqual(refused["result"], "refused", refused)
        self.assertEqual(self.ports.load()["phase"], "draining")
        self.ports.ci_by_head[first["head"]] = "green"
        result = self.engine.step(3800)
        self.assertEqual(result["result"], "invalidated", result)
        return first

    def test_the_drift_names_the_member_and_the_field(self):
        self.assertEqual(self.engine.step(3600)["result"], "ci")
        self.ports.accepted = [58224, 58230]
        refused = self.engine.step(3700)
        self.assertIn("admission evidence changed", refused["error"])
        self.assertIn("(#11094 history.reviews.gate.accepted)", refused["error"])

    def test_a_green_drained_packet_recomposes_at_the_next_pass(self):
        first = self.drain_green()
        state = self.ports.load()
        self.assertEqual(state["recompose"]["previous_phase"], "draining")
        self.assertEqual(state["recompose"]["plan"], first["id"])
        self.assertNotIn(("promote", first["head"]), self.ports.effects)
        # Bien avant `interval_s` (3600 s depuis le départ à 3600).
        result = self.engine.step(3810)
        self.assertEqual(result["result"], "ci", result)
        second = self.ports.load()
        self.assertNotEqual(second["plan"]["id"], first["id"])
        self.assertEqual([m["work_item_id"] for m in second["plan"]["members"]], [11094])
        self.assertNotIn("recompose", second)

    def test_a_red_drained_packet_keeps_the_cadence(self):
        self.assertEqual(self.engine.step(3600)["result"], "ci")
        head = self.ports.load()["plan"]["head"]
        self.ports.accepted = [58224, 58230]
        self.engine.step(3700)
        self.ports.ci_by_head[head] = "red"
        self.assertEqual(self.engine.step(3800)["result"], "invalidated")
        self.assertNotIn("recompose", self.ports.load())
        self.assertEqual(self.engine.step(3810)["result"], "idle")


class DriftTextTest(unittest.TestCase):
    def test_a_persisted_list_and_a_fresh_tuple_are_the_same_admission(self):
        # B docs-01 #266611 : relue du JSONB, l'admission est une liste ;
        # `qualify` rend le tuple de `identity`.
        persisted = {"members": [{"admission": [11094, 871],
                                  "history": {"accepted": [58224]}}]}
        fresh = {"members": [{"admission": (11094, 871),
                              "history": {"accepted": [58224, 58230]}}]}
        self.assertEqual(train.evidence_drift(persisted, fresh),
                         "#11094 history.accepted")


    def test_identical_evidence_but_the_policy_commit_is_unreadable(self):
        proof = {"members": [{"admission": [1], "policy": {"policy_commit": "a"}}]}
        other = {"members": [{"admission": [1], "policy": {"policy_commit": "b"}}]}
        self.assertEqual(train.evidence_drift(proof, other), "difference unreadable")

    def test_paths_are_bounded(self):
        proof = {"members": [{"admission": [1], "x": {str(i): i for i in range(9)}}]}
        other = {"members": [{"admission": [1], "x": {str(i): -i - 1 for i in range(9)}}]}
        text = train.evidence_drift(proof, other)
        self.assertEqual(text.count("#1 x."), 3)
        self.assertTrue(text.endswith("…"))


T = 1798146720.0  # 24/12 21:12Z
BRANCH = "integration/train-20261224-2015-804e3f23b89ec775"


class ReadyWaitingTest(unittest.TestCase):
    """L'alerte `packet_ready_waiting` lit le document du train."""

    def alerts(self, document):
        ready = {"nexlink": [{"lot": 11094, "title": "t", "assignee": "o",
                              "since": T - 3600, "next_slot": T + 3600,
                              "missed": {"first_slot": T - 1800, "slot": T - 1800,
                                         "count": 1}}]}
        with mock.patch.object(exploitation, "_train_documents",
                               return_value=[({"target_key": "nexlink:develop"},
                                              document)]), \
                mock.patch.object(exploitation, "_composition_held", return_value=False):
            return exploitation._packet_ready_waiting(
                None, [], ready, now=T, compositions={}, events={}, milestones={},
                pilots=["orchestrateur"])

    def document(self, phase, status="green", **extra):
        return dict(phase=phase, plan={"branch": BRANCH, "head": "3354a626a376" + "0" * 28},
                    attempts=[{"ci": {"status": status, "complete": True}}],
                    error="admission evidence changed: recompose and qualify again",
                    **extra)

    def test_a_train_packet_in_ci_is_a_packet_in_flight(self):
        for phase in ("ci", "draining", "ready", "promoting"):
            self.assertEqual(self.alerts(self.document(phase, "pending")), [], phase)

    def test_a_green_invalidated_packet_is_named_not_ignored(self):
        alerts = self.alerts(self.document("invalidated"))
        self.assertEqual(len(alerts), 1, alerts)
        detail = alerts[0]["detail"]
        self.assertNotIn("no packet in flight", detail)
        self.assertIn(BRANCH, detail)
        self.assertIn("complete CI green", detail)
        self.assertIn("admission evidence changed", detail)
        self.assertIn("no recomposition marked", detail)
        marked = self.alerts(self.document("invalidated", recompose={"at_ts": T}))
        self.assertIn("recomposition due", marked[0]["detail"])

    def test_a_pilot_abandon_is_not_an_orphan(self):
        # B docs-01 #266611 : un abandon de pilote est un arrêt voulu.
        abandoned = self.document("invalidated", abandoned={
            "actor": "orchestrateur", "previous_phase": "ready", "reason": "r"})
        alerts = self.alerts(abandoned)
        self.assertEqual(len(alerts), 1, alerts)
        self.assertNotIn(BRANCH, alerts[0]["detail"])

    def test_a_red_or_landed_train_keeps_the_ordinary_alert(self):
        for document in (self.document("invalidated", "red"), self.document("landed")):
            alerts = self.alerts(document)
            self.assertEqual(len(alerts), 1, alerts)
            self.assertIn("no packet in flight", alerts[0]["detail"])


class PacketShowTest(unittest.TestCase):
    """`work packet show` lit la composition du train (son document)."""

    def plans(self, lot, document):
        rows = [{"target_key": "nexlink:develop", "revision": 4082,
                 "document": document}]
        store = mock.Mock()
        store.work.train_states.return_value = rows
        with mock.patch("ameesh.storage.of", return_value=store):
            return plan_cli._train_plans_of(None, lot)

    def test_a_train_member_is_shown_with_its_plan(self):
        document = {"phase": "invalidated", "error": "admission evidence changed",
                    "plan": {"branch": BRANCH, "head": "3354a626" * 5, "id": "804e",
                             "members": [{"work_item_id": 11094}]},
                    "attempts": [{"ci": {"status": "green", "complete": True}}]}
        plans = self.plans(11094, document)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["branch"], BRANCH)
        self.assertEqual((plans[0]["phase"], plans[0]["ci"]), ("invalidated", "green"))
        self.assertEqual(self.plans(11095, document), [])


if __name__ == "__main__":
    unittest.main()
