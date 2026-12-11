# SPDX-License-Identifier: AGPL-3.0-only
"""#10249 (manaty/ameesh#7345) : lire le montant et le fuseau d'un compte.

`ameesh budget account BILLING_ACCOUNT --json` (`ameesh-account-budget/1`) et
`GET /api/v1/budget/accounts/{account}` publient l'enveloppe quotidienne d'UN
compte de facturation : plafond, fuseau de l'enveloppe, jour calendaire,
règlement, réservations comptées et reste. Un compte sans enveloppe (inconnu
compris) n'est jamais un zéro : `available: false`, une raison fermée et des
montants `null`. La lecture n'ouvre, ne règle et ne libère aucune réservation
et ne nomme aucun `spend_key`.
"""
from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ameesh import account_budget, accounts, serve, storage

from .support import PgTestCase

ACCOUNT = "acct-one"
NO_ENVELOPE = "acct-no-envelope"
UNKNOWN = "acct-unknown"

#: the closed document: exactly these keys, in this order
FIELDS = ("schema", "billing_account", "observed_ts", "available", "reason",
          "usd", "tz", "period", "reset_ts", "settled_usd", "reserved_usd",
          "kept_usd", "remaining_usd")


def midnight_after(day: str, zone_name: str) -> float:
    """The epoch of 00:00 the day after `day` in `zone_name` (DST aware)."""
    zone = ZoneInfo(zone_name)
    start = datetime.fromisoformat(day).replace(tzinfo=zone)
    return (start + timedelta(days=1)).timestamp()


class AccountBudgetReadTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for table in ("account_reservations", "account_budgets", "budget_events",
                      "turn_costs", "spend_pending"):
            self.db.execute("DELETE FROM " + table)
        self.api = storage.of(self.db).budgets
        self._keys = 0

    # -- fixtures ----------------------------------------------------------
    def envelope(self, account=ACCOUNT, usd=12.5, tz="Europe/Paris"):
        self.api.account_put(account, usd, actor="human:t", tz=tz)

    def spend(self, usd, account=ACCOUNT, key=None):
        self._keys += 1
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, model, usd, billing_account,"
            " spend_key, recorded_at) VALUES ('a1', 'deepseek', 'm', %s, %s, %s,"
            " now())", (usd, account, key or "cost-%d" % self._keys))

    def reservation(self, agent, usd, state="open", *, account=ACCOUNT,
                    period=None):
        self._keys += 1
        key = "spend-key-%d" % self._keys
        self.db.execute(
            "INSERT INTO account_reservations (billing_account, agent, usd,"
            " period, state, spend_key, created_at)"
            " VALUES (%s, %s, %s, %s::date, %s, %s, now())",
            (account, agent, usd, period or self.today(account), state, key))
        return key

    def today(self, account=ACCOUNT):
        tz = self.db.query(
            "SELECT tz FROM account_budgets WHERE billing_account = %s",
            (account,))
        zone = tz[0]["tz"] if tz else "Europe/Paris"
        return self.db.query(
            "SELECT (now() at time zone %s)::date::text AS day", (zone,))[0]["day"]

    def document(self, account=ACCOUNT, **kwargs):
        return account_budget.read(self.db, account, **kwargs)

    # -- the readable envelope --------------------------------------------
    def test_envelope_carries_amount_zone_day_and_remaining(self):
        self.envelope()
        self.spend(3.0)
        self.reservation("a1", 2.0, "open")
        self.reservation("a2", 1.0, "kept")
        day = self.today()

        document = self.document()
        self.assertEqual(tuple(document), FIELDS)
        self.assertEqual(document["schema"], "ameesh-account-budget/1")
        self.assertEqual(document["billing_account"], ACCOUNT)
        self.assertTrue(document["available"])
        self.assertIsNone(document["reason"])
        self.assertAlmostEqual(document["usd"], 12.5)
        self.assertEqual(document["tz"], "Europe/Paris")
        self.assertEqual(document["period"], day)
        self.assertAlmostEqual(document["reset_ts"],
                               midnight_after(day, "Europe/Paris"), places=3)
        self.assertAlmostEqual(document["settled_usd"], 3.0)
        self.assertAlmostEqual(document["reserved_usd"], 2.0)
        self.assertAlmostEqual(document["kept_usd"], 1.0)
        self.assertAlmostEqual(document["remaining_usd"], 6.5)
        self.assertGreater(document["observed_ts"], 0)
        self.assertLess(abs(document["observed_ts"] - time.time()), 30)

    def test_the_public_read_equals_account_budget_usage(self):
        self.envelope()
        self.spend(4.25)
        self.reservation("a1", 2.5, "open")
        self.reservation("a2", 0.75, "kept")
        document = self.document()
        row = {item["billing_account"]: item
               for item in account_budget.usage(self.db)}[ACCOUNT]
        self.assertEqual((document["usd"], document["tz"], document["period"],
                          document["reset_ts"]),
                         (row["usd"], row["tz"], row["period"], row["reset_ts"]))
        for key in ("settled", "reserved", "kept", "remaining"):
            self.assertAlmostEqual(document[key + "_usd"] if key != "remaining"
                                   else document["remaining_usd"], row[key])

    def test_an_unknown_or_envelope_less_account_is_never_zero(self):
        # A reservation exists but its account has no envelope: the read says
        # no envelope, not a zero envelope, and the reservation is not touched.
        key = self.reservation("a1", 2.0, account=NO_ENVELOPE)
        for account in (UNKNOWN, NO_ENVELOPE):
            with self.subTest(account=account):
                document = self.document(account)
                self.assertEqual(tuple(document), FIELDS)
                self.assertEqual(document["billing_account"], account)
                self.assertFalse(document["available"])
                self.assertEqual(document["reason"], "no_envelope")
                for field in ("usd", "tz", "period", "reset_ts", "settled_usd",
                              "reserved_usd", "kept_usd", "remaining_usd"):
                    self.assertIsNone(document[field], field)
        state = self.db.query(
            "SELECT state FROM account_reservations WHERE spend_key = %s",
            (key,))[0]["state"]
        self.assertEqual(state, "open")

    def test_an_unreadable_row_is_a_closed_invalid_envelope(self):
        self.envelope()
        # A non-finite amount can reach the column (float8 accepts NaN); the
        # public read must refuse it rather than publish NaN.
        self.db.execute(
            "UPDATE account_budgets SET usd_per_day = 'NaN'"
            " WHERE billing_account = %s", (ACCOUNT,))
        document = self.document()
        self.assertEqual(tuple(document), FIELDS)
        self.assertFalse(document["available"])
        self.assertEqual(document["reason"], "invalid_envelope")
        self.assertIsNone(document["usd"])
        self.assertIsNone(document["remaining_usd"])

    def test_the_zone_is_the_envelopes_never_the_hosts(self):
        zone = "Pacific/Kiritimati"       # UTC+14, no DST
        self.envelope(tz=zone)
        document = self.document()
        local = datetime.now(ZoneInfo(zone))
        self.assertEqual(document["tz"], zone)
        self.assertEqual(document["period"], local.date().isoformat())
        self.assertAlmostEqual(document["reset_ts"],
                               midnight_after(document["period"], zone), places=3)

    def test_an_envelope_without_reservation_is_a_real_zero(self):
        # No reservation at all: the signed zero comes from a readable
        # envelope, and no reservation list is exposed by this read.
        self.envelope(usd=10.0)
        document = self.document()
        self.assertTrue(document["available"])
        self.assertIsNone(document["reason"])
        self.assertAlmostEqual(document["settled_usd"], 0.0)
        self.assertAlmostEqual(document["reserved_usd"], 0.0)
        self.assertAlmostEqual(document["kept_usd"], 0.0)
        self.assertAlmostEqual(document["remaining_usd"], 10.0)
        self.assertNotIn("reservations", document)
        self.assertNotIn("open", document)

    def test_a_dst_day_keeps_the_envelopes_own_bounds(self):
        zone = "America/New_York"
        self.envelope(tz=zone)
        for at, hours in (("2026-03-08T12:00:00-04:00", 23),
                          ("2026-11-01T12:00:00-05:00", 25)):
            with self.subTest(at=at):
                document = self.document(at=at)
                self.assertEqual(document["period"], at[:10])
                self.assertAlmostEqual(document["observed_ts"],
                                       datetime.fromisoformat(at).timestamp(),
                                       places=3)
                start = datetime.fromisoformat(at[:10]).replace(
                    tzinfo=ZoneInfo(zone)).timestamp()
                self.assertAlmostEqual(document["reset_ts"] - start,
                                       hours * 3600, places=3)

    def test_the_read_neither_opens_settles_nor_releases(self):
        self.envelope()
        self.reservation("a1", 2.0, "open")
        self.reservation("a2", 1.0, "kept")
        before = self.db.query(
            "SELECT id, state, closed_at FROM account_reservations ORDER BY id")
        events = self.db.query("SELECT count(*)::int AS n FROM budget_events")[0]["n"]
        self.document()
        after = self.db.query(
            "SELECT id, state, closed_at FROM account_reservations ORDER BY id")
        self.assertEqual(before, after)
        self.assertEqual(
            self.db.query("SELECT count(*)::int AS n FROM budget_events")[0]["n"],
            events)

    def test_no_spend_key_or_secret_is_selected(self):
        self.envelope()
        secret = self.reservation("a1", 2.0, "open")
        document = self.document()
        text = json.dumps(document)
        self.assertNotIn("spend_key", document)
        self.assertNotIn(secret, text)
        self.assertNotIn("password", text.lower())
        self.assertNotIn("dsn", text.lower())

    # -- the surfaces ------------------------------------------------------
    def test_cli_and_http_are_one_document(self):
        self.envelope()
        self.spend(1.5)
        ctx = serve.Context(cfg=self.cfg, human="human:owner")
        served = serve._account_budget(ctx, self.db, {"account": ACCOUNT}, {})
        out = self.mesh("budget", "account", ACCOUNT, "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        cli = json.loads(out.stdout)
        self.assertEqual(cli["schema"], served["schema"])
        for field in FIELDS:
            if field == "observed_ts":     # two instants, both valid
                continue
            self.assertEqual(cli[field], served[field], field)

        text = self.mesh("budget", "account", ACCOUNT)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn(ACCOUNT, text.stdout)
        self.assertIn("per calendar day", text.stdout)
        self.assertIn("Europe/Paris", text.stdout)

        bad = self.mesh("budget", "account", "NOT-A-BILLING-ACCOUNT")
        self.assertEqual(bad.returncode, 2)
        with self.assertRaises(serve.ApiError) as caught:
            serve.match("/api/v1/budget/accounts/NOT-A-BILLING-ACCOUNT")
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (400, "bad_path"))
        route, params = serve.match("/api/v1/budget/accounts/" + ACCOUNT)
        self.assertEqual(route.schema, "ameesh-account-budget/1")
        self.assertEqual(params, {"account": ACCOUNT})

    def test_route_is_documented_with_the_closed_shape(self):
        document = serve.openapi()
        operation = document["paths"]["/api/v1/budget/accounts/{account}"]["get"]
        self.assertEqual(
            operation["responses"]["200"]["content"]["application/json"]
            ["schema"]["$ref"].rsplit("/", 1)[1], "ameesh-account-budget-1")
        params = {param["name"]: param for param in operation["parameters"]}
        self.assertEqual(set(params), {"account"})
        self.assertEqual(params["account"]["in"], "path")
        self.assertTrue(params["account"]["required"])
        self.assertEqual(params["account"]["schema"]["pattern"],
                         accounts.BILLING_RE.pattern)
        schema = document["components"]["schemas"]["ameesh-account-budget-1"]
        self.assertEqual(schema["required"], list(FIELDS))
        self.assertEqual(schema["properties"]["reason"]["enum"],
                         list(account_budget.ACCOUNT_REASONS) + [None])


class DocumentValidationTest(unittest.TestCase):
    """Closed reasons and null amounts, without a database."""

    def raw(self, **values):
        row = {"usd": 10.0, "tz": "Europe/Paris", "period": "2026-12-11",
               "reset_ts": 1797022800.0, "settled": 1.0, "reserved": 2.0,
               "kept": 0.5}
        row.update(values)
        return row

    def test_a_readable_row_is_rounded_and_remaining_is_never_negative(self):
        document = account_budget._envelope(
            ACCOUNT, self.raw(settled=20.0), observed_ts=1.0)
        self.assertTrue(document["available"])
        self.assertIsNone(document["reason"])
        self.assertEqual(document["remaining_usd"], 0.0)
        self.assertEqual(document["observed_ts"], 1.0)

    def test_an_unrenderable_row_is_refused_not_zeroed(self):
        invalid = (
            self.raw(usd=float("nan")),
            self.raw(usd=0.0),
            self.raw(settled=float("inf")),
            self.raw(reserved=-1.0),
            self.raw(kept=None),
            self.raw(reset_ts=None),
            self.raw(tz=""),
            self.raw(period=""),
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                self.assertIsNone(
                    account_budget._envelope(ACCOUNT, raw, observed_ts=1.0))


if __name__ == "__main__":
    unittest.main()
