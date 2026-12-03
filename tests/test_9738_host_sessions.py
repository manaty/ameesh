# SPDX-License-Identifier: AGPL-3.0-only
"""A presence stream survives raw-sample retention and runner overlap."""
from ameesh import storage
from .support import PgTestCase


class HostSessionsTest(PgTestCase):
    def test_multiple_processes_and_expired_reconnect(self):
        hosts = storage.of(self.db).hosts
        def record(process):
            hosts.record({"host": "session-test", "presence_process_id": process,
                          "presence_ttl_s": 180, "runner_id": "same-name",
                          "ameesh_version": "1.2.3", "ameesh_commit": "abcdef1"})

        record("one")
        record("two")
        record("one")
        rows = self.db.query("SELECT * FROM host_sessions WHERE host = %s ORDER BY id",
                             ("session-test",))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["disconnected_at"] is None for row in rows))
        self.db.execute("UPDATE host_sessions SET expires_at = now() - interval '1 second' "
                        "WHERE host = %s AND process_id = %s", ("session-test", "one"))
        record("one")
        rows = self.db.query("SELECT * FROM host_sessions WHERE host = %s ORDER BY id",
                             ("session-test",))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["disconnected_at"], rows[0]["last_seen_at"])
        self.assertIsNone(rows[1]["disconnected_at"])
        self.assertIsNone(rows[2]["disconnected_at"])
        self.db.execute("DELETE FROM host_resources WHERE host = %s", ("session-test",))
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM host_sessions WHERE host = %s",
                                       ("session-test",))[0]["n"], 3)
