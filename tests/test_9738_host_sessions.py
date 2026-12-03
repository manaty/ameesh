# SPDX-License-Identifier: AGPL-3.0-only
"""A presence stream survives raw-sample retention and runner overlap."""
from ameesh import storage
import json
import subprocess
import sys
from .support import PgTestCase


class HostSessionsTest(PgTestCase):
    def test_cli_includes_enrolled_host_never_seen(self):
        self.db.execute(
            "INSERT INTO executors (id, mesh, host, public_key, thumbprint, enrolled_by) "
            "VALUES (%s, %s, %s, '{}'::jsonb, %s, %s)",
            ("0123456789abcdef", "test", "never-seen", "unique-test-thumbprint", "human:test"))
        result = self.mesh("hosts", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        host = next(row for row in rows if row["host"] == "never-seen")
        self.assertFalse(host["online"])
        self.assertIsNone(host["last_seen_ts"])
        self.assertIsNone(host["version_behind"])
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "hosts", "arguments": {}}}
        reply = subprocess.run([sys.executable, "-m", "ameesh.main", "mcp", "hosts"],
                               input=json.dumps(request) + "\n", text=True, capture_output=True,
                               env=self.env(), cwd=self.tmp, timeout=60)
        self.assertEqual(reply.returncode, 0, reply.stderr)
        result = json.loads(reply.stdout)["result"]
        self.assertFalse(result["isError"])
        self.assertTrue(any(row["host"] == "never-seen"
                            for row in result["structuredContent"]["hosts"]))

    def test_minimum_emits_once_per_session_and_policy(self):
        hosts = storage.of(self.db).hosts
        hosts.set_minimum_version("2.0.0", "human:operator")
        reading = {"host": "behind-test", "presence_process_id": "one",
                   "ameesh_version": "1.9.0"}
        hosts.record(reading)
        hosts.record(reading)
        events = lambda: self.db.query("SELECT data FROM ameesh_events WHERE type = %s "
                                       "AND object = %s ORDER BY id",
                                       ("host.version_behind", "host:behind-test"))
        self.assertEqual(len(events()), 1)
        hosts.set_minimum_version("2.1.0", "human:operator")
        hosts.record(reading)
        self.assertEqual(len(events()), 2)
        reading["presence_process_id"] = "two"
        reading["ameesh_version"] = "2.1.0"
        hosts.record(reading)
        self.assertEqual(len(events()), 2)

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
        summary = next(row for row in hosts.presence_sessions() if row["host"] == "session-test")
        self.assertTrue(summary["online"])
        self.assertIsNotNone(summary["connected_since_ts"])
        self.db.execute("UPDATE host_sessions SET expires_at = now() - interval '1 second' "
                        "WHERE host = %s AND process_id = %s", ("session-test", "one"))
        record("one")
        rows = self.db.query("SELECT * FROM host_sessions WHERE host = %s ORDER BY id",
                             ("session-test",))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["disconnected_at"], rows[0]["last_seen_at"])
        self.assertIsNone(rows[1]["disconnected_at"])
        self.assertIsNone(rows[2]["disconnected_at"])
        self.db.execute("UPDATE host_sessions SET expires_at = now() - interval '1 second' "
                        "WHERE host = %s AND disconnected_at IS NULL", ("session-test",))
        summary = next(row for row in hosts.presence_sessions() if row["host"] == "session-test")
        self.assertFalse(summary["online"])
        self.assertIsNotNone(summary["disconnected_ts"])
        hosts.record({"host": "other-host", "presence_process_id": "other"})
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM host_sessions "
                                      "WHERE host = %s AND disconnected_at IS NULL",
                                      ("session-test",))[0]["n"], 0)
        self.db.execute("DELETE FROM host_resources WHERE host = %s", ("session-test",))
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM host_sessions WHERE host = %s",
                                       ("session-test",))[0]["n"], 3)
