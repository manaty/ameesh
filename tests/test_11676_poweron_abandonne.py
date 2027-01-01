# SPDX-License-Identifier: AGPL-3.0-only
"""#11676: a power-on abandoned before a stop does not start the next wake.

Seen on ameesh-ci-1 (28/12): a busy superseded at 14:01Z left `poweron_at`;
the VM stopped at 17:21Z without `healthy`, the busy of 17:44Z kept the 14:01
power-on (coalesce) and the wake was measured at 14 039 s for ~24 min.
"""
from __future__ import annotations

from tests.test_8422_ci_vm_adapter import HOST, CiDomainTest
from ameesh.storage.postgres.vm_adapter import Queue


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
