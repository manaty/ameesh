# SPDX-License-Identifier: AGPL-3.0-only
"""#10250 (manaty/ameesh#7346): reserve and settle an account outside a runner turn.

``ameesh.public.accounting`` lets a module's qualification reserve a bounded
amount on a billing account for an agent, then settle or release the same
reservation by ``spend_key``, on the bench only (a created or attached
fixture).  The boundary tests run without a database; the database tests
prove the round trips, every closed refusal, the replay rules, the two
concurrent reservations, and that the runner's own reservation and the
fixture states are left as they were.
"""
from __future__ import annotations

import inspect
import json
import secrets
import subprocess
import threading
import unittest

from tests import support  # isolate host config before product imports
from tests.test_7665_module_contract import SURFACE, frozen_signature, signature_breaks
from tests.test_7701_public_fixture import ADMIN, bench_can_create_database, psql
from ameesh import account_budget, dsn as dsn_mod, public, storage
from ameesh.public import accounting
from ameesh.public import fixture as fixture_mod

MODULE = "contoso-qual"


class SurfaceTest(unittest.TestCase):
    """The frozen surface and the refusals before any database."""

    def test_the_surface_is_exported_and_frozen(self):
        self.assertIn("accounting", public.__all__)
        spec = SURFACE["python"]["accounting"]
        self.assertEqual(spec["module"], accounting.__name__)
        for name, signature in spec["signatures"].items():
            self.assertEqual(signature_breaks(
                frozen_signature(signature),
                inspect.signature(getattr(accounting, name))), [], name)
        constants = spec["constants"]
        self.assertEqual(accounting.SCHEMA, constants["SCHEMA"])
        self.assertEqual(accounting.MAX_USD, constants["MAX_USD"])
        self.assertEqual(list(accounting.SETTLE_STATES), constants["SETTLE_STATES"])
        self.assertEqual(list(accounting.REASONS), constants["REASONS"])
        self.assertEqual(accounting.BENCH_DATABASE.pattern, constants["BENCH_DATABASE"])

    def test_only_a_bench_database_name_is_admitted(self):
        for name in ("ameesh_fixture_ab12", "ameesh_bench_restored_7346"):
            self.assertRegex(name, accounting.BENCH_DATABASE)
        for name in ("ameesh", "ameesh_prod", "postgres", "ameesh_bench_", "ameesh_bench_X",
                     "xameesh_bench_a", "ameesh_bench_a;drop"):
            with self.subTest(name=name):
                self.assertIsNone(accounting.BENCH_DATABASE.match(name))

    def test_only_a_fixture_is_accepted(self):
        for target in (None, object(), "postgresql://x@127.0.0.1:1/prod"):
            with self.subTest(target=target), \
                    self.assertRaises(fixture_mod.FixtureRefused):
                accounting.reserve(target, module=MODULE, agent="a", account="b",
                                   usd=1, spend_key="k")
        uncreated = fixture_mod.Fixture("postgresql://x@127.0.0.1:1/consumer")
        with self.assertRaises(fixture_mod.FixtureRefused):
            accounting.settle(uncreated, module=MODULE, agent="a", account="b",
                              spend_key="k")

    def test_an_invalid_request_is_refused_before_any_write(self):
        class NoDb:
            def transaction(self):
                raise AssertionError("no transaction for an invalid request")

        base = dict(module=MODULE, agent="agent", account="acct", usd=1, spend_key="k-1")
        for change in ({"module": "Bad Module"}, {"module": ""}, {"agent": ""},
                       {"account": ""}, {"spend_key": ""}, {"spend_key": "a b"},
                       {"spend_key": "x" * 129}, {"spend_key": "-opt"},
                       {"usd": 0}, {"usd": -1}, {"usd": float("nan")},
                       {"usd": float("inf")}, {"usd": accounting.MAX_USD + 0.01},
                       {"usd": True}, {"usd": "x"}, {"usd": None}):
            with self.subTest(change=change):
                got = account_budget.module_reserve(NoDb(), **dict(base, **change))
                self.assertFalse(got["ok"])
                self.assertEqual(got["reason"], "invalid_request")
        got = account_budget.module_settle(NoDb(), module=MODULE, agent="agent",
                                           account="acct", spend_key="k-1", state="kept")
        self.assertEqual(got["reason"], "invalid_request")


@unittest.skipUnless(support.REQUIRE_DB, "banc Postgres requis (AMEESH_REQUIRE_DB=0)")
class AccountingDatabaseTest(unittest.TestCase):

    AGENT = "contoso-acct-a-10250"
    OTHER = "contoso-acct-b-10250"
    THIRD = "contoso-acct-c-10250"

    @classmethod
    def setUpClass(cls):
        if not bench_can_create_database():
            raise unittest.SkipTest("bench role has no CREATEDB")
        cls.fixture = fixture_mod.Fixture(ADMIN).create()
        cls.fixture.canon({"index.md": "# accounting\n"})
        for name in (cls.AGENT, cls.OTHER, cls.THIRD):
            cls.fixture.agent(name)
        cls.db = cls.fixture.connect()
        cls.counter = 0

    @classmethod
    def tearDownClass(cls):
        cls.fixture.close()

    def setUp(self):
        type(self).counter += 1
        self.account = "acct-10250-%d" % self.counter
        storage.of(self.db).budgets.account_put(self.account, 5.0, actor="test")
        for name in (self.AGENT, self.OTHER, self.THIRD):
            self.fixture.agent_state(name, "spend_clear")

    def key(self, key):
        # A spend key is unique across accounts: one namespace per test.
        return "t%d-%s" % (self.counter, key)

    def reserve(self, agent=None, usd=2.0, key="k-1", **extra):
        options = dict(module=MODULE, agent=agent or self.AGENT, account=self.account,
                       usd=usd, spend_key=self.key(key))
        options.update(extra)
        return accounting.reserve(self.fixture, **options)

    def settle(self, agent=None, key="k-1", state="settled", **extra):
        options = dict(module=MODULE, agent=agent or self.AGENT, account=self.account,
                       spend_key=self.key(key), state=state)
        options.update(extra)
        return accounting.settle(self.fixture, **options)

    def rows(self):
        return self.db.query("SELECT agent, state, usd::float8 AS usd, spend_key,"
                             " closed_by FROM account_reservations"
                             " WHERE billing_account = %s ORDER BY id", (self.account,))

    def test_reserve_then_settle_the_same_reservation(self):
        got = self.reserve(usd=3)
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["schema"], accounting.SCHEMA)
        self.assertEqual((got["state"], got["usd"], got["spend_key"]),
                         ("open", 3.0, self.key("k-1")))
        self.assertEqual(got["budget"]["reserved_usd"], 3.0)
        self.assertEqual(got["budget"]["remaining_usd"], 2.0)
        done = self.settle()
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["state"], "settled")
        self.assertEqual(done["budget"]["reserved_usd"], 0.0)
        [row] = self.rows()
        self.assertEqual(row["state"], "settled")
        self.assertEqual(row["closed_by"], "module:%s" % MODULE)
        self.assertEqual(row["spend_key"], "module:%s:%s" % (MODULE, self.key("k-1")))

    def test_reserve_then_release(self):
        self.assertTrue(self.reserve()["ok"])
        done = self.settle(state="released")
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["state"], "released")
        self.assertEqual(self.rows()[0]["state"], "released")

    def test_over_the_envelope_is_refused_without_a_row(self):
        self.assertTrue(self.reserve(usd=4)["ok"])
        got = self.reserve(agent=self.OTHER, usd=2, key="k-2")
        self.assertFalse(got["ok"])
        self.assertEqual(got["reason"], "envelope_exceeded")
        self.assertEqual(len(self.rows()), 1)

    def test_replaying_a_spend_key(self):
        self.assertTrue(self.reserve()["ok"])
        again = self.reserve()
        self.assertTrue(again["ok"])
        self.assertTrue(again["replayed"])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.reserve(usd=1)["reason"], "spend_key_conflict")
        self.assertTrue(self.settle()["ok"])
        replay = self.settle()
        self.assertTrue(replay["ok"] and replay["replayed"], replay)
        self.assertEqual(self.settle(state="released")["reason"], "not_open")
        self.assertEqual(self.reserve()["reason"], "already_closed")
        self.assertEqual(len(self.rows()), 1)

    def test_another_agent_account_or_module_cannot_close_it(self):
        self.assertTrue(self.reserve()["ok"])
        self.assertEqual(self.settle(agent=self.OTHER)["reason"], "foreign_owner")
        self.assertEqual(self.settle(account="acct-elsewhere")["reason"], "foreign_owner")
        self.assertEqual(self.settle(module="other-module")["reason"], "unknown_reservation")
        self.assertEqual(self.reserve(agent=self.OTHER)["reason"], "foreign_owner")
        self.assertEqual(self.settle(key="k-unknown")["reason"], "unknown_reservation")
        self.assertEqual(self.rows()[0]["state"], "open")

    def test_unknown_agent_or_account_is_refused(self):
        self.assertEqual(self.reserve(agent="nobody-10250")["reason"], "unknown_agent")
        got = self.reserve(account="acct-without-envelope-10250")
        self.assertEqual(got["reason"], "unknown_account")
        self.assertEqual(self.db.query(
            "SELECT count(*)::int AS n FROM account_reservations"
            " WHERE billing_account = 'acct-without-envelope-10250'")[0]["n"], 0)
        self.assertEqual(self.rows(), [])

    def test_a_runner_reservation_is_never_kept_by_a_module(self):
        runner = self.fixture.agent_state(self.AGENT, "reservation_open",
                                          account=self.account, usd=1)
        got = self.reserve(key="k-busy")
        self.assertEqual(got["reason"], "agent_busy")
        self.assertEqual(storage.of(self.db).budgets.account_get(
            runner["spend_key"])["state"], "open")
        # A module's own open reservation blocks a second one the same way.
        self.assertTrue(self.reserve(agent=self.OTHER, usd=1, key="k-a")["ok"])
        self.assertEqual(self.reserve(agent=self.OTHER, usd=1, key="k-b")["reason"],
                         "agent_busy")

    def test_two_concurrent_reservations_never_overspend(self):
        results = {}

        def run(agent, key):
            results[key] = self.reserve(agent=agent, usd=3, key=key)

        threads = [threading.Thread(target=run, args=(self.AGENT, "c-1")),
                   threading.Thread(target=run, args=(self.OTHER, "c-2"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        oks = sorted(r["ok"] for r in results.values())
        self.assertEqual(oks, [False, True], results)
        refused = [r for r in results.values() if not r["ok"]][0]
        self.assertEqual(refused["reason"], "envelope_exceeded")
        self.assertEqual(len(self.rows()), 1)

    def test_two_concurrent_replays_make_one_row(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.reserve(key="r-1")))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(sorted(r["replayed"] for r in results), [False, True])
        self.assertEqual(len(self.rows()), 1)

    def test_an_attached_bench_copy_is_admitted(self):
        attached = fixture_mod.Fixture.attach(self.fixture.dsn)
        try:
            got = accounting.reserve(attached, module=MODULE, agent=self.AGENT,
                                     account=self.account, usd=1,
                                     spend_key=self.key("attached"))
            self.assertTrue(got["ok"], got)
        finally:
            attached.close()

    def test_an_attached_database_without_a_bench_name_is_never_written(self):
        # A real mesh database reachable by DSN passes the attach probe and the
        # schema check (it is migrated); only its name refuses it.  A migrated
        # copy is renamed out of the bench namespace to stand for it.
        made = fixture_mod.Fixture(ADMIN, keep=True).create()
        made.close()
        name = "accounting_real_10250_%s" % secrets.token_hex(4)
        psql('ALTER DATABASE "%s" RENAME TO "%s"' % (made.database, name))
        real = dsn_mod.with_database(ADMIN, name)
        try:
            attached = fixture_mod.Fixture.attach(real)
            try:
                with self.assertRaises(fixture_mod.FixtureRefused):
                    accounting.reserve(attached, module=MODULE, agent=self.AGENT,
                                       account=self.account, usd=1, spend_key="real-1")
                with self.assertRaises(fixture_mod.FixtureRefused):
                    accounting.settle(attached, module=MODULE, agent=self.AGENT,
                                      account=self.account, spend_key="real-1")
            finally:
                attached.close()
            count = subprocess.run(
                ["psql", "-w", "-d", real, "-Atc",
                 "SELECT count(*) FROM account_reservations"],
                check=True, capture_output=True, text=True, timeout=60).stdout.strip()
            self.assertEqual(count, "0")
        finally:
            psql('DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % name)

    def test_no_secret_and_the_runner_path_unchanged(self):
        got = self.reserve()
        text = json.dumps(got)
        self.assertNotIn(self.fixture.dsn, text)
        self.assertNotIn("postgresql://", text)
        self.assertNotIn("module:%s:" % MODULE, text)
        self.assertTrue(self.settle()["ok"])
        # The runner's admission still reserves and settles the same way.
        profile = type("P", (), {"billing_account": self.account, "reserve_usd": 2.0})()
        self.assertEqual(account_budget.reserve(self.db, self.THIRD, profile, "t:1:x"), "")
        self.assertEqual(account_budget.settle(self.db, "t:1:x")["state"], "open")
        self.assertEqual(storage.of(self.db).budgets.account_get("t:1:x")["state"],
                         "settled")
        self.assertIn("reservation_open", fixture_mod.AGENT_STATES)


if __name__ == "__main__":
    unittest.main()
