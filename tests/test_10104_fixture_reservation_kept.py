# SPDX-License-Identifier: AGPL-3.0-only
"""#10104 (manaty/ameesh#7313): a ``kept`` reservation in a chosen period.

The core only writes a reservation in the day of its admission, so a consumer
testing the day rollover (DST days of 23 h and 25 h) inserted the ``kept`` row
by hand.  ``agent_state("reservation_kept", period=...)`` writes it on the
fixture's disposable database; the core's ``account_usage`` counts it in its
day and not in the next.
"""
from __future__ import annotations

import datetime
import unittest

from tests import support  # isolate host config before product imports
from tests.test_7701_public_fixture import ADMIN, bench_can_create_database
from ameesh.public import _fixture_states as states_mod
from ameesh.public import fixture as fixture_mod
from ameesh import storage


class KeptBoundaryTest(unittest.TestCase):

    def test_the_state_is_listed_with_its_options(self):
        self.assertIn("reservation_kept", fixture_mod.AGENT_STATES)
        self.assertEqual(states_mod.STATE_OPTIONS["reservation_kept"],
                         ("account", "usd", "period", "limit_usd", "spend_key", "tz", "at"))

    def test_an_unknown_option_is_refused(self):
        fixture = fixture_mod.Fixture("postgresql://x@127.0.0.1:1/consumer")
        fixture._created = True
        with self.assertRaises(fixture_mod.FixtureRefused):
            fixture.agent_state("contoso-agent", "reservation_kept", closed_by="x")


@unittest.skipUnless(support.REQUIRE_DB, "banc Postgres requis (AMEESH_REQUIRE_DB=0)")
class KeptDatabaseTest(unittest.TestCase):

    AGENT = "contoso-kept-10104"
    OTHER = "contoso-other-10104"

    @classmethod
    def setUpClass(cls):
        if not bench_can_create_database():
            raise unittest.SkipTest("bench role has no CREATEDB")
        cls.fixture = fixture_mod.Fixture(ADMIN).create()
        cls.fixture.canon({"index.md": "# kept\n"})
        cls.fixture.agent(cls.AGENT)
        cls.fixture.agent(cls.OTHER)

    @classmethod
    def tearDownClass(cls):
        cls.fixture.close()

    def setUp(self):
        self.fixture.agent_state(self.AGENT, "spend_clear")
        self.db = self.fixture._db
        self.budgets = storage.of(self.db).budgets

    def kept(self, **options):
        return self.fixture.agent_state(self.AGENT, "reservation_kept", **options)

    def usage(self, account, at):
        return self.budgets.account_usage(account, at=at)[0]

    def rows(self, account=None):
        where, params = ("WHERE billing_account = %s", (account,)) if account else ("", ())
        return self.db.query("SELECT * FROM account_reservations " + where +
                             " ORDER BY id", params)

    def test_a_kept_reservation_counts_in_its_day_only(self):
        account = "kept-account-10104"
        report = self.kept(account=account, usd=2, period="2026-10-24", limit_usd=100)
        self.assertEqual(report["reservation"], {"state": "kept", "usd": 2,
                                                 "period": "2026-10-24"})
        self.assertEqual(report["budget"]["period"], "2026-10-24")
        self.assertEqual(report["budget"]["kept"], 2)
        self.assertEqual(report["budget"]["reserved"], 0)
        self.assertEqual(report["budget"]["usd"], 100)
        before = self.usage(account, "2026-10-24T23:59:59+02:00")
        self.assertEqual(before["kept"], 2)
        self.assertEqual(before["period"], "2026-10-24")
        after = self.usage(account, "2026-10-25T00:00:00+02:00")
        self.assertEqual(after["kept"], 0)
        self.assertEqual(after["period"], "2026-10-25")
        self.assertEqual(after["reserved"], 0)
        row = self.rows(account)[-1]
        self.assertEqual(row["state"], "kept")
        self.assertEqual(row["closed_by"], states_mod.KEPT_BY)
        self.assertGreater(row["closed_at"], row["created_at"])
        # Reversible: spend_clear releases it.
        self.fixture.agent_state(self.AGENT, "spend_clear")
        self.assertEqual(self.rows(account)[-1]["state"], "released")
        self.assertEqual(self.usage(account, "2026-10-24T12:00:00+02:00")["kept"], 0)

    def test_dst_days_have_their_length_and_their_boundary(self):
        for day, nxt, hours, last, first in (
                ("2026-03-29", "2026-03-30", 23,
                 "2026-03-29T23:59:59+02:00", "2026-03-30T00:00:00+02:00"),
                ("2026-10-25", "2026-10-26", 25,
                 "2026-10-25T23:59:59+01:00", "2026-10-26T00:00:00+01:00")):
            with self.subTest(day=day):
                account = "dst-%s-10104" % day
                eve = (datetime.date.fromisoformat(day)
                       - datetime.timedelta(days=1)).isoformat()
                self.kept(account=account, usd=1, period=eve, limit_usd=50)
                report = self.kept(account=account, usd=3, period=day)
                self.assertEqual(report["budget"]["reset_ts"]
                                 - report["budget"]["day_start_ts"], hours * 3600)
                self.assertEqual(report["budget"]["at"][:10], day)
                # The eve's kept is no longer counted on the DST day...
                self.assertEqual(report["budget"]["kept"], 3)
                # ...and the day's kept is counted up to its boundary only.
                self.assertEqual(self.usage(account, last)["kept"], 3)
                following = self.usage(account, first)
                self.assertEqual(following["period"], nxt)
                self.assertEqual(following["kept"], 0)

    def test_at_and_tz_choose_the_day_read(self):
        account = "tz-account-10104"
        report = self.kept(account=account, usd=1.5, period="2026-06-01", tz="UTC",
                           at="2026-06-02T00:00:00+00:00")
        self.assertEqual(report["budget"]["tz"], "UTC")
        self.assertEqual(report["budget"]["period"], "2026-06-02")
        self.assertEqual(report["budget"]["kept"], 0)
        self.assertEqual(report["reservation"]["period"], "2026-06-01")

    def test_bad_options_are_refused_before_any_write(self):
        account = "refused-account-10104"
        before = self.rows()
        for options in ({"period": "2026-13-01"}, {"period": "24/10/2026"},
                        {"period": "2026-10-24T00:00"}, {},
                        {"period": "2026-10-24", "limit_usd": 0},
                        {"period": "2026-10-24", "limit_usd": -1},
                        {"period": "2026-10-24", "usd": "nan"},
                        {"period": "2026-10-24", "usd": float("inf")},
                        {"period": "2026-10-24", "usd": -1},
                        {"period": "2026-10-24", "tz": "Mars/Olympus"},
                        {"period": "2026-10-24", "at": "2026-10-24T12:00"}):
            with self.subTest(options=options):
                with self.assertRaises(fixture_mod.FixtureStateError):
                    self.kept(account=account, **options)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM account_budgets WHERE billing_account = %s",
            (account,))[0]["n"], 0)

    def test_a_used_spend_key_is_refused(self):
        report = self.kept(account="dup-account-10104", period="2026-10-24")
        before = self.rows()
        with self.assertRaises(fixture_mod.FixtureStateError):
            self.kept(account="dup-account-10104", period="2026-10-23",
                      spend_key=report["spend_key"])
        self.assertEqual(self.rows(), before)

    def test_other_agents_and_accounts_are_untouched(self):
        opened = self.fixture.agent_state(self.OTHER, "reservation_open",
                                          account="other-account-10104", usd=1)
        mine = self.fixture.agent_state(self.AGENT, "reservation_open",
                                        account="mine-account-10104", usd=1)
        others = self.db.query("SELECT * FROM account_reservations WHERE agent = %s"
                               " OR billing_account <> %s ORDER BY id",
                               (self.OTHER, "kept-iso-10104"))
        self.kept(account="kept-iso-10104", usd=2, period="2026-10-24")
        self.assertEqual(self.db.query(
            "SELECT * FROM account_reservations WHERE agent = %s"
            " OR billing_account <> %s ORDER BY id", (self.OTHER, "kept-iso-10104")),
            others)
        # The agent's own open reservation stays open: no admission ran.
        self.assertEqual(self.budgets.account_get(mine["spend_key"])["state"], "open")
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM account_reservations WHERE agent = %s"
            " AND state = 'open'", (self.AGENT,))[0]["n"], 1)
        self.fixture.agent_state(self.OTHER, "spend_clear")
        self.assertEqual(self.budgets.account_get(opened["spend_key"])["state"],
                         "released")


if __name__ == "__main__":
    unittest.main()
