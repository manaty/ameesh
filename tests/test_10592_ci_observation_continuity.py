# SPDX-License-Identifier: AGPL-3.0-only
"""#10592: an open CI host keeps its provider reading and settles old requests.

15/12: `on_since` of ci-1/2/3 jumped to 07:06Z although the VMs ran since
23:54Z, because the ticks stopped on the reservation read never observed the
provider; and ci-3's generation-20 `idle-drained` stayed pending for hours
while the host served, silently (the open gate hid it from the stall alert).
"""
from __future__ import annotations

import time
from unittest import mock

from tests.test_5925_vm_adapter import policy
from tests.test_8422_ci_vm_adapter import HOST, CiDomainTest, ci_target
from ameesh import host_release, storage, vm_adapter as vm
from ameesh.storage.postgres.vm_adapter import Queue


class OpenCiHostCase(CiDomainTest):
    """Fixtures of an open CI target whose reservation read is unavailable."""

    def setUp(self):
        super().setUp()
        for table in ("vm_adapter_requests", "vm_adapter_observations",
                      "host_lifecycle", "host_holds"):
            self.db.execute("DELETE FROM %s" % table)
        self.provider = mock.Mock()
        self.provider.state.return_value = "running"

    def tick(self):
        target = ci_target(ci_transition={"repo": "manaty/ameesh"})
        with mock.patch.object(vm.host_release, "_canon_read",
                               return_value=([object()], False)):
            return vm.tick_target(
                self.cfg, self.db, policy(targets={HOST: target}), HOST,
                self.provider, ci_read=None)

    def returned(self):
        """A completed return: the host serves, claims open, a newer epoch."""
        api = storage.of(self.db).host_lifecycle
        row = self.control()
        Queue(self.db).request(HOST, row["generation"], row["release_epoch"],
                               "idle-drained")
        self.assertTrue(api.undrain(
            HOST, actor="vm-adapter", claims_open=True,
            generation=row["generation"], release_epoch=row["release_epoch"]))
        self.assertTrue(api.complete_return(HOST, row["generation"]))
        return row


class CiOpenHostTickTest(OpenCiHostCase):
    def test_unavailable_evidence_still_records_the_provider_reading(self):
        self.observe("running", on_since=self.now - 7200)
        self.db.execute("UPDATE vm_adapter_observations SET "
                        "updated_at=clock_timestamp()-interval '60 seconds' "
                        "WHERE host=%s", (HOST,))
        self.assertEqual(self.tick(), "CI reservation evidence unavailable")
        row = Queue(self.db).observation(HOST)
        self.assertEqual(row["provider_state"], "running")
        self.assertLess(Queue(self.db).now() - Queue(self.db).worker_seen(HOST), 5)
        # The continuity is kept: `on_since` is not reset to this tick.
        self.assertLess(row["on_ts"], self.now - 7000)

    def test_a_provider_failure_keeps_the_tick_result(self):
        self.provider.state.side_effect = RuntimeError("api down")
        self.assertEqual(self.tick(), "CI reservation evidence unavailable")

    def test_the_tick_settles_the_request_a_return_superseded(self):
        self.returned()
        self.tick()
        rows = self.db.query("SELECT status FROM vm_adapter_requests "
                             "WHERE host=%s AND state='idle-drained'", (HOST,))
        self.assertEqual([r["status"] for r in rows], ["obsolete"])


class OpenGateObsoleteAlertTest(OpenCiHostCase):
    def alerts(self):
        return [a for a in host_release.alerts(self.cfg, self.db, time.time())
                if a["type"] == "host_release_adapter_stalled"]

    def test_a_row_the_worker_ticked_past_is_signalled(self):
        self.returned()
        self.db.execute("UPDATE vm_adapter_requests SET updated_at="
                        "clock_timestamp()-interval '2 hours' WHERE host=%s "
                        "AND status='pending'", (HOST,))
        self.observe("running", on_since=self.now - 7200)
        alerts = self.alerts()
        self.assertEqual([a["reason"] for a in alerts], ["obsolete"])
        self.assertEqual(alerts[0]["state"], "idle-drained")

    def test_no_worker_tick_since_the_row_stays_silent(self):
        """#5932 auditeur B1: a return alone never raises it."""
        self.returned()
        self.db.execute("UPDATE vm_adapter_requests SET updated_at="
                        "clock_timestamp()-interval '2 hours' WHERE host=%s "
                        "AND status='pending'", (HOST,))
        self.assertEqual(self.alerts(), [])
