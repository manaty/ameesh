# SPDX-License-Identifier: AGPL-3.0-only
"""#10097: the staging sequence wakes an agent VM drained at rest first.

The adapter is the simulated lifecycle hook of #4148 (no cloud, no SSH): the
VM is drained at rest (`idle-drained`), the sequence asks its return by the
`ameesh host undrain` path, the "boot" is a fresh reading published during the
wait, and the host is back (claims open) before the preflight. A host that
never comes back is named, not a mute `verifier/ko`.
"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import (canon, host_lifecycle, release_cutoff,
                    staging_executor as executor, staging_wake)
from tests import test_4148_host_release as release_tests
from tests import test_4880_staging_executor as executor_tests


def load_tests(loader, tests, pattern):
    """Only this module's tests: the base classes keep their own module."""
    suite = unittest.TestSuite()
    for case in (TargetsTest, WakeTest, TickTest):
        suite.addTests(case(name) for name in sorted(vars(case))
                       if name.startswith("test"))
    return suite


class TargetsTest(unittest.TestCase):
    def targets(self, rows, holds=None):
        store = NS(host_lifecycle=NS(get=lambda host: rows.get(host)))
        with mock.patch.object(staging_wake.storage, "of", return_value=store), \
                mock.patch.object(staging_wake.host_holds, "live",
                                  return_value=holds or {}):
            return staging_wake.targets(object(), list(rows))

    def test_only_automatic_drains_are_woken(self):
        rows = {
            "up": dict(mode="available", claims_open=True),
            "none": None,
            "rest": dict(mode="draining", release_state="idle-drained",
                         automatic=True, claims_open=False),
            "closing": dict(mode="draining", release_state="draining",
                            automatic=True, claims_open=False),
            "booting": dict(mode="returning", automatic=True, claims_open=False),
            "back": dict(mode="returning", automatic=True, claims_open=True),
        }
        self.assertEqual(self.targets(rows), ["rest", "closing", "booting"])

    def test_a_drain_not_ours_to_reverse_is_left_as_before(self):
        rows = {
            "manual": dict(mode="draining", release_state="idle-drained",
                           automatic=False, actor="human:op", claims_open=False),
            "held": dict(mode="draining", release_state="idle-drained",
                         automatic=True, claims_open=False),
            "lost": dict(mode="lost", automatic=True),
        }
        self.assertEqual(self.targets(rows, holds={"held": {"reason": "maintenance"}}), [])

    def test_the_take_does_not_refuse_a_vm_it_will_wake(self):
        topology = canon.StagingTopology(hosts=("ag1", "ag2"), agents=("ag1", "ag2"))
        with mock.patch.object(staging_wake, "targets", return_value=["ag1"]):
            self.assertEqual(executor.waking_hosts(object(), topology), ["ag1"])
        with mock.patch.object(staging_wake, "targets", side_effect=RuntimeError("db")):
            self.assertEqual(executor.waking_hosts(object(), topology), [])
        self.assertEqual(executor.waking_hosts(object(), canon.StagingTopology()), [])


class WakeTest(release_tests.HostReleaseTest):
    """Real lifecycle tables, simulated adapter hook."""

    def drained_at_rest(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.reading()
        self.once(now=time.time())
        control = self.control()
        self.assertEqual(control["release_state"], "idle-drained")
        self.assertTrue(control["automatic"])
        self.assertFalse(control["claims_open"])
        self.clear_calls()

    def test_a_drained_vm_is_woken_and_back_before_the_sequence(self):
        self.drained_at_rest()
        self.assertEqual(staging_wake.targets(self.db, ["vm"]), ["vm"])
        booted = []

        def boot(_seconds):  # the VM starts: its runner publishes a reading
            booted.append(True)
            self.reading()

        refusal = staging_wake.wake(self.cfg, self.db, ["vm"], actor="staging-executor:x",
                                    interval_s=0, sleep=boot)
        self.assertIsNone(refusal)
        self.assertEqual(booted, [True])
        self.assertEqual(self.states(), ["busy"])
        control = self.control()
        self.assertEqual(control["mode"], "returning")
        self.assertTrue(control["claims_open"])
        # Back: nothing left to wake, the preflight reads a live VM.
        self.assertEqual(staging_wake.targets(self.db, ["vm"]), [])

    def test_a_vm_that_never_comes_back_is_named(self):
        self.drained_at_rest()
        clock = [time.time()]

        def wait(seconds):
            clock[0] += max(seconds, 1.0)

        refusal = staging_wake.wake(self.cfg, self.db, ["vm"], actor="staging-executor:x",
                                    timeout_s=60, interval_s=15,
                                    clock=lambda: clock[0], sleep=wait)
        self.assertTrue(refusal.startswith(staging_wake.NOT_RETURNED + " en 60 s: vm ("),
                        refusal)
        self.assertFalse(self.control()["claims_open"])
        # The return intent stays durable: the scanner finishes it later.
        self.assertEqual(self.states()[0], "busy")

    def test_a_lost_lease_stops_the_wait(self):
        self.drained_at_rest()
        refusal = staging_wake.wake(self.cfg, self.db, ["vm"], actor="staging-executor:x",
                                    stopped=lambda: True, sleep=lambda _s: None)
        self.assertEqual(refusal, "execution lease lost while waking vm")

    def test_a_manual_undrain_and_the_wake_share_one_path(self):
        self.drained_at_rest()
        host_lifecycle.undrain(self.cfg, self.db, "vm", actor="human:op")
        self.reading()
        refusal = staging_wake.wake(self.cfg, self.db, ["vm"], actor="staging-executor:x",
                                    sleep=lambda _s: self.reading())
        self.assertIsNone(refusal)
        self.assertEqual(self.states(), ["busy"])
        self.assertTrue(self.control()["claims_open"])


class TickTest(executor_tests.ExecutorTest):
    def setUp(self):
        super().setUp()
        topology = canon.StagingTopology(hosts=("ag1", "ag2", "srv"),
                                         agents=("ag1", "ag2"), server="srv")
        patch = mock.patch.object(release_cutoff, "staging_topology_of",
                                  return_value=topology)
        patch.start()
        self.addCleanup(patch.stop)
        executor.role_run._AlertsExecution.return_value.lost.is_set = lambda: False

    def scripts(self):
        return [argv for argv, _env in self.calls if argv[0] == "bash"]

    def test_the_drained_vm_is_woken_before_the_sequence_runs(self):
        seen = []
        with mock.patch.object(staging_wake, "targets", return_value=["ag1"]), \
                mock.patch.object(staging_wake, "wake", side_effect=lambda *a, **k: (
                    seen.append((list(self.scripts()), self.request.get("woken"),
                                 self.request.get("blocked_reason"))))) as wake:
            result = executor.tick(self.db, self.cfg, self.options)
        self.assertEqual(result["state"], "completed")
        # Woken before the script; the request names the hosts and carries no
        # blocked reason, so #10031's drain guard holds them meanwhile.
        self.assertEqual(seen, [([], ["ag1"], None)])
        self.assertEqual(len(self.scripts()), 1)
        self.assertEqual(wake.call_args.args[2], ["ag1"])
        self.assertEqual(wake.call_args.kwargs["actor"], "staging-executor:host-a")
        self.assertEqual(result["woken"], ["ag1"])

    def test_a_vm_not_back_blocks_by_name_before_any_host_operation(self):
        refusal = staging_wake.NOT_RETURNED + " en 1200 s: ag1 (mode draining, hook busy)"
        with mock.patch.object(staging_wake, "targets", return_value=["ag1"]), \
                mock.patch.object(staging_wake, "wake", return_value=refusal):
            result = executor.tick(self.db, self.cfg, self.options)
        self.assertEqual(result, {"state": "blocked", "reason": refusal})
        self.assertEqual(self.request["state"], "pending")
        self.assertEqual(self.request["blocked_reason"], refusal)
        self.assertEqual(self.scripts(), [])

    def test_nothing_drained_changes_nothing(self):
        with mock.patch.object(staging_wake, "targets", return_value=[]), \
                mock.patch.object(staging_wake, "wake") as wake:
            result = executor.tick(self.db, self.cfg, self.options)
        self.assertEqual(result["state"], "completed")
        self.assertNotIn("woken", result)
        wake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
