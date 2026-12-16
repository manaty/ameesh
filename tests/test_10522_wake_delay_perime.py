# SPDX-License-Identifier: AGPL-3.0-only
"""#10522: a CI wake delay measured before #10475 is ignored.

Seen on 14/12 (#8026): `wake_delay_s` still held the values measured before
#10475 (~86, ~181, ~106 min for the three CI VMs), so the rest stop waited
`2 x delay` (up to 6 h) and never came; a new measure needs a stop first.
A measure made since #10475 (`wake_measured_for`) is kept whole: a real CI
wake is not bounded by `health_deadline_s` (B de ameesh-cx2, 78706a2ae660).
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests.test_5925_vm_adapter import policy
from tests.test_8422_ci_vm_adapter import HOST, CiDomainTest, ci_target
from ameesh import vm_adapter as vm


CI = {'kind': 'ci'}


class WakeDelayTest(unittest.TestCase):
    def test_a_ci_measure_before_10475_is_ignored(self):
        self.assertEqual(vm.wake_delay({'wake_delay_s': 10800, 'wake_measured': False},
                                       policy(), CI), 900)

    def test_a_ci_measure_since_10475_stands_whole(self):
        self.assertEqual(vm.wake_delay({'wake_delay_s': 3000, 'wake_measured': True},
                                       policy(health_deadline_s=1800), CI), 3000)

    def test_an_agent_measure_since_10661_stands_and_an_old_one_is_ignored(self):
        # #10661: agent hosts now measure at the fresh reading, like CI
        # runners; an unmarked value (measured up to `healthy`, staging waits
        # included) is ignored, a marked one is kept.
        self.assertEqual(vm.wake_delay({'wake_delay_s': 1200, 'wake_measured': False},
                                       policy(), {}), 900)
        self.assertEqual(vm.wake_delay({'wake_delay_s': 1200, 'wake_measured': True},
                                       policy(), {}), 1200)

    def test_no_measure_keeps_the_enrolled_delay(self):
        for measured in (None, 0):
            self.assertEqual(vm.wake_delay({'wake_delay_s': measured, 'wake_measured': True},
                                           policy(wake_delay_s=600), CI), 600)


class StaleWakeRestTest(CiDomainTest):
    """The CI rest bound with an observation from before #10475."""

    def setUp(self):
        super().setUp()
        for table in ("vm_adapter_requests", "vm_adapter_observations",
                      "host_lifecycle", "host_holds"):
            self.db.execute("DELETE FROM %s" % table)
        self.provider = mock.Mock()
        self.provider.state.return_value = "running"

    def stale(self, rest_s, *, delay=10800, measured=False):
        self.seed_idle_queue()
        self.seed_runner(last_busy=self.now - rest_s)
        self.observe("running", on_since=self.now - 7200)
        # Before #10475 no `wake_measured_for`; since, the power-on measured.
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=%s, "
                        "wake_measured_for=CASE WHEN %s THEN now() END WHERE host=%s",
                        (delay, measured, HOST))

    def tick(self):
        with mock.patch.object(vm.host_release, "_canon_read",
                               return_value=([object()], False)), \
                mock.patch.object(vm, "ci_stop_evidence",
                                  wraps=vm.ci_stop_evidence) as evidence:
            result = vm.tick_target(
                self.cfg, self.db,
                policy(targets={HOST: ci_target()}), HOST, self.provider)
        return result, evidence.call_args.kwargs["quiet_s"]

    def test_an_old_10800_s_measure_requires_one_hour_of_rest(self):
        self.stale(3700)
        result, quiet_s = self.tick()
        self.assertEqual(quiet_s, 3600)
        self.assertEqual(result, "draining requested")

    def test_a_shorter_rest_still_waits(self):
        self.stale(3000)
        result, quiet_s = self.tick()
        self.assertEqual(quiet_s, 3600)
        self.assertNotEqual(result, "draining requested")

    def test_a_measure_since_10475_keeps_twice_the_wake(self):
        self.stale(3700, delay=3000, measured=True)
        result, quiet_s = self.tick()
        self.assertEqual(quiet_s, 6000)
        self.assertNotEqual(result, "draining requested")


if __name__ == "__main__":
    unittest.main()
