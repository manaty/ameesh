# SPDX-License-Identifier: AGPL-3.0-only
"""#11588 — la revue du hold de découpage ne doit pas être retenue par un lot
réservé à un exécutant externe.

Constat (auditeur, 31/12, staging v2.60.11) : un hold de découpage cite des
lots démarrables et des gestes bureau (#10973, #8556, …), lots `intake` sans
assignee, réservés à un exécutant externe. Ces lots ne sont pas assignables
(#3447) : `_hold_cited_state` les comptait non résolus et la revue du hold ne
partait jamais.

Témoin : un hold qui cite un lot pris et un lot réservé au bureau déclenche
la revue du porteur du découpage ; le lot réservé ne la retient pas.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import file_decoupage as fd, mechanics, storage, work

from .test_l119_backlog import _Base

SETTINGS = mechanics.QueueFill(repos_part=0.20, repos_s=1800)


class HoldReviewExternalExecutorTest(_Base):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "bureau"):
            self.agent(name, team="ameesh")
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        self.db.execute(
            "UPDATE agent_registry SET mode = 'externe' WHERE name = 'bureau'")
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

    def run_pass(self, offset=2000):
        return fd.run(None, self.db, now=self.t0 + offset, state=self.state,
                      listing=self.listing, canons=[], settings=SETTINGS)

    def test_hold_citing_taken_and_bureau_lots_triggers_review(self):
        taken = int(work.add(self.db, title="lot pris", app="ameesh",
                             actor="human:alice", cfg=self.cfg)["id"])
        bureau = int(work.add(
            self.db, title="geste bureau", app="ameesh",
            external_executor="bureau", actor="human:alice",
            cfg=self.cfg)["id"])
        split = self.make_split(
            "hold: réexamen quand #%d et le geste bureau #%d sont servis"
            % (taken, bureau))
        # #11595 : le lot attendu est pris après la première lecture du hold
        self.assertEqual([g for g in self.run_pass(1900)
                          if g["kind"] == "hold_review"], [])
        work.assign(self.db, taken, "dev0", actor="human:alice", cfg=self.cfg)
        out = self.run_pass()
        got = [g for g in out if g["kind"] == "hold_review"]
        self.assertEqual(len(got), 1, out)
        self.assertEqual(got[0]["lot"], split)
        self.assertEqual(got[0]["cited"], [taken])
        mails = self.db.query(
            "SELECT body FROM agent_mailbox WHERE recipient = 'pilote'"
            " ORDER BY id")
        self.assertEqual(len(mails), 1, mails)
        body = mails[0]["body"]
        self.assertIn("pilote : servir ou relever le hold de #%d" % split,
                      body)
        self.assertIn("#%d" % taken, body)
        self.assertNotIn("#%d" % bureau, body)


if __name__ == "__main__":
    unittest.main()
