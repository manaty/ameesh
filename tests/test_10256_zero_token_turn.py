# SPDX-License-Identifier: AGPL-3.0-only
"""#10256 — un tour achevé sans aucun jeton (harnais qui sort 0 sur un compte
sans crédit) ne solde pas son courrier : ses demandes redeviennent non lues,
signalées « re-livrées » ; un tour qui a consommé des jetons solde comme avant.
"""
from __future__ import annotations

import dataclasses
import json
import os
import unittest
from unittest import mock

from ameesh import mail, registry
from ameesh.runner import AgentWorker, Runner

from .support import FAKEBIN, PgTestCase

ZERO = json.dumps({"input_tokens": 0, "output_tokens": 0})


class ZeroTokenTurnTest(PgTestCase):
    def _worker(self, name: str, harness: str = "codex"):
        cfg = dataclasses.replace(self.cfg, interrupt_senders=())
        runner = Runner(cfg, self.db, once=True)
        runner.event_coalesce = 0.0
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, harness, cwd=cwd)
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return worker

    def _env(self, **extra):
        env = {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log}
        env.update(extra)
        return mock.patch.dict(os.environ, env, clear=False)

    def test_zero_token_turn_requeues_its_request(self):
        worker = self._worker("vide")
        rid = mail.send(self.db, "orch", "vide", "Review request: lot #1",
                        kind="request")
        spec = worker.pick()
        self.assertEqual(spec["ids"], [rid])
        with self._env(AMEESH_TEST_CODEX_USAGE=ZERO):
            worker.run_turn(spec)
        row = mail.get(self.db, rid)
        self.assertIsNone(row["delivered_ts"])
        self.assertEqual(row["status"], "pending")
        self.assertTrue(mail.maybe_redelivered(row))
        # le tour suivant, qui consomme des jetons, la reçoit « re-livrée »
        # et la solde
        spec = worker.pick()
        self.assertEqual(spec["ids"], [rid])
        self.assertIn("re-delivered", spec["prompt"])
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])
        self.assertEqual(mail.unread(self.db, "vide"), [])

    def test_turn_with_tokens_settles_its_request(self):
        worker = self._worker("plein")
        rid = mail.send(self.db, "orch", "plein", "question", kind="request")
        spec = worker.pick()
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertIsNotNone(mail.get(self.db, rid)["delivered_ts"])
        self.assertEqual(mail.unread(self.db, "plein"), [])

    def test_measure_of_another_turn_is_not_used(self):
        worker = self._worker("autre")
        worker._turn_tokens = ("turn-old", 0, 0)
        self.assertFalse(worker._zero_token_turn({"turn_id": "turn-new"}))
        self.assertTrue(worker._zero_token_turn({"turn_id": "turn-old"}))
        worker._turn_tokens = None
        self.assertFalse(worker._zero_token_turn({"turn_id": "turn-old"}))
        worker._turn_tokens = ("turn-old", 0, 3)
        self.assertFalse(worker._zero_token_turn({"turn_id": "turn-old"}))


if __name__ == "__main__":
    unittest.main()
