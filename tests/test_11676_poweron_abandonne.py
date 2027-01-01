# SPDX-License-Identifier: AGPL-3.0-only
"""#11676: a power-on abandoned before a stop does not start the next wake.

Seen on ameesh-ci-1 (28/12): a busy superseded at 14:01Z left `poweron_at`;
the VM stopped at 17:21Z without `healthy`, the busy of 17:44Z kept the 14:01
power-on (coalesce) and the wake was measured at 14 039 s for ~24 min.
"""
from __future__ import annotations

from tests.test_8422_ci_vm_adapter import HOST, CiDomainTest
from ameesh.storage.postgres.vm_adapter import Queue
from ameesh import vm_adapter as vm


class AbandonedPowerOnTest(CiDomainTest):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_observations")
        self.q = Queue(self.db)

    def row(self):
        return self.db.query(
            "SELECT extract(epoch FROM now()-poweron_at)::float8 AS age, "
            "wake_delay_s FROM vm_adapter_observations WHERE host=%s", (HOST,))[0]

    def test_a_stop_after_the_power_on_opens_a_new_wake(self):
        # busy superseded: power-on 4 h ago, then the VM ran and stopped
        # 30 min ago without `healthy`; a new busy powers it on again.
        self.observe("stopped", off_since=self.now - 1800,
                     poweron=self.now - 14400)
        self.q.started(HOST)
        self.assertLess(self.row()['age'], 60)
        self.q.wake_measured(HOST)
        self.assertLess(self.row()['wake_delay_s'], 60)

    def test_a_retry_in_the_same_episode_keeps_the_power_on(self):
        self.observe("stopped", off_since=self.now - 3600,
                     poweron=self.now - 600)
        self.q.started(HOST)
        self.assertGreater(self.row()['age'], 500)

    def test_a_first_power_on_opens_the_wake(self):
        self.observe("stopped", off_since=self.now - 3600)
        self.q.started(HOST)
        self.assertLess(self.row()['age'], 60)


class StaleMeasureTest(CiDomainTest):
    """The row already poisoned on ci-1 (review B of mty-amh-docs-01)."""

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_observations")
        self.q = Queue(self.db)

    def poison(self, *, measured_for, delay, off_since, on_since):
        self.observe("running", on_since=on_since, off_since=off_since)
        self.db.execute(
            "UPDATE vm_adapter_observations SET wake_delay_s=%s, "
            "wake_measured_for=to_timestamp(%s) WHERE host=%s",
            (delay, float(measured_for), HOST))

    def test_a_wake_spanning_a_stop_is_not_a_wake(self):
        # ci-1: measured_for 14:01, off 17:21, on 17:45, delay 14 039 s.
        t0 = self.now - 4 * 86400
        self.poison(measured_for=t0, delay=14039, off_since=t0 + 12000,
                    on_since=t0 + 13440)
        observed = self.q.observe(HOST, "running", 90)
        self.assertIsNone(observed["wake_delay_s"])
        self.assertIsNone(self.q.observed_wake_delay(HOST))
        policy = {"wake_delay_s": 180}
        self.assertEqual(vm.wake_delay(observed, policy, {}), 180)

    def test_a_real_wake_before_a_later_stop_is_kept(self):
        t0 = self.now - 86400
        self.poison(measured_for=t0, delay=120, off_since=t0 + 3600,
                    on_since=t0 + 7200)
        observed = self.q.observe(HOST, "running", 90)
        self.assertEqual(float(observed["wake_delay_s"]), 120)
        self.assertEqual(float(self.q.observed_wake_delay(HOST)), 120)

    def test_the_next_wake_replaces_the_stale_measure(self):
        t0 = self.now - 4 * 86400
        self.poison(measured_for=t0, delay=14039, off_since=t0 + 12000,
                    on_since=t0 + 13440)
        self.observe("stopped", off_since=self.now - 60)
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=14039, "
                        "wake_measured_for=to_timestamp(%s) WHERE host=%s",
                        (float(t0), HOST))
        self.q.started(HOST)
        self.q.wake_measured(HOST)
        self.assertLess(float(self.q.observed_wake_delay(HOST)), 60)
