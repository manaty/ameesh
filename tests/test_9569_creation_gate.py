# SPDX-License-Identifier: AGPL-3.0-only
"""#9569 — une file vidée par incident n'est pas une file vide.

Témoins : un hold motivé du pilote sur le lot de découpage suspend le
découpage et le repli de l'auditeur jusqu'à sa levée ; une chute brutale de
`work_items` (max/count sous le dernier relevé sain) gèle toute création de
lot, alerte le pilote une fois, et la veille GitHub ne remet rien tant que le
gel tient ; la levée explicite rétablit la création. La chute est vue à
l'écriture elle-même — par la création (relecture sous verrou) et par le
déclencheur SQL, y compris pour un écrivain de la version précédente (N-1,
avis B de mty-amh-impl-11).
"""
from __future__ import annotations

import dataclasses
import time
import unittest
from unittest import mock

from ameesh import creation_gate, file_decoupage as fd
from ameesh import github_watch as watch
from ameesh import mail, registry, storage, work
from ameesh import sous_utilisation as su
from ameesh.db import DbError

from .support import PgTestCase
from .test_2845_github_watch import NOW, SUB, Api, comment, issue
from .test_3256_file_decoupage import SETTINGS, agent, team


class CreationGateTest(PgTestCase):
    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "pilote", harness="deepseek", host=self.cfg.host,
                        cwd=self.tmp)
        self.now = time.time()

    def seed(self, n=3):
        for i in range(n):
            work.add(self.db, title="file %d" % i, app="ameesh", actor="test",
                     cfg=self.cfg)
        return creation_gate.observe(self.db, now=self.now, cfg=self.cfg)

    def freeze(self):
        state = self.seed()
        self.assertFalse(state["frozen"])
        self.db.execute("TRUNCATE work_items CASCADE")
        with mock.patch.object(su, "alert_orchestrators", return_value=["pilote"]):
            state = creation_gate.observe(self.db, now=self.now + 60, cfg=self.cfg)
        self.assertTrue(state["frozen"])
        return state

    def mails(self):
        return self.db.query(
            "SELECT id, recipient, body FROM agent_mailbox"
            " WHERE recipient = 'pilote' ORDER BY id")

    def test_brutal_drop_freezes_creation_with_a_clear_message(self):
        self.freeze()
        mails = self.mails()
        self.assertEqual(len(mails), 1)
        self.assertIn("fell from 3", mails[0]["body"])
        self.assertIn("incident, not an empty queue", mails[0]["body"])
        with self.assertRaises(work.WorkError) as caught:
            work.add(self.db, title="ne doit pas naître", app="ameesh",
                     actor="test", cfg=self.cfg)
        self.assertIn("creation refused", str(caught.exception))
        self.assertIn("this is an incident, not an empty queue",
                      str(caught.exception))
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM work_items")[0]["n"], 0)

    def test_the_alert_is_sent_once_per_episode(self):
        self.freeze()
        creation_gate.observe(self.db, now=self.now + 120, cfg=self.cfg)
        creation_gate.observe(self.db, now=self.now + 180, cfg=self.cfg)
        self.assertEqual(len(self.mails()), 1)
        self.assertIsNotNone(creation_gate.status(self.db)["alerted_ts"])

    def test_lift_restores_creation_and_moves_the_reading(self):
        self.freeze()
        with self.assertRaises(creation_gate.CreationRefused):
            creation_gate.lift(self.db, actor="human:alice", reason="")
        out = creation_gate.lift(self.db, actor="human:alice",
                                 reason="base restaurée, 8 510 lignes relues",
                                 cfg=self.cfg)
        self.assertTrue(out["changed"])
        self.assertFalse(creation_gate.status(self.db)["frozen"])
        item = work.add(self.db, title="après restauration", app="ameesh",
                        actor="test", cfg=self.cfg)
        self.assertGreater(int(item["id"]), 0)
        events = [row["type"] for row in self.db.query(
            "SELECT type FROM ameesh_events WHERE object = %s ORDER BY id",
            (creation_gate.SCOPE,))]
        self.assertIn("creation.frozen", events)
        self.assertIn("creation.lifted", events)

    def test_an_empty_queue_at_the_first_reading_is_not_an_incident(self):
        state = creation_gate.observe(self.db, now=self.now, cfg=self.cfg)
        self.assertFalse(state["frozen"])
        item = work.add(self.db, title="premier lot", app="ameesh", actor="test",
                        cfg=self.cfg)
        self.assertGreater(int(item["id"]), 0)

    def test_a_creation_between_two_passes_freezes_before_writing(self):
        """Avis B : la création relève la file, elle n'attend pas la passe."""
        self.seed()
        self.db.execute("TRUNCATE work_items CASCADE")
        self.assertFalse(creation_gate.status(self.db)["frozen"])
        with mock.patch.object(su, "alert_orchestrators", return_value=["pilote"]):
            with self.assertRaises(work.WorkError) as caught:
                work.add(self.db, title="ne doit pas naître", app="ameesh",
                         actor="test", cfg=self.cfg)
        self.assertIn("fell from 3", str(caught.exception))
        self.assertTrue(creation_gate.status(self.db)["frozen"])
        self.assertEqual(len(self.mails()), 1)
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM work_items")[0]["n"], 0)

    def test_an_n_minus_one_writer_is_refused_at_the_database_boundary(self):
        """Avis B : le déclencheur tient la porte pour l'ancien code aussi."""
        self.seed()
        self.db.execute("TRUNCATE work_items CASCADE")
        with self.assertRaises(DbError) as caught:
            # L'écriture de la version précédente : elle ne connaît ni
            # `frozen_at` ni `lifted_by` (0618), seul le déclencheur la tient.
            # Elle est refusée dès la chute, avant même le gel écrit.
            self.previous_write(
                "INSERT INTO work_items (title) VALUES ('n-1')",
                added=("frozen_at", "lifted_by"))
        self.assertEqual(caught.exception.constraint, "work_creation_gate_fallen")
        with mock.patch.object(su, "alert_orchestrators", return_value=["pilote"]):
            state = creation_gate.observe(self.db, now=self.now + 60, cfg=self.cfg)
        self.assertTrue(state["frozen"])
        with self.assertRaises(DbError) as caught:
            self.previous_write(
                "INSERT INTO work_items (title) VALUES ('n-1')",
                added=("frozen_at", "lifted_by"))
        self.assertEqual(caught.exception.constraint, "work_creation_gate_frozen")
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM work_items")[0]["n"], 0)
        creation_gate.lift(self.db, actor="human:alice",
                           reason="base restaurée, 8 510 lignes relues",
                           cfg=self.cfg)
        rows = self.db.query("INSERT INTO work_items (title) VALUES ('restauré')"
                             " RETURNING id")
        self.assertGreater(int(rows[0]["id"]), 0)


class DecoupageHoldTest(PgTestCase):
    """Un hold du pilote sur le lot de découpage suspend découpage et repli."""

    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1", "devb0", "devb1", "devb2"):
            registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host,
                            cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        pilots = mock.patch("ameesh.alert_briefs.project_pilots",
                            return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        self.state: dict = {}
        self.t0 = time.time()

    def listing(self):
        return team(2, 3) + [agent("auditeur", roles=["auditeur"])]

    def run_pass(self, offset, listing=None):
        return fd.run(None, self.db, now=self.t0 + offset, state=self.state,
                      listing=listing if listing is not None else self.listing(),
                      canons=[], settings=SETTINGS)

    def split_lots(self):
        return self.db.query(
            "SELECT id, state, assignee FROM work_items WHERE source = %s"
            " ORDER BY id", (fd.source_of("ameesh"),))

    def make_split(self):
        lot = int(work.add(
            self.db, title="Découper la feuille de route de ameesh",
            app="ameesh", source=fd.source_of("ameesh"),
            actor="ameesh:file-decoupage", cfg=self.cfg)["id"])
        self.db.execute(
            "UPDATE work_items SET created_at = to_timestamp(%s),"
            " assignee = 'pilote' WHERE id = %s",
            (self.t0 - 49 * 3600, lot))
        return lot

    def hold(self, lot, text="hold: je ne crée aucun lot avant la restauration"):
        work.note(self.db, lot, text, actor="human:alice")
        self.assertIsNotNone(creation_gate.project_hold(
            self.db, "ameesh", cfg=self.cfg, now=self.t0))

    def unhold(self, lot):
        work.note(self.db, lot, "unhold: restauration constatée",
                  actor="human:alice")
        self.assertIsNone(creation_gate.project_hold(
            self.db, "ameesh", cfg=self.cfg, now=self.t0))

    def mails(self, recipient):
        return self.db.query(
            "SELECT id, recipient, body FROM agent_mailbox"
            " WHERE recipient = %s ORDER BY id", (recipient,))

    def test_a_held_split_suspends_the_auditor_fallback_until_the_lift(self):
        self.run_pass(0)
        lot = self.make_split()
        self.hold(lot)
        self.assertEqual(self.run_pass(1800), [])
        self.assertEqual(self.run_pass(5500), [])
        self.assertEqual(self.mails("auditeur"), [])
        self.unhold(lot)
        out = self.run_pass(5600)
        self.assertEqual([g["kind"] for g in out], ["fallback"])
        self.assertEqual([row["recipient"] for row in self.mails("auditeur")],
                         ["auditeur"])

    def test_an_auto_closed_split_held_by_the_pilot_blocks_a_new_split(self):
        self.run_pass(0)
        lot = self.make_split()
        self.hold(lot)
        # la fermeture automatique ne lève pas un hold de pilote (#5758)
        self.db.execute(
            "UPDATE work_items SET state = 'closed',"
            " close_reason = 'superseded' WHERE id = %s", (lot,))
        out = self.run_pass(1800)
        self.assertEqual([g["kind"] for g in out], ["split_refused"])
        self.assertEqual([row["state"] for row in self.split_lots()], ["closed"])
        # le refus ne se rejoue pas à chaque passe tant que le hold tient
        self.assertEqual(self.run_pass(1850), [])
        self.unhold(lot)
        out = self.run_pass(1900)
        self.assertEqual([g["kind"] for g in out], ["split"])
        self.assertEqual(len(self.split_lots()), 2)


    def test_the_pilot_hold_only_guards_the_decoupage(self):
        """#9792 : la veille GitHub et l'intake ne lisent que la chute."""
        lot = self.make_split()
        self.hold(lot)
        self.assertIsNone(creation_gate.refusal(
            self.db, cfg=self.cfg, now=self.t0))
        why = creation_gate.refusal(
            self.db, hold_project="ameesh", cfg=self.cfg, now=self.t0)
        self.assertIn("creation suspended", why)


class GithubWatchGateTest(PgTestCase):
    """La veille GitHub respecte le même gel, sur tous les hôtes."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE github_watch_cursors, github_watch_events,"
                        " github_watch_scans, github_watch_pending")
        registry.upsert(self.db, "watcher", harness="codex", chantier="app")
        registry.upsert(self.db, "pilote", harness="deepseek", host=self.cfg.host,
                        cwd=self.tmp)
        self.cfg = dataclasses.replace(self.cfg, host="atelier",
                                       github={"host": "atelier"})

    def watcher(self, api):
        return watch.Watcher(self.cfg, api=api, declarations=[SUB])

    def freeze(self):
        for i in range(2):
            work.add(self.db, title="file %d" % i, app="app", actor="test",
                     cfg=self.cfg)
        creation_gate.observe(self.db, now=NOW, cfg=self.cfg)
        self.db.execute("TRUNCATE work_items CASCADE")
        with mock.patch.object(su, "alert_orchestrators", return_value=["pilote"]):
            state = creation_gate.observe(self.db, now=NOW + 1, cfg=self.cfg)
        self.assertTrue(state["frozen"])

    def cursor(self):
        return storage.of(self.db).github_watch.cursor("app", "acme/app")

    def hold(self):
        """#9792 : un hold de pilote sur le lot de découpage, sans chute."""
        lot = int(work.add(
            self.db, title="Découper la feuille de route de app", app="app",
            source=fd.source_of("app"), actor="ameesh:file-decoupage",
            cfg=self.cfg)["id"])
        work.note(self.db, lot, "hold: découpage en attente",
                  actor="human:alice")
        self.assertIsNotNone(creation_gate.project_hold(
            self.db, "app", cfg=self.cfg, now=NOW))
        return lot

    def test_a_pilot_hold_does_not_suspend_the_github_watch(self):
        self.hold()
        watcher = self.watcher(Api([issue()], [comment()]))
        out = watcher.tick(self.db, NOW)
        self.assertEqual([row["events"] for row in out], [2])
        self.assertEqual(len(mail.unread(self.db, "watcher")), 1)
        self.assertIn("acme/app#1", mail.unread(self.db, "watcher")[0]["body"])
        self.assertIsNotNone(self.cursor())

    def test_a_pilot_hold_does_not_suspend_intake(self):
        self.hold()
        item = work.add(self.db, title="demande externe sous hold", app="app",
                        actor="test", cfg=self.cfg)
        self.assertGreater(int(item["id"]), 0)

    def test_a_frozen_watch_delivers_nothing_and_the_lift_restores_it(self):
        self.freeze()
        watcher = self.watcher(Api([issue()], [comment()]))
        self.assertEqual(watcher.tick(self.db, NOW), [])
        self.assertEqual(mail.unread(self.db, "watcher"), [])
        self.assertIsNone(self.cursor())
        creation_gate.lift(self.db, actor="human:alice", reason="base restaurée",
                           cfg=self.cfg)
        out = watcher.tick(self.db, NOW + 901)
        self.assertEqual([row["events"] for row in out], [2])
        self.assertEqual(len(mail.unread(self.db, "watcher")), 1)
        self.assertIn("acme/app#1", mail.unread(self.db, "watcher")[0]["body"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
