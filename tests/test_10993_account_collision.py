import unittest
from types import SimpleNamespace
from unittest.mock import patch, mock_open, Mock

from ameesh import account_collision, accounts


class Operations:
    def __init__(self, rows):
        self.rows = rows

    def listing(self):
        return [{"name": "one", "host": "alpha"},
                {"name": "two", "host": "beta"}]

    def latest_gauges(self, **kwargs):
        return self.rows


def reading(source, used, stamp=990, reset=2000):
    return {"harness": "codex", "account": "primary", "key": "seven_day",
            "source": source, "used": used, "produced_ts": stamp,
            "resets_at_ts": reset}


class CollisionTests(unittest.TestCase):
    def find(self, rows):
        with patch.object(account_collision.storage, "of", return_value=SimpleNamespace(
                operations=Operations(rows))):
            return account_collision.suspects(None, 1000)

    def test_divergence_and_reset(self):
        expected = [("codex", "primary", ["alpha", "beta"])]
        self.assertEqual(self.find([reading("one", .4), reading("two", .55)]), expected)
        self.assertEqual(self.find([reading("one", .4), reading("two", .4, reset=2400)]), expected)

    def test_codex_host_sources_and_missing_provider_identity(self):
        self.assertEqual(self.find([reading("alpha", .4), reading("beta", .8)]),
                         [("codex", "primary", ["alpha", "beta"])])

    def test_no_evidence_for_jitter_stale_or_unknown_source(self):
        for second in (reading("two", .45, reset=2100), reading("two", .9, stamp=1),
                       reading("unknown", .9)):
            self.assertEqual(self.find([reading("one", .4), second]), [])

    def test_provider_identity_agreement_and_disagreement(self):
        rows = [reading("one", .4), reading("two", .8)]
        def identity(host, value):
            return {"harness": "codex", "account": "primary", "host": host,
                    "identity": value}
        store = SimpleNamespace(operations=Operations(rows), accounts=SimpleNamespace(
            provider_identities=lambda since: [identity("alpha", "same"), identity("beta", "same")]))
        with patch.object(account_collision.storage, "of", return_value=store):
            self.assertEqual(account_collision.suspects(None, 1000), [])
            store.accounts.provider_identities = lambda since: [identity("alpha", "one"), identity("beta", "two")]
            self.assertEqual(account_collision.suspects(None, 1000),
                             [("codex", "primary", ["alpha", "beta"])])
            store.operations.rows = []
            self.assertEqual(len(account_collision.suspects(None, 1000)), 1)

    def test_provider_fingerprint_never_returns_account_id(self):
        profile = SimpleNamespace(kind="config_dir", home=lambda: "/profile")
        with patch("builtins.open", mock_open(read_data=b'{"tokens":{"account_id":"private-account"}}')):
            digest = accounts.provider_identity_of("codex", profile)
        self.assertEqual(len(digest), 64)
        self.assertNotIn("private-account", digest)
        with patch("builtins.open", mock_open(read_data=b'{}')):
            self.assertIsNone(accounts.provider_identity_of("codex", profile))
        self.assertIsNone(accounts.provider_identity_of("claude", profile))

    def test_publication_is_optional_and_never_uses_raw_identifier(self):
        profile = SimpleNamespace(kind="config_dir", name="primary", home=lambda: "/profile")
        store = Mock()
        with patch.object(accounts, "identity_of", return_value="directory-hash"), patch(
                "builtins.open", mock_open(read_data=b'{"tokens":{"account_id":"private-account"}}')):
            accounts._publish_identities(store, "alpha", "codex", [profile])
        args = store.publish_provider_identity.call_args.args
        self.assertEqual(args[:3], ("alpha", "codex", "primary"))
        self.assertNotIn("private-account", repr(args))
        store.publish_provider_identity.side_effect = RuntimeError("unavailable")
        with patch.object(accounts, "identity_of", return_value="directory-hash"), patch.object(
                accounts, "provider_identity_of", return_value="digest"):
            accounts._publish_identities(store, "alpha", "codex", [profile])

    def test_doctor_only_local_declared_and_no_raw_readings(self):
        cfg = SimpleNamespace(host="alpha", accounts={})
        with patch.object(account_collision, "suspects", return_value=[
                ("codex", "primary", ["alpha", "beta"])]), patch.object(
                account_collision.accounts, "parse", return_value={"codex": [SimpleNamespace(name="primary")]}):
            lines = account_collision.doctor_lines(cfg, None, 1000)
        self.assertEqual(len(lines), 1)
        self.assertIn("alpha, beta", lines[0])
        self.assertIn("possibly", lines[0])
        self.assertNotIn(".55", lines[0])


from .support import PgTestCase
from ameesh import storage
import time


class ProviderIdentityStorageTests(PgTestCase):
    def test_published_fingerprints_are_compared_across_hosts(self):
        store = storage.of(self.db).accounts
        store.publish_provider_identity("alpha", "codex", "primary", "digest-a")
        store.publish_provider_identity("beta", "codex", "primary", "digest-b")
        self.assertIn(("codex", "primary", ["alpha", "beta"]),
                      account_collision.suspects(self.db, time.time()))
        store.publish_provider_identity("alpha", "codex", "primary", None)
        self.assertNotIn(("codex", "primary", ["alpha", "beta"]),
                         account_collision.suspects(self.db, time.time()))
