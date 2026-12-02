# SPDX-License-Identifier: AGPL-3.0-only
"""Verify portfolio actors against the accepted federation and the local account."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ameesh import canon, identity, roadmap_project_identity as subject
from . import support  # Isolate the ambient mesh identity and configuration.


def member(name, account):
    return SimpleNamespace(title=name, local_accounts=[account])


class PortfolioIdentity(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(host="terminal", canon_entries=[SimpleNamespace(path="factory")])
        self.db = object()
        self.snapshot = canon.Canon(
            root="factory", id="acme", readable=True, sources=[
                canon.Source(member="home", directory="", commit="root"),
                canon.Source(member="team", directory="", commit="child")])
        self.snapshot.members = [member("alice", "operator@terminal")]
        self.journal = dict(root_member="home", root_commit="root",
                            commits={"home": "root", "team": "child"})
        self.enterContext(patch.object(canon, "from_config", return_value=self.snapshot))
        self.enterContext(patch.object(subject.canon_sync, "last_applied", return_value=self.journal))
        self.enterContext(patch.object(subject.decisions, "human_account_proof",
                                       return_value="operator@terminal"))
        self.enterContext(patch.object(subject.decisions, "agent_session_reason", return_value=None))
        self.enterContext(patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="operator")))
        self.binding = self.enterContext(patch.object(identity, "resolve_binding",
                                                      return_value=identity.Binding()))

    def resolve(self, explicit=None, **kwargs):
        return subject.actor(self.cfg, self.db, explicit, **kwargs)

    def test_unix_account_and_canon_authorize_exactly_one_member(self):
        with patch.dict(os.environ, {"USER": "mallory"}):
            self.assertEqual(self.resolve(canon_id="acme"), "human:alice")
            with self.assertRaises(ValueError):
                self.resolve("human:mallory")
        self.snapshot.members.append(member("bob", "operator@terminal"))
        with self.assertRaises(ValueError):
            self.resolve("human:alice")

    def test_unsynced_source_stale_federated_member_and_pretended_unix_user(self):
        for scope in ("home", "team"):
            with self.subTest(scope=scope), patch.dict(self.journal["commits"], {scope: "old"}):
                with self.assertRaisesRegex(ValueError, "synchronized"):
                    self.resolve()
        with patch("pwd.getpwuid", side_effect=KeyError):
            with self.assertRaisesRegex(ValueError, "Unix account"):
                self.resolve()
        self.snapshot.sources[1].mode = "untrusted"
        with self.assertRaises(ValueError):
            self.resolve()
        with self.assertRaises(ValueError):
            self.resolve(canon_id="different")

    def test_agent_requires_a_binding_and_cannot_claim_a_member(self):
        for source in ("runner", "session", "explicit"):
            with self.subTest(source=source):
                self.binding.return_value = identity.Binding(name="builder", source=source, ok=True)
                if source == "explicit":
                    with self.assertRaises(ValueError):
                        self.resolve()
                else:
                    self.assertEqual(self.resolve(), "builder")
                with self.assertRaises(ValueError):
                    self.resolve("human:alice")

    def test_distinct_accounts_sharing_a_member_name_across_canons(self):
        other = canon.Canon(root="lab", id="lab", is_default=False, readable=True,
                            sources=self.snapshot.sources, members=[member("alice", "other@terminal")])
        self.cfg.canon_entries.append(SimpleNamespace(path="lab"))
        with patch.object(canon, "from_config", side_effect=[self.snapshot, other]):
            with self.assertRaisesRegex(ValueError, "unambiguous"):
                self.resolve()
        with patch.object(canon, "from_config", side_effect=[self.snapshot, other]):
            self.assertEqual(self.resolve(canon_id="acme"), "human:alice")
