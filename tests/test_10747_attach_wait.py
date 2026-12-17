# SPDX-License-Identifier: AGPL-3.0-only
"""#10747: `ameesh attach --wait` attends un hôte perdu / un canon périmé.

Le cas signalé (manaty/ameesh#7826) : au réveil d'un poste, l'hôte est `lost`
et le canon partagé a vieilli ; `attach --wait --max 4h` refusait tout de suite
avec un message générique citant trois causes fausses. `--wait` doit attendre
une raison transitoire jusqu'à `--max`, dire ce qu'il attend sur stderr sans
écrire dans la TUI, et refuser immédiatement une raison définitive en citant
les raisons d'admission d'`agent observe` (`agent_observation._admission`).
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import time
import unittest
from unittest import mock

from ameesh import agent_observation, registry
from ameesh.runner import run_attach

from .support import FAKEBIN, PgTestCase

AGENT = "attw"
SHA = "a" * 40


class AttachWaitTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for statement in (
            "DELETE FROM host_release_fence_receipts",
            "DELETE FROM host_release_fences",
            "DELETE FROM host_release_operations",
            "DELETE FROM host_lifecycle_agents",
            "DELETE FROM host_lifecycle",
            "DELETE FROM canon_state",
            "DELETE FROM host_holds",
            "DELETE FROM host_hold_events",
        ):
            self.db.execute(statement)
        self.host = self.cfg.host
        self.register(AGENT, "claude", cwd=self.tmp)
        self.db.execute(
            "UPDATE agent_registry SET responsible = 'human:alice',"
            " handoff_fenced = false WHERE name = %s", (AGENT,))
        patch = mock.patch.dict(os.environ, {"AMEESH_BIN_DIR": FAKEBIN,
                                             "AMEESH_TEST_LOG": self.turns_log})
        patch.start()
        self.addCleanup(patch.stop)

    # -- fixtures ---------------------------------------------------------

    def host_mode(self, mode, *, claims_open=True):
        self.db.execute(
            "INSERT INTO host_lifecycle (host, mode, generation, actor,"
            " release_state, claims_open)"
            " VALUES (%s, %s, 1, 'test', %s, %s)"
            " ON CONFLICT (host) DO UPDATE SET mode = excluded.mode,"
            " release_state = excluded.release_state,"
            " claims_open = excluded.claims_open,"
            " updated_at = clock_timestamp()",
            (self.host, mode, "draining" if mode == "draining" else "busy",
             claims_open))

    def canon_state(self, sha=SHA, *, age_s=0, status="ok"):
        self.db.execute(
            "INSERT INTO canon_state (host, canon, status, last_good_commit,"
            " last_good_at, checked_at)"
            " VALUES (%s, '', %s, %s, now(), now() - make_interval(secs => %s))"
            " ON CONFLICT (host, canon) DO UPDATE SET status = excluded.status,"
            " last_good_commit = excluded.last_good_commit,"
            " checked_at = excluded.checked_at",
            (self.host, status, sha, age_s))

    def governed(self, *, age_s=0):
        self.db.execute(
            "UPDATE agent_registry SET canon_ref = %s, placement_ok = true,"
            " placement_profile = ameesh_placement_profile("
            "host, harness, provider, model, credential_mode)"
            " WHERE name = %s",
            ("agents/%s@%s" % (AGENT, SHA), AGENT))
        self.canon_state(SHA, age_s=age_s)

    def fence(self):
        self.db.execute(
            "INSERT INTO host_release_operations (operation, host, manifest_digest)"
            " VALUES ('op-10747', %s, %s)", (self.host, "b" * 64))
        self.db.execute(
            "INSERT INTO host_release_fences (host, operation, probe)"
            " VALUES (%s, 'op-10747', 'probe10747')", (self.host,))

    def attach(self, *, wait=True, max_seconds=120, on_sleep=None, cfg=None,
               stub_avatar=False):
        """Run attach with a fake monotonic clock advancing 2 s per wait.

        `on_sleep(clock, waits)` runs before each 2 s wait returns, so a test
        can heal the host or refresh the canon exactly as a real recovery
        would between two claim attempts. A governed agent needs a canon card
        for the pre-attach avatar-tools check; these tests carry none, so
        `stub_avatar` replaces that unrelated pre-check.
        """
        cfg = cfg or self.cfg
        clock = {"t": 1000.0}
        sleeps = []
        original_sleep = time.sleep

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if seconds == 2.0:
                clock["t"] += 2.0
                if on_sleep is not None:
                    on_sleep(clock, sleeps.count(2.0))
                return
            original_sleep(min(seconds, 0.01))

        err = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch(
                "ameesh.runner.time.monotonic",
                side_effect=lambda: clock["t"]))
            stack.enter_context(mock.patch(
                "ameesh.runner.time.sleep", side_effect=fake_sleep))
            if stub_avatar:
                stack.enter_context(mock.patch(
                    "ameesh.runner.avatar_tools.prepare", return_value=None))
            with contextlib.redirect_stderr(err):
                code = run_attach(cfg, self.db, AGENT, wait=wait,
                                  max_seconds=max_seconds, ttl=30)
        return code, err.getvalue(), sleeps

    # -- transient reasons: wait, then take the lease ---------------------

    def test_lost_host_waits_then_takes_the_lease(self):
        self.host_mode("lost")

        def heal(_clock, waits):
            if waits == 1:
                self.host_mode("available")

        code, err, sleeps = self.attach(on_sleep=heal)
        self.assertEqual(code, 0, err)
        self.assertIn(
            "waiting: host %s recovering (lost → available after 180 s of "
            "readings" % self.host, err)
        self.assertEqual(err.count("waiting:"), 1)
        self.assertIn(2.0, sleeps)
        self.assertEqual(len(self.turns()), 1)
        self.assertIsNone(registry.get(self.db, AGENT)["lease_owner"])

    def test_stale_canon_waits_then_takes_the_lease_when_fresh(self):
        self.governed(age_s=600)

        def heal(_clock, waits):
            if waits == 1:
                self.canon_state(SHA, age_s=0)

        code, err, sleeps = self.attach(on_sleep=heal, stub_avatar=True)
        self.assertEqual(code, 0, err)
        self.assertIn("waiting: canon sync stale (last sync", err)
        self.assertIn("> 300 s)", err)
        self.assertEqual(err.count("waiting:"), 1)
        self.assertIn(2.0, sleeps)
        self.assertEqual(len(self.turns()), 1)

    def test_transient_reason_without_wait_refuses_immediately_and_names_wait(self):
        self.host_mode("lost")
        code, err, sleeps = self.attach(wait=False)
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("host_claims_closed: host %s recovering" % self.host, err)
        self.assertIn("rerun with --wait to wait", err)
        self.assertNotIn("waiting:", err)
        self.assertEqual(self.turns(), [])

    # -- max exhausted ----------------------------------------------------

    def test_wait_max_exhausted_refuses_citing_reason_and_expected_recovery(self):
        self.host_mode("lost")
        self.governed(age_s=600)
        code, err, sleeps = self.attach(max_seconds=5, stub_avatar=True)
        self.assertEqual(code, 3)
        self.assertIn("agent attw not claimable after 5 s:", err)
        self.assertIn("host_claims_closed: host %s recovering "
                      "(lost → available after 180 s of readings" % self.host, err)
        self.assertIn("canon_stale: canon sync stale (last sync", err)
        self.assertIn("attach refused", err)
        self.assertIn("waiting:", err)
        self.assertTrue(sleeps)
        self.assertEqual(self.turns(), [])

    def test_waiting_and_refusal_texts_come_from_observation_admission(self):
        self.host_mode("lost")
        self.governed(age_s=600)
        document = agent_observation.observe(self.db, AGENT, cfg=self.cfg)
        snapshot = agent_observation.claim_admission(self.db, AGENT, cfg=self.cfg)
        reasons = [code for code in document["admission"]["reasons"]
                   if code != "mode_externe"]
        self.assertEqual(snapshot["reasons"], reasons)
        self.assertEqual(snapshot["reasons"],
                         ["host_claims_closed", "canon_stale"])
        described = agent_observation.describe_claim_admission(snapshot)
        self.assertTrue(described["known"])
        self.assertTrue(described["transient"])
        self.assertIn("host %s recovering" % self.host, described["waiting"])
        self.assertIn("canon sync stale", described["waiting"])
        self.assertIn("host_claims_closed: host %s recovering" % self.host,
                      described["refusal"])
        self.assertIn("canon_stale: canon sync stale", described["refusal"])
        self.assertNotIn("waiting:", described["waiting"])

    # -- definitive reasons: immediate refusal ----------------------------

    def test_draining_host_refuses_immediately(self):
        self.host_mode("draining")
        code, err, sleeps = self.attach()
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("host_claims_closed: host %s draining (claims closed)"
                      % self.host, err)
        self.assertEqual(self.turns(), [])

    def test_release_fence_refuses_immediately(self):
        self.fence()
        code, err, sleeps = self.attach()
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("host_claims_closed: host %s under a release fence (op-10747)"
                      % self.host, err)
        self.assertEqual(self.turns(), [])

    def test_retired_agent_refuses_immediately(self):
        self.db.execute("UPDATE agent_registry SET retired_at = now() WHERE name = %s",
                        (AGENT,))
        code, err, sleeps = self.attach()
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("retired: agent is retired", err)
        self.assertEqual(self.turns(), [])

    def test_expired_ephemeral_refuses_immediately(self):
        self.db.execute(
            "UPDATE agent_registry SET ephemeral = true,"
            " ephemeral_expires_at = now() - interval '1 hour' WHERE name = %s",
            (AGENT,))
        code, err, sleeps = self.attach()
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("ephemeral_expired: ephemeral agent expired", err)
        self.assertEqual(self.turns(), [])

    def test_missing_responsible_refuses_immediately(self):
        self.db.execute("UPDATE agent_registry SET responsible = NULL WHERE name = %s",
                        (AGENT,))
        cfg = dataclasses.replace(self.cfg, require_responsible=True)
        with mock.patch.object(self.db, "cfg", cfg):
            code, err, sleeps = self.attach(cfg=cfg)
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("responsible_missing: no responsible human is resolved", err)
        self.assertEqual(self.turns(), [])

    # -- no regression ----------------------------------------------------

    def test_host_hold_keeps_priority_over_a_transient_reason(self):
        self.host_mode("lost")
        self.db.execute(
            "INSERT INTO host_holds (host, reason, author, until)"
            " VALUES (%s, 'disk migration', 'human:alice', now() + interval '1 hour')",
            (self.host,))
        code, err, sleeps = self.attach()
        self.assertEqual(code, 1)
        self.assertNotIn(2.0, sleeps)
        self.assertIn("on hold until", err)
        self.assertNotIn("waiting:", err)
        self.assertNotIn("recovering", err)
        self.assertEqual(self.turns(), [])

    def test_turn_in_progress_still_waits_and_takes_the_lease(self):
        registry.claim(self.db, AGENT, "runner-before", 60)
        self.db.execute(
            "UPDATE agent_registry SET status = 'running', session_id = 'old47'"
            " WHERE name = %s", (AGENT,))

        def finish(_clock, waits):
            if waits == 1:
                self.db.execute(
                    "UPDATE agent_registry SET status = 'idle',"
                    " session_id = 'new47' WHERE name = %s", (AGENT,))

        code, err, sleeps = self.attach(on_sleep=finish)
        self.assertEqual(code, 0, err)
        self.assertIn("turn in progress for %s: waiting…" % AGENT, err)
        self.assertIn(2.0, sleeps)
        self.assertIn("new47", self.turns()[0]["argv"])


if __name__ == "__main__":
    unittest.main()
