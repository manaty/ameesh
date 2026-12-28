# SPDX-License-Identifier: AGPL-3.0-only
import json
import tempfile
import unittest
from types import SimpleNamespace

from ameesh import forge_packets, plan_github


class PacketListCacheTest(unittest.TestCase):
    def test_once_processes_share_success_but_refresh_after_expiry(self):
        with tempfile.TemporaryDirectory() as state:
            calls = []
            def gh(args):
                calls.append(args)
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"number": 1, "headRefName": "integration/paquet-1",
                     "headRefOid": "abc", "baseRefName": "main"}]))
            def once(now):
                return forge_packets.open_packets(
                    "org/repo", gh=gh, now=now, cache={},
                    reads=plan_github.SharedReads(state, scope="account"))
            first = once(1000)
            self.assertEqual(once(1001), first)
            self.assertEqual(len(calls), 1)
            self.assertEqual(once(1000 + forge_packets.TTL_S + 1), first)
            self.assertEqual(len(calls), 2)

    def test_failure_is_not_shared_and_accounts_are_isolated(self):
        with tempfile.TemporaryDirectory() as state:
            bad = lambda args: SimpleNamespace(returncode=1, stdout="")
            reads = plan_github.SharedReads(state, scope="account-a")
            self.assertIsNone(forge_packets.open_packets(
                "org/repo", gh=bad, now=1000, cache={}, reads=reads)[0])
            calls = []
            def good(args):
                calls.append(args)
                return SimpleNamespace(returncode=0, stdout="[]")
            for scope in ("account-a", "account-b"):
                self.assertEqual(forge_packets.open_packets(
                    "org/repo", gh=good, now=1001, cache={},
                    reads=plan_github.SharedReads(state, scope=scope))[0], [])
            self.assertEqual(len(calls), 2)
