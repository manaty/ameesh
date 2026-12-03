# SPDX-License-Identifier: AGPL-3.0-only
import json
import unittest
from unittest import mock
from types import SimpleNamespace

from ameesh import host_cli, host_roster, mcp_actions, mcp_hosts


class RosterTest(unittest.TestCase):
    def test_versions_and_unknown(self):
        self.assertTrue(host_roster.is_behind("1.9.9", "1.10.0"))
        self.assertFalse(host_roster.is_behind("1.10.0", "1.10.0"))
        self.assertIsNone(host_roster.is_behind("unknown", "1.10.0"))
        self.assertIsNone(host_roster.is_behind("1.0.0", None))
        self.assertTrue(host_roster.host_behind({"active_sessions": [
            {"version": "1.0.0"}, {"version": "2.0.0"}]}, "2.0.0", "2.0.0"))
        self.assertIsNone(host_roster.host_behind({"active_sessions": [
            {"version": None}, {"version": "2.0.0"}]}, "2.0.0", "2.0.0"))

    def test_mcp_is_read_only_and_returns_roster(self):
        gate = mcp_hosts.Roster(object(), object())
        with mock.patch("ameesh.mcp_hosts.mesh_cli.host_views", return_value=[{"host": "offline"}]):
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "hosts", "arguments": {}}}
            result = json.loads(mcp_actions.respond(gate, json.dumps(message)))["result"]
        self.assertEqual(result["structuredContent"]["hosts"][0]["host"], "offline")
        self.assertFalse(result["isError"])
        self.assertEqual(gate.call("hosts", {"write": True})["status"], "refused")

    def test_mediated_roster_uses_session_snapshot_and_canon(self):
        store = mock.Mock()
        store.hosts.roster.return_value = {
            "sessions": [{"host": "vm", "online": True, "last_seen_ts": 100,
                          "connected_since_ts": 90, "ameesh_version": "1.0.0",
                          "ameesh_commit": "abcdef1", "active_sessions": [{"version": "1.0.0"}]}],
            "enrolled": [{"host": "offline"}], "latest": [], "minimum_version": "2.0.0"}
        fiche = SimpleNamespace(title="offline", responsible="human:alice")
        book = SimpleNamespace(hosts=[fiche], host=lambda name: fiche if name == "offline" else None)
        with mock.patch("ameesh.storage.of", return_value=store), \
             mock.patch("ameesh.canon.load_configured", return_value=[book]):
            rows = {row["host"]: row for row in host_roster.remote_views(None, None)}
        self.assertTrue(rows["vm"]["version_behind"])
        self.assertFalse(rows["offline"]["online"])
        self.assertEqual(rows["offline"]["responsible"], "human:alice")

    def test_only_human_coordinator_can_set_policy(self):
        member = SimpleNamespace(title="alice", roles=["coordinator"])
        canon = SimpleNamespace(resolve_human=lambda value: value if value == "human:alice" else None,
                                members=[member])
        store = mock.Mock()
        args = SimpleNamespace(by="human:alice", version="1.86.0")
        with mock.patch.object(host_cli, "agent_session", return_value=None), \
             mock.patch.object(host_cli.canon_mod, "load_configured", return_value=[canon]), \
             mock.patch("ameesh.storage.of", return_value=store):
            self.assertEqual(host_cli.cmd_minimum_version(None, None, args), 0)
            store.hosts.set_minimum_version.assert_called_once_with("1.86.0", "human:alice")
            args.by = "human:bob"
            with self.assertRaises(host_cli.Refused):
                host_cli.cmd_minimum_version(None, None, args)
        with mock.patch.object(host_cli, "agent_session", return_value="agent session"):
            with self.assertRaises(host_cli.Refused):
                host_cli.cmd_minimum_version(None, None, args)
