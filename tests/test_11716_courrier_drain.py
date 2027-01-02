# SPDX-License-Identifier: AGPL-3.0-only
"""#11716 : un courrier reçu pendant le drainage n'ouvre aucun tour.

Le SIGTERM de `vm.sh agents redemarrer` pose le drainage ; une notification
de courrier ne doit ni réveiller le worker ni préempter le tour en cours. Le
message reste non lu et sera servi par l'exécuteur redémarré.
"""
from __future__ import annotations

import dataclasses
import json
import os
import unittest
from unittest import mock

from ameesh import mail, registry
from ameesh.runner import AgentWorker, Runner

from .support import PgTestCase


class CourrierPendantDrainTest(PgTestCase):
    def _worker(self, name: str = "pre", *, senders=("orch",)):
        cfg = dataclasses.replace(self.cfg, interrupt_senders=tuple(senders))
        runner = Runner(cfg, self.db, once=True)
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, "claude", cwd=cwd)
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        runner.workers[name] = worker
        self.addCleanup(worker.watchdog_stop.set)
        return runner, worker

    def _dispatch(self, runner, name: str, message_id: int) -> None:
        runner.dispatch({"channel": "agent_mail",
                         "payload": json.dumps({"to": name,
                                                "id": int(message_id)})})

    def _urgent(self, to: str, body: str) -> dict:
        mail.send(self.db, "orch", to, body, kind="event",
                  payload={"urgent": True})
        return [m for m in mail.unread(self.db, to) if m["body"] == body][-1]

    def test_courrier_ordinaire_pendant_le_drainage_ne_reveille_pas(self):
        runner, worker = self._worker()
        mail.send(self.db, "pair", "pre", "message pendant le drain")
        row = mail.unread(self.db, "pre")[-1]
        runner.draining.set()
        worker.wake.clear()
        worker._priority_wake = False
        with mock.patch("ameesh.runner.log_async") as log:
            self._dispatch(runner, "pre", row["id"])
        self.assertFalse(worker.wake.is_set(), "le courrier ne réveille pas le worker")
        self.assertFalse(worker._priority_wake)
        self.assertFalse(worker.preempting.is_set())
        self.assertIn("runner draining", " ".join(
            str(call.args[0]) for call in log.call_args_list))
        self.assertEqual([m["id"] for m in mail.unread(self.db, "pre")],
                         [row["id"]], "le courrier attend le redémarrage")

        # Hors drainage, le même courrier réveille normalement le worker.
        runner.draining.clear()
        with mock.patch("ameesh.runner.log_async"):
            self._dispatch(runner, "pre", row["id"])
        self.assertTrue(worker.wake.is_set())
        self.assertTrue(worker._priority_wake)

    def test_urgent_pendant_le_drainage_ne_preempte_pas(self):
        runner, worker = self._worker()
        row = self._urgent("pre", "incident pendant le drain")
        runner.draining.set()
        worker.wake.clear()
        worker._priority_wake = False
        generation = worker.preempt_gen
        with mock.patch.object(worker, "request_preempt") as preempt, \
             mock.patch("ameesh.runner.log_async"):
            self._dispatch(runner, "pre", row["id"])
        preempt.assert_not_called()
        self.assertFalse(worker.preempting.is_set())
        self.assertEqual(worker.preempt_gen, generation)
        self.assertFalse(worker.wake.is_set())
        self.assertFalse(worker._priority_wake)
        self.assertEqual([m["id"] for m in mail.unread(self.db, "pre")],
                         [row["id"]], "l'urgent attend le redémarrage")

    def test_urgent_hors_drainage_preempte_toujours(self):
        runner, worker = self._worker()
        row = self._urgent("pre", "incident hors drain")
        with mock.patch("ameesh.runner.log_async"):
            self._dispatch(runner, "pre", row["id"])
        self.assertTrue(worker.preempting.is_set())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
