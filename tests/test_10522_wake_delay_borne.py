# SPDX-License-Identifier: AGPL-3.0-only
"""#10522: a stored wake delay is bounded by the health deadline.

Seen on 14/12 (#8026): `wake_delay_s` still held the values measured before
#10475 (~86, ~181, ~106 min for the three CI VMs), so the rest stop waited
`2 x delay` (up to 6 h) and never came; a new measure needs a stop first.
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests.test_5925_vm_adapter import policy
from tests.test_8422_ci_vm_adapter import HOST, CiDomainTest, ci_target
from ameesh import vm_adapter as vm


class WakeDelayTest(unittest.TestCase):
    def test_a_stale_measure_is_bounded_by_the_health_deadline(self):
        self.assertEqual(vm.wake_delay({'wake_delay_s': 10800}, policy()), 900)

    def test_a_plausible_measure_stands(self):
        self.assertEqual(vm.wake_delay({'wake_delay_s': 240}, policy()), 240)

    def test_no_measure_keeps_the_enrolled_delay(self):
        for measured in (None, 0):
            self.assertEqual(
                vm.wake_delay({'wake_delay_s': measured}, policy(wake_delay_s=600)), 600)


class StaleWakeRestTest(CiDomainTest):
    """The CI rest bound with an observation from before #10475."""

    def setUp(self):
        super().setUp()
        for table in ("vm_adapter_requests", "vm_adapter_observations",
                      "host_lifecycle", "host_holds"):
            self.db.execute("DELETE FROM %s" % table)
        self.provider = mock.Mock()
        self.provider.state.return_value = "running"

    def stale(self, rest_s):
        self.seed_idle_queue()
        self.seed_runner(last_busy=self.now - rest_s)
        self.observe("running", on_since=self.now - 7200)
        # Measured before #10475: no `wake_measured_for`.
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=10800, "
                        "wake_measured_for=NULL WHERE host=%s", (HOST,))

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


if __name__ == "__main__":
    unittest.main()
