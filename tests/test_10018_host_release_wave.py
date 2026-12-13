# SPDX-License-Identifier: AGPL-3.0-only
"""#10018: one release wave, one stalled-adapter alert per recipient.

On 08/12 three hosts and three pilots produced nine wake-up mails in 4 s for
one release wave. The pass now merges the per-host
`host_release_adapter_stalled` alerts of a wave into one alert that lists the
hosts, so each recipient gets one mail. A later wave stays separate, and a
host joining or leaving a live wave does not change the alert identity (no
second mail); the wave identity is its first drain, kept by every control's
durable `requested_ts`.
"""
from __future__ import annotations

import dataclasses
import time
import unittest

from ameesh import alert_briefs, exploitation, host_release, notify, storage

from .support import PgTestCase


class HostReleaseWaveTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM host_lifecycle")
        self.api = storage.of(self.db).host_lifecycle
        self.cfg = dataclasses.replace(
            self.cfg, host_release_adapter_stall=900,
            host_release_drain_bound=2100, host_release_retry=300)

    def stall(self, host, *, age_s=1000.0, requested_at=None):
        """Drain `host` and leave a durable, aged poweroff intent in its queue."""
        self.api.drain(host, actor="human:op", close_claims=True)
        control = self.api.get(host)
        if requested_at is not None:
            self.db.execute(
                "UPDATE host_lifecycle SET requested_at=to_timestamp(%s) "
                "WHERE host=%s", (float(requested_at), host))
            control = self.api.get(host)
        self.db.execute(
            "INSERT INTO vm_adapter_requests(host,generation,release_epoch,state,"
            "status,result,created_at,updated_at) VALUES "
            "(%s,%s,%s,'idle-drained','pending','poweroff intent',"
            "clock_timestamp(),clock_timestamp()-make_interval(secs=>%s))",
            (host, control["generation"], control["release_epoch"],
             float(age_s)))
        return control

    def alerts(self, orchestrators=("pilot-a", "pilot-b", "pilot-c")):
        return [alert for alert in host_release.alerts(
                    self.cfg, self.db, time.time(), orchestrators=orchestrators)
                if alert["type"] == "host_release_adapter_stalled"]

    def test_a_wave_of_three_stalled_hosts_is_one_alert_listing_them(self):
        for host in ("vm-a", "vm-b", "vm-c"):
            self.stall(host)
        found = self.alerts()
        self.assertEqual(len(found), 1, found)
        alert = found[0]
        self.assertTrue(alert["grouped"])
        self.assertEqual(alert["hosts"], ["vm-a", "vm-b", "vm-c"])
        self.assertEqual([cause["host"] for cause in alert["causes"]],
                         ["vm-a", "vm-b", "vm-c"])
        self.assertEqual({cause["reason"] for cause in alert["causes"]},
                         {"poweroff"})
        for host in ("vm-a", "vm-b", "vm-c"):
            self.assertIn(host, alert["detail"])
        self.assertEqual(alert["orchestrators"],
                         ["pilot-a", "pilot-b", "pilot-c"])

    def test_a_wave_across_a_minute_boundary_stays_one_alert(self):
        # #10126: the two drains sit 20 ms apart but on either side of a fixed
        # 60 s bucket; proximity must keep them one wave (CI repro on #10121).
        boundary = float(int(time.time() // 60) * 60)
        first = self.stall("vm-a", requested_at=boundary - 0.01)
        self.stall("vm-b", requested_at=boundary + 0.01)
        self.assertNotEqual(int((boundary - 0.01) // 60),
                            int((boundary + 0.01) // 60))
        found = self.alerts()
        self.assertEqual(len(found), 1, found)
        self.assertEqual(found[0]["hosts"], ["vm-a", "vm-b"])
        # The wave's identity is the first drain of the group.
        self.assertEqual(found[0]["wave"], first["requested_ts"])

    def test_one_mail_per_recipient_lists_every_host(self):
        for host in ("vm-a", "vm-b", "vm-c"):
            self.stall(host)
        alert = self.alerts()[0]
        listing = [{"name": name} for name in
                   ("pilot-a", "pilot-b", "pilot-c", "auditor")]
        briefs = alert_briefs.briefs(
            alert, listing, auditor_names=("auditor",),
            orchestrator_names=("pilot-a", "pilot-b", "pilot-c"))
        # #10382: the stalled adapter is the pilot's/bureau's gesture; the
        # auditor no longer receives it by fallback (it reads it at its pass).
        self.assertEqual(set(briefs), {"pilot-a", "pilot-b", "pilot-c"})
        for text in briefs.values():
            for host in ("vm-a", "vm-b", "vm-c"):
                self.assertIn(host, text)

    def test_a_host_joining_the_wave_keeps_the_same_alert_identity(self):
        self.stall("vm-a")
        alone = self.alerts()[0]
        self.stall("vm-b")
        together = self.alerts()[0]
        self.assertEqual(together["hosts"], ["vm-a", "vm-b"])
        self.assertEqual(exploitation.alert_key(alone),
                         exploitation.alert_key(together))
        self.assertEqual(notify.brief_key_of(alone),
                         notify.brief_key_of(together))

    def test_the_first_host_leaving_keeps_the_wave_identity(self):
        # #10126 B: the identity cannot be the first *remaining* alert, or a
        # host recovering would re-key the wave and mail every recipient again.
        base = time.time() - 30
        self.stall("vm-a", requested_at=base)
        self.stall("vm-b", requested_at=base + 2)
        self.stall("vm-c", requested_at=base + 4)
        before = self.alerts()[0]
        self.assertEqual(before["hosts"], ["vm-a", "vm-b", "vm-c"])
        self.api.undrain("vm-a", actor="human:op")
        after = self.alerts()[0]
        self.assertEqual(after["hosts"], ["vm-b", "vm-c"])
        self.assertEqual(exploitation.alert_key(before),
                         exploitation.alert_key(after))
        self.assertEqual(notify.brief_key_of(before),
                         notify.brief_key_of(after))
        # A simple alert (the last remaining host) keeps the same identity too.
        self.api.undrain("vm-b", actor="human:op")
        last = self.alerts()[0]
        self.assertEqual(last["hosts"], ["vm-c"])
        self.assertEqual(exploitation.alert_key(before),
                         exploitation.alert_key(last))
        self.assertEqual(notify.brief_key_of(before),
                         notify.brief_key_of(last))

    def test_a_later_wave_keeps_its_own_alert(self):
        now = time.time()
        self.stall("vm-a", requested_at=now)
        self.stall("vm-b", requested_at=now - 3600)
        found = self.alerts()
        self.assertEqual(len(found), 2, found)
        self.assertEqual(sorted(tuple(alert["hosts"]) for alert in found),
                         [("vm-a",), ("vm-b",)])
        self.assertNotEqual(exploitation.alert_key(found[0]),
                            exploitation.alert_key(found[1]))


if __name__ == "__main__":
    unittest.main()
