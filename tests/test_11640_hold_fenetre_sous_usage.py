# SPDX-License-Identifier: AGPL-3.0-only
"""#11640 — hold de découpage sans lot cité : fenêtre datée posée d'office.

#11707 : la pose d'office (`date_hold`, `next_underuse_at`) est retirée avec
la tâche de sous-usage ; le débit lit encore la marque `split hold window:`
posée avant, sur le lot de découpage encore ouvert. Témoin : avec la marque,
le hold est une fenêtre, pas une attente d'agent ; sans elle, il attend.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import debit, file_decoupage as fd, registry, work

from .support import PgTestCase
from .test_3256_debit_capacity import H, mechanics_doc
from .test_8199_quiet_hold_note import SPLIT

class ReadAutomaticWindowTest(PgTestCase):
    """Le débit de bout en bout : la marque tait l'alerte et l'attente."""

    def setUp(self) -> None:
        super().setUp()
        self.now = time.time()
        for index in range(10):
            name = "w%02d" % index
            registry.upsert(self.db, name, harness="deepseek",
                            host=self.cfg.host, cwd=self.tmp)
            self.db.execute(
                "UPDATE agent_registry SET status = 'idle', mode = 'execute',"
                " lease_owner = %s, lease_expires_at = now() + interval '1 hour',"
                " team = 'ameesh' WHERE name = %s",
                ("runner:w%02d" % index, name))
        self.split = int(work.add(
            self.db, title="Découper la feuille de route de ameesh",
            app="ameesh", source=SPLIT, actor="ameesh:file-decoupage")["id"])
        self.db.execute(
            "UPDATE work_items SET created_at = to_timestamp(%s) WHERE id = %s",
            (self.now - 49 * H, self.split))
        self.note = "hold: j'attends la prochaine tâche de sous-usage"
        self.since = float(int(self.now - 3 * H))
        self.db.execute(
            "INSERT INTO work_item_events"
            " (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, 'build', %s, 'human:owner', to_timestamp(%s))",
            (self.split, self.note, self.since))

    def read(self):
        with mock.patch("ameesh.mechanics.configured",
                        return_value=mechanics_doc()), \
                mock.patch("ameesh.sous_utilisation.critical_verdict",
                           return_value=(False, False)):
            return debit.read(self.db, cfg=self.cfg, now=self.now, hours=6,
                              canons=[], jobs=False)

    def test_the_automatic_window_silences_the_wait(self):
        before = self.read()
        # #11707 : sans travail qui attend, la capacité au repos n'alerte plus
        self.assertEqual(before["capacity"]["alerts"], [])
        self.assertIn(self.split, [row["lot"] for row in before["slow_waits"]])
        key = fd.hold_key({"note": self.note, "since": self.since})
        work.note(self.db, self.split,
                  "%s %s prochaine tâche de sous-usage (claude/primaire/x@1)"
                  % (fd.HOLD_WINDOW_NOTE_PREFIX, key),
                  actor="ameesh:file-decoupage", wake_ts=self.now + 2 * H)
        report = self.read()
        self.assertEqual(report["capacity"]["alerts"], [])
        self.assertIn(self.split, [row["lot"] for row in report["window_waits"]])
        self.assertNotIn(self.split, [row["lot"] for row in report["slow_waits"]])


if __name__ == "__main__":
    unittest.main()
