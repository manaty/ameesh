# SPDX-License-Identifier: AGPL-3.0-only
"""#10955 — une note d'épuisement périmée est réexaminée et le pilote alerté.

Constat : sur nexlink, le lot de découpage #10947 portait
`hold: fenêtre : roadmap: épuisée nexlink — jusqu'à l'atterrissage du paquet
develop en cours (… #10928, #10941)` ; #10941 puis #10928 ont été livrés et
#10948-#10950 créés après la note sans y être nommés, mais la note restait un
état final sans réexamen.

Témoins : un lot libre (créé sans assignee, démarrable) né APRÈS la note
sans y être nommé déclenche une seule alerte « note périmée : #N » au pilote
(courrier et journal du lot de découpage), après une fenêtre de regroupement
(#11120) ; deux lots libres créés dans la même fenêtre tiennent dans un seul
courrier qui les liste, et un lot observé libre y reste même s'il est
attribué avant l'échéance. Un lot créé déjà attribué, une livraison seule, un
lot livré avant la note, un lot abandonné ou un lot créé avant elle
n'alertent pas ; le sommeil garde son cours (l'alerte ne rouvre pas à la
place du pilote).
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import file_decoupage as fd, mechanics, notify, registry, work

from .support import PgTestCase

SETTINGS = mechanics.QueueFill(repos_part=0.20, repos_s=1800)


def agent(name, *, idle=True, project="ameesh", **extra):
    row = {"name": name, "mode": "execute", "status": "idle", "lease_live": True,
           "lease_owner": "runner:h1", "unread": 0, "assigned_lot_id": None,
           "active_lots": 0, "actionable_lots": 0 if idle else 1,
           "projects": [project], "responsible": "human:alice"}
    row.update(extra)
    return row


class NamedLotsTest(unittest.TestCase):
    def test_state_document_keeps_the_stale_batch_window(self):
        # #11120 : la fenêtre de regroupement survit au rechargement de
        # l'état du notifieur (document partagé entre hôtes).
        book = {"12": {"event": 3, "since": 100.0, "lots": [4, 7]}}
        doc = dict(notify.empty_state(), stale_note_alerts=book)
        self.assertEqual(notify._state_from_document(doc)["stale_note_alerts"],
                         book)

    def test_lot_refs_ignore_issue_refs_and_duplicates(self):
        text = ("#10928 livré, #10941 livré ; manaty/nexlink#5292 ; "
                "décision #262922 ; #10928 encore cité ; #10930/#10931.")
        self.assertEqual(fd.referenced_lots(text),
                         [10928, 10941, 262922, 10930, 10931])

    def test_a_packet_vehicle_is_recognized_by_source_branch_or_title(self):
        # #10969 : véhicule de paquet (source horaire #3845, porteur d'un
        # paquet `integration/**` ou titre horaire), jamais un lot ordinaire.
        self.assertTrue(fd.is_packet_vehicle(
            {"source": "paquet-horaire (#3845), minuterie"}))
        self.assertTrue(fd.is_packet_vehicle(
            {"branch": "integration/paquet-h-20261221-07"}))
        self.assertTrue(fd.is_packet_vehicle(
            {"title": "Paquet horaire h-20261221-07 — composition"}))
        self.assertFalse(fd.is_packet_vehicle(
            {"branch": "lot/10969-note-epuisement-vehicules-paquets",
             "source": "mesh-design:#10810",
             "title": "Note d'épuisement périmée : ignorer les paquets horaires"}))


class StaleNotePassTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1", "devb0"):
            registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host,
                            cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        pilots = mock.patch("ameesh.alert_briefs.project_pilots",
                            return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        self.state: dict = {}
        self.t0 = time.time()

    # -- helpers ----------------------------------------------------------
    def listing(self, *, idle=2, busy=1):
        return ([agent("dev%d" % i) for i in range(idle)]
                + [agent("devb%d" % i, idle=False) for i in range(busy)])

    def run_pass(self, offset, listing=None):
        return fd.run(None, self.db, now=self.t0 + offset, state=self.state,
                      listing=listing if listing is not None else self.listing(),
                      canons=[], settings=SETTINGS)

    def make_split(self):
        self.assertEqual(self.run_pass(0), [])
        out = self.run_pass(1800)
        self.assertEqual([g["kind"] for g in out], ["split"])
        rows = self.db.query("SELECT id FROM work_items WHERE source = %s",
                             ("file-decoupage:ameesh",))
        return int(rows[0]["id"])

    def new_condition_lot(self, title="condition"):
        """Un lot ouvert du projet, non démarrable (assigné), créé avant la note."""
        ident = int(work.add(self.db, title=title, app="ameesh",
                             actor="pilote")["id"])
        work.assign(self.db, ident, "devb0", actor="pilote")
        return ident

    def new_packet_vehicle(self, name="h-20261221-07"):
        """Un véhicule de paquet horaire (#3845), ouvert et non démarrable."""
        return int(work.add(
            self.db,
            title="Paquet horaire %s — composition automatique (§11 bis, §12)" % name,
            type="evolution", app="ameesh", assignee="pilote", priority=1,
            branch="integration/paquet-%s" % name, branch_target="main",
            source="paquet-horaire (#3845), minuterie",
            cfg=self.cfg)["id"])

    def asleep(self, *names):
        return [agent(name, operator_paused=True,
                      operator_pause_reason=fd.SLEEP_REASON % "ameesh",
                      operator_pause_by=fd.SLEEP_ACTOR,
                      operator_pause_for="human:alice",
                      operator_pause_ts=float(self.t0 + 1900))
                for name in names]

    def split_notes(self, lot):
        return [r["note"] for r in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (int(lot),))]

    def stale_notes(self, lot):
        return [n for n in self.split_notes(lot)
                if n.startswith(fd.STALE_NOTE_PREFIX)]

    def mails(self, recipient):
        return self.db.query(
            "SELECT id, recipient, body FROM agent_mailbox"
            " WHERE recipient = %s ORDER BY id", (recipient,))

    # -- témoins ----------------------------------------------------------
    def test_a_named_lot_delivered_after_the_note_does_not_alert_alone(self):
        # #11120 : une livraison seule ne réveille plus le pilote.
        split = self.make_split()
        condition = self.new_condition_lot()
        work.note(self.db, split,
                  "hold: fenêtre : roadmap: épuisée ameesh — jusqu'à la livraison "
                  "de #%d" % condition, actor="pilote")
        self.assertEqual([g["kind"] for g in self.run_pass(1900)], ["sleep"])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])

        work.close_merged(self.db, condition, sha="abcdef1", actor="pilote")
        listing = self.asleep("dev0", "dev1")
        self.assertEqual(self.run_pass(2000, listing), [])
        self.assertEqual(self.run_pass(4000, listing), [])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])

    def test_a_named_lot_closed_done_after_the_note_does_not_alert(self):
        split = self.make_split()
        condition = self.new_condition_lot()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — attendre #%d" % condition,
                  actor="pilote")
        work.close(self.db, condition, done=True, actor="pilote")
        self.run_pass(1900)
        self.run_pass(4000, self.asleep("dev0", "dev1"))
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])

    def test_a_lot_created_with_an_assignee_does_not_alert(self):
        # #11120 : un lot créé déjà attribué n'est pas démarrable libre.
        split = self.make_split()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — rien de plus pour l'instant",
                  actor="pilote")
        later = int(work.add(self.db, title="lot déjà attribué", app="ameesh",
                             assignee="devb0", actor="pilote",
                             cfg=self.cfg)["id"])
        out = self.run_pass(1900)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(self.run_pass(4000, self.asleep("dev0", "dev1")), [])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])
        self.assertTrue(later)

    def test_a_free_lot_created_after_the_note_alerts_after_the_window(self):
        split = self.make_split()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — rien de plus pour l'instant",
                  actor="pilote")
        later = int(work.add(self.db, title="lot libre né après la note",
                             app="ameesh", actor="pilote")["id"])
        out = self.run_pass(1900)
        self.assertEqual(out, [])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])
        self.assertEqual(self.run_pass(1900 + 300), [])
        self.assertEqual(self.mails("pilote"), [])
        # Fin de la fenêtre : un seul courrier, qui nomme le lot.
        self.assertEqual(self.run_pass(1900 + 1800), [])
        mails = self.mails("pilote")
        self.assertEqual(len(mails), 1, mails)
        self.assertIn("note périmée : #%d" % later, mails[0]["body"])
        self.assertIn("créé après la note", mails[0]["body"])
        notes = self.stale_notes(split)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("note périmée : #%d" % later, notes[0])
        # La même note périmée n'alerte plus.
        self.run_pass(1900 + 2000)
        self.assertEqual(len(self.mails("pilote")), 1)
        self.assertEqual(len(self.stale_notes(split)), 1)

    def test_a_free_lot_assigned_before_the_deadline_still_alerts(self):
        # #11120 (relecture) : un lot libre observé dans la fenêtre reste
        # annoncé même s'il est attribué avant l'échéance ; même seul, il ne
        # fait pas effacer la fenêtre sans courrier.
        split = self.make_split()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — rien de plus pour l'instant",
                  actor="pilote")
        later = int(work.add(self.db, title="lot libre attribué avant l'envoi",
                             app="ameesh", actor="pilote")["id"])
        self.assertEqual(self.run_pass(1900), [])
        self.assertEqual(self.mails("pilote"), [])
        work.assign(self.db, later, "devb0", actor="pilote")
        out = self.run_pass(1900 + 300)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.run_pass(1900 + 1800,
                                       self.asleep("dev0", "dev1")), [])
        mails = self.mails("pilote")
        self.assertEqual(len(mails), 1, mails)
        self.assertIn("note périmée : #%d" % later, mails[0]["body"])
        self.assertIn("créé après la note", mails[0]["body"])
        notes = self.stale_notes(split)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("note périmée : #%d" % later, notes[0])
        self.run_pass(1900 + 2000)
        self.assertEqual(len(self.mails("pilote")), 1)
        self.assertEqual(len(self.stale_notes(split)), 1)

    def test_two_free_lots_within_five_minutes_make_one_mail_listing_them(self):
        # #11120 : deux lots libres nés à 5 min d'intervalle tiennent dans un
        # seul courrier au pilote, qui liste les deux lots.
        split = self.make_split()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — rien de plus pour l'instant",
                  actor="pilote")
        first = int(work.add(self.db, title="premier lot libre", app="ameesh",
                             actor="pilote")["id"])
        self.assertEqual(self.run_pass(1900), [])
        self.assertEqual(self.mails("pilote"), [])
        second = int(work.add(self.db, title="second lot libre", app="ameesh",
                              actor="pilote")["id"])
        self.assertEqual(self.run_pass(1900 + 300), [])
        self.assertEqual(self.mails("pilote"), [])
        # Le premier, observé libre, devient attribué avant l'échéance : il
        # reste dans la fenêtre et le courrier le liste avec le second.
        work.assign(self.db, first, "devb0", actor="pilote")
        self.assertEqual(self.run_pass(1900 + 600), [])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.run_pass(1900 + 1800), [])
        mails = self.mails("pilote")
        self.assertEqual(len(mails), 1, mails)
        self.assertIn("note périmée : #%d" % first, mails[0]["body"])
        self.assertIn("note périmée : #%d" % second, mails[0]["body"])
        notes = self.stale_notes(split)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("note périmée : #%d" % first, notes[0])
        self.assertIn("note périmée : #%d" % second, notes[0])

        # Un troisième lot libre plus tard repart pour sa propre fenêtre et
        # n'alerte que sur le nouveau lot, sans répéter les deux premiers.
        third = int(work.add(self.db, title="troisième lot libre", app="ameesh",
                             actor="pilote")["id"])
        self.assertEqual(self.run_pass(1900 + 2000), [])
        self.assertEqual(self.run_pass(1900 + 2000 + 1800), [])
        mails = self.mails("pilote")
        self.assertEqual(len(mails), 2, mails)
        self.assertIn("note périmée : #%d" % third, mails[1]["body"])
        self.assertNotIn("note périmée : #%d" % first, mails[1]["body"])
        self.assertNotIn("note périmée : #%d" % second, mails[1]["body"])

    def test_a_lot_already_delivered_before_the_note_does_not_alert(self):
        split = self.make_split()
        earlier = self.new_condition_lot()
        work.close_merged(self.db, earlier, sha="abcdef1", actor="pilote")
        old = self.new_condition_lot(title="lot créé avant la note")
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — #%d est déjà livré" % earlier,
                  actor="pilote")
        # Le lot `old`, créé avant la note et non nommé, n'est pas un fait nouveau.
        out = self.run_pass(1900)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])
        self.assertTrue(old)

    def test_a_named_lot_abandoned_after_the_note_does_not_alert(self):
        split = self.make_split()
        condition = self.new_condition_lot()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — attendre #%d" % condition,
                  actor="pilote")
        work.close(self.db, condition, abandoned=True, actor="pilote")
        out = self.run_pass(1900)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])

    # -- #10969 : les véhicules de paquet ne sont pas des faits nouveaux ----
    def test_a_packet_vehicle_created_after_the_note_does_not_alert(self):
        split = self.make_split()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — rien de plus pour l'instant",
                  actor="pilote")
        vehicle = self.new_packet_vehicle()
        out = self.run_pass(1900)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])
        self.assertTrue(vehicle)

    def test_a_named_packet_vehicle_delivered_after_the_note_does_not_alert(self):
        split = self.make_split()
        vehicle = self.new_packet_vehicle("h-20261221-08")
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — attendre #%d" % vehicle,
                  actor="pilote")
        self.assertEqual([g["kind"] for g in self.run_pass(1900)], ["sleep"])
        work.close_merged(self.db, vehicle, sha="abcdef1", actor="pilote")
        listing = self.asleep("dev0", "dev1")
        self.assertEqual(self.run_pass(2000, listing), [])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])

    def test_a_manual_packet_carrier_created_after_the_note_does_not_alert(self):
        split = self.make_split()
        work.note(self.db, split,
                  "roadmap: épuisée ameesh — rien de plus pour l'instant",
                  actor="pilote")
        carrier = int(work.add(
            self.db, title="Paquet manuel — composition (§12)",
            type="evolution", app="ameesh", assignee="pilote", priority=1,
            branch="integration/paquet-manuel-10969", branch_target="main",
            source="mesh-design", cfg=self.cfg)["id"])
        out = self.run_pass(1900)
        self.assertEqual([g["kind"] for g in out], ["sleep"])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.stale_notes(split), [])
        self.assertTrue(carrier)


if __name__ == "__main__":
    unittest.main()
