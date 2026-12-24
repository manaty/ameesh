# SPDX-License-Identifier: AGPL-3.0-only
"""#11076: a burst host released by the VM adapter (`idle-drained`) or drained
with its claims closed delivers its agents' mail when it powers on again.
`idle_with_mail` and `host_not_ready` stay quiet for its agents while the
mail is younger than the wake delay (measured, else the adapter's default,
never below the ordinary threshold); past it they speak again, and
`host_not_ready` speaks again on a fresh reading of the host. A live host alerts as
before, and an agent admitted on a host still open keeps its alerts."""
from __future__ import annotations

import time

from ameesh import exploitation, mail, storage

from .test_l94_underuse import _Base, _seuils, _types


class ReleasedHostAlertsTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_lifecycle, host_holds, host_resources CASCADE")
        self.db.execute("DELETE FROM vm_adapter_observations")

    def alerts(self):
        return exploitation.alerts(self.cfg, self.db, now=time.time(), **_seuils())

    def waiting(self, name, host, minutes=10):
        self.agent(name, host=host)
        self.db.execute("UPDATE agent_registry SET lease_owner = NULL, "
                        "lease_expires_at = NULL WHERE name = %s", (name,))
        mail.send(self.db, "orch", name, "à lire")
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - make_interval("
                        "mins => %s) WHERE recipient = %s", (minutes, name))

    def not_ready(self, name, host):
        self.agent(name, host=host, status="blocked")
        self.db.execute("UPDATE agent_registry SET status_text = 'hôte non prêt' "
                        "WHERE name = %s", (name,))

    def release(self, host):
        storage.of(self.db).host_lifecycle.drain(
            host, actor="human:test", duration=3600, automatic=True, close_claims=True)
        self.db.execute(
            "UPDATE host_lifecycle SET release_state='idle-drained', "
            "hook_state='idle-drained', released_at=clock_timestamp() "
            "WHERE host=%s", (host,))

    def seen(self):
        return {(a["type"], a["agent"])
                for a in _types(self.alerts(), "idle_with_mail", "host_not_ready")}

    def test_drained_host_with_mail_is_quiet_live_host_alerts(self):
        self.waiting("impl-01", "burst-1")
        self.not_ready("impl-02", "burst-1")
        self.waiting("vivant", "vm")
        self.assertEqual(self.seen(), {("idle_with_mail", "impl-01"),
                                       ("host_not_ready", "impl-02"),
                                       ("idle_with_mail", "vivant")})
        self.release("burst-1")
        self.assertEqual(self.seen(), {("idle_with_mail", "vivant")})

    def test_mail_past_the_wake_delay_speaks_again(self):
        self.waiting("impl-01", "burst-1", minutes=14)
        self.release("burst-1")
        self.assertEqual(self.seen(), set())
        # just past the default wake delay (900 s), without adding the
        # ordinary threshold on top (review B #58088)
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval '901 seconds'")
        [alert] = _types(self.alerts(), "idle_with_mail")
        self.assertEqual(alert["agent"], "impl-01")
        self.assertIn("wake delay", alert["detail"])

    def test_host_not_ready_speaks_again_on_a_fresh_reading(self):
        self.not_ready("impl-02", "burst-1")
        self.release("burst-1")
        self.assertEqual(self.seen(), set())
        storage.of(self.db).hosts.record(dict(
            host="burst-1", turns_in_progress=0, cpu_count=8,
            mem_total_bytes=16 * 1024 ** 3, mem_available_bytes=12 * 1024 ** 3,
            app_cpu=0.1, load1=0.1,
            cgroup={"container": False, "limits_readable": True}))
        self.assertEqual(self.seen(), {("host_not_ready", "impl-02")})

    def test_claims_closed_drain_is_quiet_too(self):
        self.waiting("impl-01", "burst-1")
        storage.of(self.db).host_lifecycle.drain(
            "burst-1", actor="human:test", duration=3600, close_claims=True)
        self.assertEqual(self.seen(), set())

    def test_agent_admitted_on_an_open_host_keeps_its_alert(self):
        self.waiting("multi", "burst-1")
        self.db.execute("UPDATE agent_registry SET admitted_hosts = "
                        "ARRAY['burst-1', 'vm'] WHERE name = 'multi'")
        self.release("burst-1")
        self.assertEqual(self.seen(), {("idle_with_mail", "multi")})


if __name__ == "__main__":
    import unittest
    unittest.main()
