# SPDX-License-Identifier: AGPL-3.0-only
"""#10764 : à l'échéance d'un hold « attente owner/bureau » avec réveil
programmé, le lot sans assigné reste tenu et le pilote est réveillé au lieu
de rouvrir la prise libre.

Constat (auditeur, panier 2026-12-18) : un hold orchestrateur
`hold: attente owner : … [réveil programmé: …]` tombé à l'échéance a laissé
les lots #10539 à #10543 être pris par auto-take, alors que la décision
owner n'était pas répondue. La porte `_hold_blocks` ne libère plus un hold
qui déclare une attente humaine (`owner`, `avatar`, route du runtime comme
`bureau`) ; la passe de notification envoie un courrier actif au pilote
auteur du hold (ou aux orchestrateurs de l'équipe s'il est humain), une fois
par `(lot, échéance, pose)`.
"""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from ameesh import (backlog, notify, planned_waits, storage,
                    take_refusals, work)

from .test_l165_prise_lots import _Lots


class HumanWaitUnitTest(unittest.TestCase):
    def test_human_wait_recognises_owner_avatar_and_runtime_route(self):
        self.assertEqual(
            planned_waits.human_wait(
                {"note": "hold: attente owner : signer le go"},
                executors=set()),
            {"executor": "owner", "gesture": "signer le go"})
        self.assertEqual(
            planned_waits.human_wait(
                {"note": "hold: attente avatar : login web"},
                executors=set()),
            {"executor": "avatar", "gesture": "login web"})
        # `bureau` n'est une route que si le runtime la résout (#7634).
        self.assertIsNone(planned_waits.human_wait(
            {"note": "hold: attente bureau : login web"}, executors=set()))
        self.assertEqual(
            planned_waits.human_wait(
                {"note": "hold: attente bureau : login web"},
                executors={"bureau"}),
            {"executor": "avatar", "gesture": "login web"})
        # une attente externe ou une fenêtre n'est pas une attente humaine
        for note in ("hold: attente externe : revue Apple",
                     "hold: fenêtre : observation du relais",
                     "hold: spec attendue"):
            with self.subTest(note=note):
                self.assertIsNone(planned_waits.human_wait(
                    {"note": note}, executors={"bureau"}))

    def test_annotate_adds_human_wait_and_leaves_other_holds_alone(self):
        holds = {
            1: {"what": "hold", "by": "p", "since": 1.0,
                "note": "hold: attente owner : go"},
            2: {"what": "hold", "by": "p", "since": 2.0,
                "note": "hold: attente bureau : login"},
            3: {"what": "hold", "by": "p", "since": 3.0,
                "note": "hold: fenêtre : observer"},
            4: {"what": "hold", "by": "p", "since": 4.0,
                "note": "hold: attente externe : revue Apple"},
        }
        out = planned_waits.annotate_human_waits(
            None, holds, cfg=None, human_routes={"bureau"})
        self.assertEqual(out[1]["human_wait"],
                         {"executor": "owner", "gesture": "go"})
        self.assertEqual(out[2]["human_wait"],
                         {"executor": "avatar", "gesture": "login"})
        self.assertNotIn("human_wait", out[3])
        self.assertNotIn("human_wait", out[4])

    def test_hold_blocks_keeps_human_wait_past_due_wake_only(self):
        owner = {"since": 10.0,
                 "human_wait": {"executor": "owner", "gesture": "go"}}
        ordinary = {"since": 10.0}
        self.assertTrue(backlog._hold_blocks(
            {"wake_ts": 50.0}, owner, now=1000.0))
        self.assertTrue(backlog._hold_blocks(
            {"wake_ts": 5000.0}, owner, now=1000.0))
        # un hold ordinaire garde la libération par réveil échu postérieur
        self.assertFalse(backlog._hold_blocks(
            {"wake_ts": 50.0}, ordinary, now=1000.0))
        self.assertTrue(backlog._hold_blocks(
            {"wake_ts": 5000.0}, ordinary, now=1000.0))
        # un réveil antérieur à la pose ne libère pas non plus
        self.assertTrue(backlog._hold_blocks(
            {"wake_ts": 50.0}, {"since": 100.0}, now=1000.0))

    def test_pilot_holds_carries_the_note(self):
        events = [
            {"work_item_id": 7, "state": "intake",
             "note": "hold: attente owner : go", "actor": "human:pilote",
             "created_ts": 10.0, "id": 1},
        ]
        self.assertEqual(planned_waits.pilot_holds(None, events)[7]["note"],
                         "hold: attente owner : go")


class NotifyHookTest(unittest.TestCase):
    def test_auto_take_wakes_human_holds_only_when_not_dry_run(self):
        for dry, expected in ((False, 1), (True, 0)):
            with self.subTest(dry_run=dry):
                fake = mock.Mock()
                fake.cfg = mock.Mock()
                fake.dry_run = dry
                fake.take = {}
                fake._take_history_done = True
                fake._hold_tripped.return_value = False
                woken = [{"lot": 3, "recipients": ["pilote"],
                          "executor": "owner", "gesture": "go"}]
                with mock.patch("ameesh.backlog.auto_take",
                                return_value=[]), \
                        mock.patch("ameesh.take_refusals.journal",
                                   return_value=[]), \
                        mock.patch("ameesh.take_refusals.wake_human_holds",
                                   return_value=woken) as wake:
                    notify.Notifier._auto_take(fake, object(), [], 1000.0)
                    self.assertEqual(wake.call_count, expected)


class HumanWaitHoldWakeTest(_Lots):
    def hold(self, item, text="hold: attente owner : signer le go",
             actor="human:proprio"):
        storage.of(self.db).work.note(
            int(item["id"]), item.get("state") or "intake", text, actor)

    def arm_wake(self, item, ts):
        self.storage_work().schedule_wake(
            int(item["id"]), float(ts), text="réveil", actor="test")

    def storage_work(self):
        return storage.of(self.db).work

    def mails_for(self, item):
        return [row for row in self.courriers()
                if row["work_item_id"] == str(item["id"])]

    def test_owner_hold_due_wake_keeps_lot_held_and_wakes_pilot_once(self):
        self.agent("claude1", team="nexlink")
        self.agent("orchestrateur", team="nexlink", status="running")
        lot = self.lot("decision owner", priority=1)
        self.hold(lot, "hold: attente owner : choisir l'option")
        self.arm_wake(lot, self.now + 3600)
        due = self.now + 7200

        # avant et après l'échéance, la prise libre ne prend pas le lot
        self.assertEqual(self.take(), [])
        self.assertEqual(self.take(now=due), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

        woken = take_refusals.wake_human_holds(
            self.cfg, self.db, now=due, orchestras=["orchestrateur"])
        self.assertEqual([(w["lot"], w["recipients"]) for w in woken],
                         [(int(lot["id"]), ["orchestrateur"])])
        mails = self.mails_for(lot)
        self.assertEqual(len(mails), 1)
        mail = mails[0]
        self.assertEqual((mail["sender"], mail["recipient"], mail["kind"]),
                         ("ameesh", "orchestrateur", "event"))
        self.assertIn("attente owner", mail["body"])
        self.assertIn("NOT reopened", mail["body"])
        payload = (mail["payload"] if isinstance(mail["payload"], dict)
                   else json.loads(mail["payload"]))
        self.assertNotIn("info", payload)
        self.assertEqual(payload["human_hold_wake"]["executor"], "owner")
        self.assertEqual(payload["human_hold_wake"]["gesture"],
                         "choisir l'option")

        # une seule fois par échéance
        self.assertEqual(take_refusals.wake_human_holds(
            self.cfg, self.db, now=due + 30, orchestras=["orchestrateur"]), [])
        self.assertEqual(len(self.mails_for(lot)), 1)

        # la levée du pilote rend le lot prenable
        self.hold(lot, "unhold: réponse owner", actor="human:proprio")
        self.assertEqual(
            [t["item"]["id"] for t in self.take(now=due + 60)],
            [int(lot["id"])])

    def test_hold_author_agent_is_woken_directly(self):
        self.agent("pilote", team="nexlink", status="running")
        self.agent("claude1", team="nexlink")
        self.agent("orchestrateur", team="nexlink", status="running")
        lot = self.lot("attente owner d'un pilote", priority=1)
        due = self.now + 7200
        with mock.patch.dict(os.environ,
                             {"AMEESH_ALERT_ORCHESTRATORS": "pilote"}):
            self.hold(lot, "hold: attente owner : go",
                      actor="pilote")
            self.arm_wake(lot, self.now + 3600)
            self.assertEqual(self.take(now=due), [])
            woken = take_refusals.wake_human_holds(
                self.cfg, self.db, now=due, orchestras=["orchestrateur"])
        self.assertEqual([(w["lot"], w["recipients"]) for w in woken],
                         [(int(lot["id"]), ["pilote"])])
        self.assertEqual([m["recipient"] for m in self.mails_for(lot)],
                         ["pilote"])

    def test_bureau_route_hold_due_wake_stays_held(self):
        self.agent("claude1", team="nexlink")
        self.agent("orchestrateur", team="nexlink", status="running")
        lot = self.lot("attente bureau", priority=1)
        self.hold(lot, "hold: attente bureau : valider le login")
        self.arm_wake(lot, self.now + 3600)
        due = self.now + 7200
        with mock.patch.object(planned_waits, "_runtime_human_routes",
                               return_value={"bureau"}):
            self.assertEqual(self.take(now=due), [])
            self.assertIsNone(work.get(self.db, lot["id"])["assignee"])
            woken = take_refusals.wake_human_holds(
                self.cfg, self.db, now=due, orchestras=["orchestrateur"])
        self.assertEqual([(w["executor"], w["recipients"]) for w in woken],
                         [("avatar", ["orchestrateur"])])

    def test_basket_human_hold_due_wake_stays_held_and_wakes(self):
        self.agent("claude1", team="nexlink")
        self.agent("orchestrateur", team="nexlink", status="running")
        item = self.element("amelioration attente owner", 20)
        self.hold(item, "hold: attente owner : décider")
        self.arm_wake(item, self.now + 3600)
        due = self.now + 7200
        self.assertEqual(self.take(now=due), [])
        self.assertIsNone(work.get(self.db, item["id"])["assignee"])
        woken = take_refusals.wake_human_holds(
            self.cfg, self.db, now=due, orchestras=["orchestrateur"])
        self.assertEqual([w["lot"] for w in woken], [int(item["id"])])

    def test_ordinary_hold_at_due_wake_releases_without_pilot_wake(self):
        self.agent("claude1", team="nexlink")
        self.agent("orchestrateur", team="nexlink", status="running")
        lot = self.lot("fenêtre", priority=1)
        self.hold(lot, "hold: fenêtre : observation du relais")
        self.arm_wake(lot, self.now + 3600)
        due = self.now + 7200
        self.assertEqual(take_refusals.wake_human_holds(
            self.cfg, self.db, now=due, orchestras=["orchestrateur"]), [])
        self.assertEqual([t["item"]["id"] for t in self.take(now=due)],
                         [int(lot["id"])])

    def test_dry_run_reports_without_mail(self):
        self.agent("claude1", team="nexlink")
        self.agent("orchestrateur", team="nexlink", status="running")
        lot = self.lot("decision owner", priority=1)
        self.hold(lot, "hold: attente owner : choisir")
        self.arm_wake(lot, self.now + 3600)
        due = self.now + 7200
        planned = take_refusals.wake_human_holds(
            self.cfg, self.db, now=due, orchestras=["orchestrateur"],
            dry_run=True)
        self.assertEqual([(w["lot"], w["recipients"]) for w in planned],
                         [(int(lot["id"]), ["orchestrateur"])])
        self.assertEqual(self.mails_for(lot), [])
