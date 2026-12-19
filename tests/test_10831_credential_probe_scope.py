# SPDX-License-Identifier: AGPL-3.0-only
"""#10831 — `credential_probe_stale` false positive on pc-smichea.

The sentinel probes claude/codex per profile and gh/scw/gcloud only when the
tool is configured and its binary present; a row of a harness/profile it does
not probe on a host must not age into a stopped-probe alert. `probe_skipped`
(migration 0670) marks those rows; a verdict or a heartbeat clears it. The
alert is keyed per (host, harness, account), the storage key, so one fresh
profile no longer vouches for another.
"""
from __future__ import annotations

import datetime
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, migrations, sentinel
from ameesh.storage.postgres.credentials import Credentials

from . import support  # noqa: F401 — isole l'environnement agent de l'hôte
from .support import PgTestCase

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0
LIMIT = sentinel.PERIOD_S * sentinel.PROBE_SILENCE_PERIODS


def _db_time(offset: float) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(time.time() + offset,
                                        datetime.timezone.utc)


class ProbeSkippedSchemaTest(unittest.TestCase):
    def test_the_migration_is_additive_and_the_supervisor_reads_the_column(self):
        migration = next(m for m in migrations.discover() if m.version == 670)
        self.assertEqual(migrations.non_additive(migration), [])
        text = Path(migration.path).read_text(encoding="utf-8").lower()
        self.assertIn("add column if not exists probe_skipped", text)
        self.assertIn("boolean not null default false", text)
        self.assertIn("-- ameesh: trigger compatible with previous code", text)
        self.assertIn("create trigger credential_health_probe_skipped", text)
        self.assertIn("new.probe_skipped := false", text)
        role = (ROOT / "deploy/sql/role-superviseur.sql").read_text(encoding="utf-8")
        start = role.index("('credential_health', ARRAY[")
        block = role[start:role.index("]),", start)]
        self.assertIn("'probe_skipped'", block)


class ProbeSkippedStorageTest(unittest.TestCase):
    def test_listing_reads_probe_skipped(self):
        db = mock.Mock()
        db.query.return_value = []
        Credentials(db).listing("h1")
        sql = db.query.call_args[0][0]
        self.assertIn("failures, probe_skipped", sql)

    def test_sentinel_report_clears_the_skip_other_sources_preserve_it(self):
        db = mock.Mock()
        db.query.return_value = [{"state": "healthy", "previous": None}]
        Credentials(db).report("h1", "gh", "", "healthy", source="sentinel",
                               expect_failures=0)
        sql = " ".join(db.query.call_args[0][0].split())
        self.assertIn(", false)", sql)  # inserted rows start unmarked
        self.assertIn("probe_skipped = case when excluded.source = 'sentinel'"
                      " then false else credential_health.probe_skipped end", sql)

    def test_a_skipped_sentinel_report_still_clears_the_skip(self):
        db = mock.Mock()
        db.query.side_effect = [[], [{"account": "a"}]]
        out = Credentials(db).report("h1", "claude", "a", "healthy",
                                     source="sentinel", expect_failures=1)
        self.assertTrue(out["skipped"])
        sql = db.query.call_args[0][0]
        self.assertIn("probe_skipped = false", sql)

    def test_touch_and_probe_streak_clear_the_skip(self):
        db = mock.Mock()
        db.query.return_value = [{"account": "a"}]
        Credentials(db).touch("h1", "claude", "a")
        self.assertIn("probe_skipped = false", db.query.call_args[0][0])
        db = mock.Mock()
        db.query.return_value = [{"healthy_streak": 1}]
        Credentials(db).probe_streak("h1", "gh", "", healthy=True, interval=900)
        self.assertIn("probe_skipped = false", db.query.call_args[0][0])

    def test_mark_probe_skipped_targets_one_profile(self):
        db = mock.Mock()
        db.query.return_value = [{"account": ""}]
        self.assertTrue(Credentials(db).mark_probe_skipped("h1", "gh", ""))
        sql, params = db.query.call_args[0]
        self.assertIn("update credential_health set probe_skipped = true", sql)
        self.assertIn("host = %s and harness = %s and account = %s", sql)
        self.assertEqual(params, ("h1", "gh", ""))
        db.query.return_value = []
        self.assertFalse(Credentials(db).mark_probe_skipped("h1", "gh", ""))


class SentinelMarksUnprobedRowsTest(unittest.TestCase):
    def _check(self, rows, verdicts, *, dry_run=False, probes=None):
        cfg = SimpleNamespace(
            host="pc-smichea", accounts={},
            credential_sentinel={} if probes is None else {"probes": probes})
        creds = mock.Mock()
        creds.health.return_value = {}
        creds.listing.return_value = rows
        creds.report.return_value = {"state": "healthy", "previous": None}
        with mock.patch.object(sentinel, "probe_all", return_value=verdicts), \
                mock.patch("ameesh.storage.of",
                           return_value=SimpleNamespace(credentials=creds)):
            sentinel.check(cfg, object(), now=NOW, dry_run=dry_run)
        return creds

    def _row(self, harness, account, **kw):
        row = {"host": "pc-smichea", "harness": harness, "account": account,
               "state": "unknown", "reason": "", "source": "sentinel",
               "checked_ts": NOW - 28 * 86400, "probed_ts": None,
               "probe_missing_ts": NOW - 28 * 86400,
               "failing_since_ts": None, "expires_ts": None,
               "probe_skipped": False}
        row.update(kw)
        return row

    def test_pc_smichea_old_unprobed_tools_are_marked_skipped(self):
        rows = [
            self._row("claude", ""),  # obsolete default profile
            self._row("claude", "secondaire", state="healthy",
                      checked_ts=NOW - 60, probed_ts=NOW - 60,
                      probe_missing_ts=None),
            self._row("codex", "primaire", state="healthy",
                      checked_ts=NOW - 60, probed_ts=NOW - 60,
                      probe_missing_ts=None),
            self._row("gh", ""),
            self._row("scw", ""),
            self._row("gcloud", ""),
        ]
        verdicts = [
            sentinel.Verdict("claude", "secondaire", "healthy", "ok"),
            sentinel.Verdict("codex", "primaire", "healthy", "ok"),
        ]
        creds = self._check(rows, verdicts)
        creds.health.assert_any_call("pc-smichea", "claude")
        creds.listing.assert_called_once_with("pc-smichea")
        marked = sorted(call.args[1:] for call in
                        creds.mark_probe_skipped.call_args_list)
        self.assertEqual(marked, [("claude", ""), ("gcloud", ""), ("gh", ""),
                                  ("scw", "")])
        # Apply the marks: the stale rows no longer raise the alert.
        by_key = {(r["harness"], r["account"]): r for r in rows}
        for harness, account in marked:
            by_key[(harness, account)]["probe_skipped"] = True
        alert_creds = mock.Mock()
        alert_creds.listing.return_value = rows
        alert_creds.probe_transition.return_value = None
        store = SimpleNamespace(credentials=alert_creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            self.assertEqual(
                exploitation._credential_probe_alerts(object(), NOW), [])

    def test_probed_profiles_are_never_marked(self):
        rows = [self._row("claude", "secondaire", state="healthy")]
        creds = self._check(rows, [sentinel.Verdict("claude", "secondaire",
                                                    "healthy", "ok")])
        creds.mark_probe_skipped.assert_not_called()

    def test_dry_run_neither_reads_nor_marks(self):
        rows = [self._row("gh", "")]
        creds = self._check(rows, [], dry_run=True)
        creds.listing.assert_not_called()
        creds.mark_probe_skipped.assert_not_called()

    def test_a_non_list_listing_does_not_break_the_probe(self):
        creds = self._check(mock.Mock(), [])
        creds.mark_probe_skipped.assert_not_called()

    def test_a_harness_outside_probes_is_marked(self):
        rows = [self._row("gh", ""), self._row("claude", "", state="healthy")]
        creds = self._check(
            rows,
            [sentinel.Verdict("claude", "", "healthy", "ok")],
            probes=["claude"])
        creds.mark_probe_skipped.assert_called_once_with(
            "pc-smichea", "gh", "")


class AlertScopeTest(unittest.TestCase):
    def _alerts(self, rows, now=NOW):
        creds = mock.Mock()
        creds.listing.return_value = rows
        creds.probe_transition.return_value = None
        store = SimpleNamespace(credentials=creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            return exploitation._credential_probe_alerts(object(), now)

    def _row(self, harness, account, **kw):
        stale = NOW - LIMIT - 5
        row = {"host": "h1", "harness": harness, "account": account,
               "state": "healthy", "reason": "", "source": "sentinel",
               "checked_ts": stale, "probed_ts": stale,
               "probe_missing_ts": None, "failing_since_ts": None,
               "expires_ts": None, "probe_skipped": False}
        row.update(kw)
        return row

    def test_the_alert_key_carries_the_account(self):
        [alert] = self._alerts([self._row("claude", "a")])
        self.assertEqual(alert["account"], "a")
        self.assertEqual(exploitation.alert_key(alert),
                         ("credential_probe_stale", "h1", "claude", "a"))
        [other] = self._alerts([self._row("claude", "")])
        self.assertEqual(other["account"], "")
        self.assertEqual(exploitation.alert_key(other),
                         ("credential_probe_stale", "h1", "claude", ""))
        self.assertNotIn("claude/", other["detail"])
        self.assertIn("credential probe claude on h1", other["detail"])

    def test_skipped_rows_do_not_alert_and_non_skipped_do(self):
        self.assertEqual(self._alerts([self._row("gh", "", probe_skipped=True)]), [])
        [alert] = self._alerts([self._row("gh", "")])
        self.assertEqual(alert["harness"], "gh")


class CredentialAlertsSkipProbeSkippedTest(unittest.TestCase):
    def _rows(self, **kw):
        row = {"host": "h1", "harness": "gh", "account": "", "state": "healthy",
               "reason": "ok", "source": "sentinel", "checked_ts": NOW - 60,
               "probed_ts": NOW - 60, "probe_missing_ts": None,
               "failing_since_ts": None, "expires_ts": NOW + 60,
               "last_failure_ts": None, "probe_skipped": True}
        row.update(kw)
        return [row]

    def _alerts(self, rows):
        creds = mock.Mock()
        creds.listing.return_value = rows
        store = SimpleNamespace(credentials=creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            return exploitation._credentials(object(), NOW)

    def test_a_skipped_healthy_row_does_not_alert_for_expiry(self):
        self.assertEqual(self._alerts(self._rows()), [])
        # Unskipped, the same forecast expiry alerts.
        [alert] = self._alerts(self._rows(probe_skipped=False))
        self.assertEqual(alert["type"], "credential_expiring")

    def test_a_skipped_failing_row_still_names_the_failure(self):
        [alert] = self._alerts(self._rows(state="failing",
                                          failing_since_ts=NOW - 600))
        self.assertEqual(alert["type"], "credential_failing")
        self.assertEqual(alert["account"], "")


class ProbeSkippedPgTest(PgTestCase):
    HOST = "h10831"
    HARNESS = "gh"
    ACCOUNT = ""

    def setUp(self):
        super().setUp()
        self.db.execute("delete from credential_health where host = %s",
                        (self.HOST,))
        self.creds = Credentials(self.db)

    def _row(self):
        return self.db.query(
            "select probe_skipped from credential_health"
            " where host = %s and harness = %s and account = %s",
            (self.HOST, self.HARNESS, self.ACCOUNT))[0]

    def _epoch(self, value):
        return self.db.query(
            "select extract(epoch from (%s::timestamptz))::float8 as ts",
            (value,))[0]["ts"]

    def _probe_alerts(self, now):
        store = SimpleNamespace(credentials=self.creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            return [a for a in exploitation._credential_probe_alerts(object(), now)
                    if a.get("host") == self.HOST]

    def _credential_alerts(self, now):
        store = SimpleNamespace(credentials=self.creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            return [a for a in exploitation._credentials(object(), now)
                    if a.get("host") == self.HOST]

    def test_marks_cleared_by_sentinel_report_heartbeat_and_streak(self):
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "healthy",
                          source="turn", expect_failures=0)
        self.assertFalse(self._row()["probe_skipped"])
        self.assertTrue(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))
        self.assertTrue(self._row()["probe_skipped"])
        self.assertFalse(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))  # already marked
        # A turn report preserves the mark.
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "healthy",
                          source="turn", expect_failures=0)
        self.assertTrue(self._row()["probe_skipped"])
        # A sentinel verdict clears it.
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "healthy",
                          source="sentinel", expect_failures=0)
        self.assertFalse(self._row()["probe_skipped"])
        # Marked again, a failed row keeps the mark through a turn write, then
        # `touch` and `probe_streak` clear it.
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "failing",
                          reason="refused; fix: gh auth login -h github.com",
                          source="turn", expect_failures=0,
                          fingerprint="fp")
        self.creds.mark_probe_skipped(self.HOST, self.HARNESS, self.ACCOUNT)
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "failing",
                          reason="refused; fix: gh auth login -h github.com",
                          source="turn", expect_failures=1, fingerprint="fp")
        self.assertTrue(self._row()["probe_skipped"])
        self.assertTrue(self.creds.touch(self.HOST, self.HARNESS,
                                         self.ACCOUNT, expect_failures=2))
        self.assertFalse(self._row()["probe_skipped"])
        self.creds.mark_probe_skipped(self.HOST, self.HARNESS, self.ACCOUNT)
        self.assertIsNotNone(self.creds.probe_streak(
            self.HOST, self.HARNESS, self.ACCOUNT, healthy=True,
            interval=900, expect_failures=2))
        self.assertFalse(self._row()["probe_skipped"])

    def test_an_n1_write_without_probe_skipped_stays_readable_and_alerts(self):
        # Compatibilité N-1 (#5690) : le SQL d'écriture de la version N-1 ne
        # nomme pas `probe_skipped` ; la colonne prend son défaut (false) et
        # le nouveau lecteur l'alerte comme avant, puis la marque l'éteint.
        old = _db_time(-2 * 3600)
        old_ts = self.db.query(
            "select extract(epoch from (%s::timestamptz))::float8 as ts",
            (old,))[0]["ts"]
        self.previous_insert(
            "credential_health",
            {"host": self.HOST, "harness": self.HARNESS, "account": self.ACCOUNT,
             "state": "healthy", "reason": "", "source": "sentinel",
             "checked_at": old, "probed_at": old, "probe_missing_since": old},
            added=("probe_skipped",))
        row = self._row()
        self.assertFalse(row["probe_skipped"])
        store = SimpleNamespace(credentials=self.creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            [alert] = [a for a in exploitation._credential_probe_alerts(
                object(), old_ts + LIMIT + 5) if a.get("host") == self.HOST]
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertAlmostEqual(alert["since"], old_ts, delta=2)
        self.assertTrue(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            self.assertEqual(
                [a for a in exploitation._credential_probe_alerts(
                    object(), old_ts + LIMIT + 5) if a.get("host") == self.HOST],
                [])

    def test_an_n1_probe_update_clears_the_skip_then_a_stopped_probe_alerts(self):
        # #10831 B (mty-amh-impl-11) : la compatibilité N-1 ne couvre pas que
        # l'INSERT. Une ligne marquée probe_skipped=true est reprise par une
        # ancienne sonde dont l'UPDATE ne nomme pas la colonne : le trigger
        # remet la marque à false. La ligne redevient lisible, et l'arrêt de
        # la sonde rallume credential_probe_stale comme l'alerte d'expiration.
        old = _db_time(-2 * 3600)
        old_ts = self._epoch(old)
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "healthy",
                          source="sentinel", expect_failures=0)
        self.db.execute(
            "update credential_health set checked_at = %s, probed_at = %s,"
            " expires_at = %s where host = %s and harness = %s and account = %s",
            (old, old, _db_time(-3600), self.HOST, self.HARNESS, self.ACCOUNT))
        self.assertTrue(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))
        self.assertTrue(self._row()["probe_skipped"])
        # Marked skipped: neither the stale guard nor the expiry alert reads it.
        self.assertEqual(self._probe_alerts(old_ts + LIMIT + 5), [])
        self.assertEqual(self._credential_alerts(old_ts + 10), [])
        # An N-1 sentinel report updates the row without naming probe_skipped.
        fresh = _db_time(-60)
        fresh_ts = self._epoch(fresh)
        self.previous_update(
            "credential_health",
            {"state": "healthy", "reason": "ok", "source": "sentinel",
             "checked_at": fresh, "probed_at": fresh,
             "expires_at": _db_time(3600)},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=("probe_skipped",))
        self.assertFalse(self._row()["probe_skipped"])
        [expiring] = self._credential_alerts(fresh_ts + 10)
        self.assertEqual(expiring["type"], "credential_expiring")
        # The opened probe then stops: the new reader sees the stale date.
        [stale] = self._probe_alerts(fresh_ts + LIMIT + 5)
        self.assertEqual(stale["type"], "credential_probe_stale")
        self.assertAlmostEqual(stale["since"], fresh_ts, delta=2)

    def test_an_n1_turn_write_keeps_the_skip_mark(self):
        # An N-1 `turn` write advances checked_at but is not a probe; the
        # trigger must leave the mark so an unprobed tool stays silent.
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "healthy",
                          source="sentinel", expect_failures=0)
        self.assertTrue(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))
        self.previous_update(
            "credential_health",
            {"state": "failing", "reason": "auth", "source": "turn",
             "checked_at": _db_time(-30)},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=("probe_skipped",))
        self.assertTrue(self._row()["probe_skipped"])

    def test_an_n1_touch_on_a_failing_row_clears_the_skip_mark(self):
        self.creds.report(self.HOST, self.HARNESS, self.ACCOUNT, "failing",
                          reason="refused", source="sentinel",
                          fingerprint="fp", expect_failures=0)
        self.assertTrue(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))
        fresh = _db_time(-30)
        self.previous_update(
            "credential_health",
            {"checked_at": fresh, "probed_at": fresh},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=("probe_skipped",))
        self.assertFalse(self._row()["probe_skipped"])

    def test_an_n1_failing_report_without_a_probe_date_clears_the_mark(self):
        # Older N-1 failing report: source=sentinel, checked_at advances, no
        # probe date of its own. The 0604 trigger keeps probed_at null, so
        # only the sentinel report branch can clear the mark.
        old = _db_time(-2 * 3600)
        self.previous_insert(
            "credential_health",
            {"host": self.HOST, "harness": self.HARNESS, "account": self.ACCOUNT,
             "state": "failing", "reason": "auth", "source": "sentinel",
             "checked_at": old},
            added=("probe_skipped",))
        self.assertTrue(self.creds.mark_probe_skipped(
            self.HOST, self.HARNESS, self.ACCOUNT))
        self.previous_update(
            "credential_health",
            {"state": "failing", "reason": "still failing", "source": "sentinel",
             "checked_at": _db_time(-30)},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=("probe_skipped",))
        self.assertFalse(self._row()["probe_skipped"])

    def test_the_alert_ignores_a_stale_skipped_row(self):
        self.db.execute(
            "insert into credential_health"
            " (host, harness, account, state, reason, source, checked_at,"
            "  probed_at, probe_missing_since, probe_skipped)"
            " values (%s, %s, %s, 'healthy', '', 'sentinel', now() - interval"
            " '2 days', now() - interval '2 days', now() - interval '2 days', true)",
            (self.HOST, self.HARNESS, self.ACCOUNT))
        store = SimpleNamespace(credentials=self.creds)
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            self.assertEqual(
                exploitation._credential_probe_alerts(object(), 1_800_000_000.0 + 90 * 86400), [])
        self.db.execute("update credential_health set probe_skipped = false"
                        " where host = %s and harness = %s and account = %s",
                        (self.HOST, self.HARNESS, self.ACCOUNT))
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            alerts = exploitation._credential_probe_alerts(object(), time.time())
        [alert] = [a for a in alerts if a.get("host") == self.HOST]
        self.assertEqual(alert["type"], "credential_probe_stale")


if __name__ == "__main__":
    unittest.main()
