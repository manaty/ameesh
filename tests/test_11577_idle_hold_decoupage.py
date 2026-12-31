# SPDX-License-Identifier: AGPL-3.0-only
"""#11577 — capacité au repos, lots réservés et hold de découpage.

Constat de l'auditeur (nuit du 31/12) : `idle_capacity` proposait de lever la
réservation `--clear` de lots bureau légitimes et `backlog_empty` renvoyait à
l'owner alors que le geste dû était le lot de découpage tenu par son pilote ;
le hold « réexamen quand ces lots sont pris » n'était relu par personne quand
ses lots cités étaient tous pris.

Témoins :
* capacité au repos + seuls lots réservés (système déclaré) + découpage en
  hold → l'action nomme le lot de découpage et son hold, sans `--clear` ;
* hold citant #A et #B, les deux pris (ou livrés / validés) → réveil du
  porteur du découpage, une fois par hold ; un seul pris ne réveille rien.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import file_decoupage as fd, mechanics, storage, sous_utilisation, work

from .test_l119_backlog import _Base

SETTINGS = mechanics.QueueFill(repos_part=0.20, repos_s=1800)


class IdleHoldActionTest(_Base):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1"):
            self.agent(name, team="ameesh")
        self.db.execute("UPDATE agent_registry SET responsible = 'human:proprio'")

    def make_split(self, hold):
        lot = int(work.add(
            self.db, title="Découper la feuille de route de ameesh",
            app="ameesh", source=fd.source_of("ameesh"),
            actor="ameesh:file-decoupage", cfg=self.cfg)["id"])
        work.assign(self.db, lot, "pilote", actor="human:proprio", cfg=self.cfg)
        work.note(self.db, lot, hold, actor="human:proprio")
        return lot

    def reserve_system(self, name="system:contoso"):
        work.declare_external_executor(self.db, name, "human:proprio",
                                       actor="human:proprio", cfg=self.cfg)
        return int(work.add(
            self.db, title="geste système", app="ameesh",
            external_executor=name, actor="human:proprio", cfg=self.cfg)["id"])

    def listing(self):
        return storage.of(self.db).operations.listing()

    def test_reserved_system_and_held_split_point_to_the_split_hold(self):
        system_lot = self.reserve_system()
        split = self.make_split(
            "hold: découpage en attente — réexamen quand #%d est pris"
            % system_lot)
        alerts = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], idle_s=30,
            paid=("deepseek",))
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        detail = alert["detail"]
        gesture = "pilote : servir ou relever le hold de #%d" % split
        self.assertIn(gesture, detail)
        self.assertIn("#%d" % split, detail)
        self.assertIn("hold: découpage en attente", detail)
        self.assertNotIn("--clear", detail)
        self.assertEqual(alert["split_lots"], [split])
        # Le brief de l'orchestrateur ne propose pas non plus --clear.
        briefs = sous_utilisation.orchestrator_briefs(
            dict(alert, orchestrators=["pilote"]), self.listing())
        self.assertTrue(briefs)
        for text in briefs.values():
            self.assertNotIn("--clear", text)

    def test_backlog_empty_stays_silent_while_split_is_held(self):
        split = self.make_split("hold: découpage en attente du pilote")
        silent = sous_utilisation.backlog_empty(
            self.db, self.listing(), self.now, idle_s=30, cfg=self.cfg)
        self.assertEqual(silent, [])
        # Hold levé : plus de lot de découpage tenu, la file vide parle.
        work.note(self.db, split, "unhold: reprise du découpage",
                  actor="human:proprio")
        out = sous_utilisation.backlog_empty(
            self.db, self.listing(), self.now, idle_s=30, cfg=self.cfg)
        self.assertEqual([a["type"] for a in out], ["backlog_empty"])

    def test_declared_system_reservation_never_offers_clear(self):
        lot = self.reserve_system("system:factures")
        alerts = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], idle_s=30,
            paid=("deepseek",))
        self.assertEqual(len(alerts), 1)
        detail = alerts[0]["detail"]
        self.assertIn("reserved to an external executor", detail)
        self.assertIn("system:factures", detail)
        self.assertNotIn("--clear", detail)
        briefs = sous_utilisation.orchestrator_briefs(
            dict(alerts[0], orchestrators=["pilote"]), self.listing())
        self.assertTrue(briefs)
        for text in briefs.values():
            self.assertNotIn("--clear", text)
        self.assertIn("external executor acts", next(iter(briefs.values())))


class HoldReviewTest(_Base):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1"):
            self.agent(name, team="ameesh")
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        pilots = mock.patch("ameesh.alert_briefs.project_pilots",
                            return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        self.state: dict = {}
        self.t0 = time.time()
        self.listing = storage.of(self.db).operations.listing()

    def make_split(self, note):
        lot = int(work.add(
            self.db, title="Découper la feuille de route de ameesh",
            app="ameesh", source=fd.source_of("ameesh"),
            actor="ameesh:file-decoupage", cfg=self.cfg)["id"])
        work.assign(self.db, lot, "pilote", actor="human:alice", cfg=self.cfg)
        self.db.execute(
            "UPDATE work_items SET created_at = to_timestamp(%s) WHERE id = %s",
            (self.t0 - 49 * 3600, lot))
        work.note(self.db, lot, note, actor="human:alice")
        return lot

    def run_pass(self, offset):
        return fd.run(None, self.db, now=self.t0 + offset, state=self.state,
                      listing=self.listing, canons=[], settings=SETTINGS)

    def mails(self, recipient="pilote"):
        return self.db.query(
            "SELECT body FROM agent_mailbox WHERE recipient = %s ORDER BY id",
            (recipient,))

    def test_hold_citing_taken_lots_wakes_the_carrier_once(self):
        a = int(work.add(self.db, title="lot A", app="ameesh",
                         assignee="dev0", actor="human:alice",
                         cfg=self.cfg)["id"])
        b = int(work.add(self.db, title="lot B", app="ameesh",
                         actor="human:alice", cfg=self.cfg)["id"])
        note = ("hold: découpage en attente (auditeur #999999) — réexamen quand"
                " #%d et #%d sont pris" % (a, b))
        split = self.make_split(note)
        # Un seul cité est pris : le hold tient, le pilote n'est pas réveillé.
        out = self.run_pass(1900)
        row_b = work.get(self.db, b)
        self.assertEqual((row_b["assignee"], row_b["state"]), (None, "intake"),
                         row_b)
        self.assertEqual([g for g in out if g["kind"] == "hold_review"], [])
        self.assertEqual(self.mails(), [])
        # Les deux sont pris : réveil du porteur du découpage, une seule fois.
        work.assign(self.db, b, "dev1", actor="human:alice", cfg=self.cfg)
        out = self.run_pass(2000)
        got = [g for g in out if g["kind"] == "hold_review"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["lot"], split)
        # #11595 : #a, déjà pris au hold, décrit la file ; seul #b est attendu
        self.assertEqual(got[0]["cited"], [b])
        bodies = [row["body"] for row in self.mails()]
        self.assertEqual(len(bodies), 1, bodies)
        self.assertIn("pilote : servir ou relever le hold de #%d" % split,
                      bodies[0])
        self.assertIn("#%d" % b, bodies[0])
        events = [r["note"] for r in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (split,))]
        self.assertTrue(any(str(n).startswith(fd.HOLD_REVIEW_NOTE_PREFIX)
                            for n in events), events)
        # Idempotent : la marque sur le lot empêche un second courrier.
        out = self.run_pass(2500)
        self.assertEqual([g for g in out if g["kind"] == "hold_review"], [])
        self.assertEqual(len(self.mails()), 1)

    def test_delivered_and_validated_cited_lots_release_the_hold_review(self):
        a = int(work.add(self.db, title="lot livré", app="ameesh",
                         actor="human:alice", cfg=self.cfg)["id"])
        b = int(work.add(self.db, title="lot validé", app="ameesh",
                         actor="human:alice", cfg=self.cfg)["id"])
        split = self.make_split(
            "hold: découpage en attente — réexamen quand #%d et #%d sont livrés"
            % (a, b))
        self.assertEqual([g for g in self.run_pass(1900)
                          if g["kind"] == "hold_review"], [])
        self.db.execute(
            "UPDATE work_items SET state = 'merged' WHERE id = %s", (a,))
        self.db.execute(
            "UPDATE work_items SET state = 'validated' WHERE id = %s", (b,))
        out = self.run_pass(2000)
        got = [g for g in out if g["kind"] == "hold_review"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["lot"], split)
        self.assertEqual(sorted(got[0]["cited"]), sorted([a, b]))

    def test_cited_lots_already_resolved_at_hold_do_not_wake(self):
        """#11595 : tous les cités déjà pris ou livrés au hold : contexte,
        aucun courrier, à aucune passe ni après perte de l'instantané."""
        a = int(work.add(self.db, title="lot pris", app="ameesh",
                         assignee="dev0", actor="human:alice",
                         cfg=self.cfg)["id"])
        b = int(work.add(self.db, title="lot livré", app="ameesh",
                         assignee="dev1", actor="human:alice",
                         cfg=self.cfg)["id"])
        self.db.execute(
            "UPDATE work_items SET state = 'merged' WHERE id = %s", (b,))
        split = self.make_split(
            "hold: découpage en attente de la prochaine tâche de sous-usage"
            " (file : #%d pris, #%d livré)" % (a, b))
        for offset in (1900, 2000, 2500):
            out = self.run_pass(offset)
            self.assertEqual([g for g in out if g["kind"] == "hold_review"],
                             [])
        self.state.pop(fd.HOLD_REVIEW_STATE_KEY, None)
        self.assertEqual([g for g in self.run_pass(3000)
                          if g["kind"] == "hold_review"], [])
        self.assertEqual(self.mails(), [])
        # levée : l'instantané part avec le hold
        work.note(self.db, split, "unhold: reprise", actor="human:alice")
        self.run_pass(3500)
        self.assertNotIn(str(split),
                         self.state.get(fd.HOLD_REVIEW_STATE_KEY) or {})

    def test_one_cited_pending_at_hold_then_taken_wakes_once(self):
        """#11595 : un cité en attente au hold, pris ensuite : un courrier."""
        context = int(work.add(self.db, title="lot pris", app="ameesh",
                               assignee="dev0", actor="human:alice",
                               cfg=self.cfg)["id"])
        waited = int(work.add(self.db, title="lot attendu", app="ameesh",
                              actor="human:alice", cfg=self.cfg)["id"])
        split = self.make_split(
            "hold: découpage en attente — #%d pris, réexamen quand #%d est pris"
            % (context, waited))
        self.assertEqual([g for g in self.run_pass(1900)
                          if g["kind"] == "hold_review"], [])
        work.assign(self.db, waited, "dev1", actor="human:alice", cfg=self.cfg)
        got = [g for g in self.run_pass(2000) if g["kind"] == "hold_review"]
        self.assertEqual([(g["lot"], g["cited"]) for g in got],
                         [(split, [waited])])
        self.run_pass(2500)
        self.assertEqual(len(self.mails()), 1)

    def test_hold_without_known_cited_lot_does_not_wake(self):
        self.make_split("hold: attente du message #999999")
        out = self.run_pass(2000)
        self.assertEqual([g for g in out if g["kind"] == "hold_review"], [])
        self.assertEqual(self.mails(), [])


if __name__ == "__main__":
    unittest.main()
