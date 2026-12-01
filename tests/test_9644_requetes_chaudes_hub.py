# SPDX-License-Identifier: AGPL-3.0-only
"""#9644 — les requêtes chaudes du hub lisent leur index.

* `host_resource_daily` n'est recalculé qu'une fois par période de dix
  minutes, et la purge des journées n'a lieu qu'à la création d'une journée ;
* les index partiels de `work_items` (lots ouverts, lots assignés ouverts),
  des jalons `merged`, des notes hold et des séries de soldes sont migrés et
  le planificateur peut les choisir ;
* la lecture groupée des notes hold ne manque aucune retenue, y compris
  précédée d'un blanc Unicode absent de `[[:space:]]` (NBSP) ;
* `balances` rend une seule série pour `account` NULL et '', et
  `recent_balance` reconnaît le compte par défaut.
"""
from __future__ import annotations

import json
import unittest
from datetime import date, timedelta
from unittest import mock

from ameesh import db as db_mod
from ameesh import storage
from ameesh.planned_waits import HOLD_NOTE_PATTERNS
from ameesh.storage.postgres import sizing_history

from .support import PgTestCase


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


INDEXES = ("work_items_open_idx",
           "work_item_milestones_merged_at_idx", "provider_balances_series_idx",
           "provider_balances_account_time_idx", "work_item_events_hold_idx")


class SizingPeriodTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM host_resources")
        self.db.execute("DELETE FROM host_resource_daily")

    def _reading(self, cpu):
        self.db.execute(
            "INSERT INTO host_resources(host, sampled_at, app_cpu,"
            " mem_total_bytes, mem_available_bytes)"
            " VALUES ('h', now(), %s, 1000, 400)", (cpu,))
        return self.db.query(
            "SELECT (now() AT TIME ZONE 'UTC')::date::text AS day")[0]["day"]

    def test_aggregate_is_recomputed_at_most_once_per_period(self):
        day = self._reading(1)
        self.assertTrue(sizing_history.refresh_host(self.db, "h", day))
        first = self.db.query(
            "SELECT host_metrics, refreshed_at FROM host_resource_daily")[0]
        self.assertEqual(decoded(first["host_metrics"])["samples"], 1)
        # Un deuxième relevé dans la période ne refait pas la passe complète.
        self._reading(2)
        self.assertFalse(sizing_history.refresh_host(self.db, "h", day))
        same = self.db.query(
            "SELECT host_metrics, refreshed_at FROM host_resource_daily")[0]
        self.assertEqual(same["refreshed_at"], first["refreshed_at"])
        self.assertEqual(decoded(same["host_metrics"])["samples"], 1)
        # Passé la période, l'agrégat est repris (et ne crée pas de ligne).
        self.db.execute("UPDATE host_resource_daily"
                        " SET refreshed_at = now() - interval '11 minutes'")
        self.assertFalse(sizing_history.refresh_host(self.db, "h", day))
        fresh = self.db.query(
            "SELECT host_metrics FROM host_resource_daily")[0]
        self.assertEqual(decoded(fresh["host_metrics"])["samples"], 2)

    def _reading_at(self, day, hhmm, cpu):
        self.db.execute(
            "INSERT INTO host_resources(host, sampled_at, app_cpu,"
            " mem_total_bytes, mem_available_bytes)"
            " VALUES ('h', (%s::date + %s::time) AT TIME ZONE 'UTC', %s, 1000, 400)",
            (day.isoformat(), hhmm, cpu))

    def _today(self):
        value = self.db.query(
            "SELECT (now() AT TIME ZONE 'UTC')::date AS d")[0]["d"]
        return date.fromisoformat(str(value))

    def _day_metrics(self, day):
        return decoded(self.db.query(
            "SELECT host_metrics FROM host_resource_daily"
            " WHERE host = 'h' AND day = %s::date", (day.isoformat(),))[0]["host_metrics"])

    def test_previous_day_is_finalized_when_the_next_day_starts(self):
        today = self._today()
        yesterday = today - timedelta(days=1)
        self._reading_at(yesterday, "23:40", 1)
        self.assertTrue(sizing_history._refresh_day(
            self.db, "h", yesterday.isoformat()))
        # L'agrégat est resté au dernier calcul de 23:45 : le pic de 23:59
        # n'y est pas, et aucun relevé de la veille ne viendra plus.
        self.db.execute("UPDATE host_resource_daily"
                        " SET refreshed_at = %s::date + time '23:45'",
                        (yesterday.isoformat(),))
        self._reading_at(yesterday, "23:59", 9)
        self._reading_at(today, "00:05", 2)
        self.assertTrue(sizing_history.refresh_host(
            self.db, "h", today.isoformat()))
        old = self._day_metrics(yesterday)
        self.assertEqual(old["samples"], 2)
        self.assertEqual(old["app_cpu_max"], 9)
        self.assertEqual(self._day_metrics(today)["samples"], 1)

    def test_resume_after_days_finalizes_the_last_active_day(self):
        today = self._today()
        last = today - timedelta(days=3)
        self._reading_at(last, "10:00", 1)
        self.assertTrue(sizing_history._refresh_day(
            self.db, "h", last.isoformat()))
        self.db.execute("UPDATE host_resource_daily"
                        " SET refreshed_at = %s::date + time '10:05'",
                        (last.isoformat(),))
        self._reading_at(last, "23:00", 7)
        self._reading_at(today, "09:00", 2)
        self.assertTrue(sizing_history.refresh_host(
            self.db, "h", today.isoformat()))
        old = self._day_metrics(last)
        self.assertEqual(old["samples"], 2)
        self.assertEqual(old["app_cpu_max"], 7)
        self.assertEqual(self._day_metrics(today)["samples"], 1)

    def test_a_past_day_is_refreshed_for_a_late_reading(self):
        today = self._today()
        day = today - timedelta(days=1)
        self._reading_at(day, "12:00", 1)
        self.assertTrue(sizing_history._refresh_day(self.db, "h", day.isoformat()))
        self._reading_at(day, "12:30", 5)   # relevé antidaté
        self.assertFalse(sizing_history.refresh_host(self.db, "h", day.isoformat()))
        metrics = self._day_metrics(day)
        self.assertEqual(metrics["samples"], 2)
        self.assertEqual(metrics["app_cpu_max"], 5)

    def test_a_purged_day_keeps_its_aggregate(self):
        today = self._today()
        day = today - timedelta(days=8)
        self.db.execute(
            "INSERT INTO host_resource_daily(host, day, host_metrics)"
            " VALUES ('h', %s::date, '{\"samples\": 5}')", (day.isoformat(),))
        self.db.execute("UPDATE host_resource_daily SET refreshed_at ="
                        " %s::date + time '12:00'", (day.isoformat(),))
        # Plus aucun relevé brut pour cette journée (purge à sept jours) ;
        # un autre relevé, plus récent, ne doit pas écraser l'agrégat.
        self._reading_at(today, "09:00", 2)
        self.assertTrue(sizing_history.refresh_host(
            self.db, "h", today.isoformat()))
        self.assertEqual(self._day_metrics(day)["samples"], 5)
        self.assertFalse(sizing_history._refresh_day(
            self.db, "h", day.isoformat()))
        self.assertEqual(self._day_metrics(day)["samples"], 5)

    def test_a_partially_purged_day_keeps_its_aggregate(self):
        today = self._today()
        # Journée hors de la fenêtre de sept jours : la purge étant glissante,
        # il n'en reste qu'un reliquat de fin de journée (le cas D+7 après
        # minuit est la même branche). Recalculer écraserait l'agrégat complet.
        day = today - timedelta(days=8)
        self.db.execute(
            "INSERT INTO host_resource_daily(host, day, host_metrics)"
            " VALUES ('h', %s::date,"
            " '{\"samples\": 4, \"app_cpu_max\": 9}')", (day.isoformat(),))
        self.db.execute("UPDATE host_resource_daily SET refreshed_at ="
                        " %s::date + time '23:00'", (day.isoformat(),))
        self._reading_at(day, "23:30", 2)   # seul reliquat de la journée
        self._reading_at(today, "09:00", 1)
        self.assertTrue(sizing_history.refresh_host(
            self.db, "h", today.isoformat()))
        metrics = self._day_metrics(day)
        self.assertEqual(metrics["samples"], 4)
        self.assertEqual(metrics["app_cpu_max"], 9)
        # La journée est finalisée sans recalcul : elle n'attend plus.
        done = self.db.query(
            "SELECT refreshed_at >= (%s::date + 1)::timestamp AT TIME ZONE 'UTC'"
            " AS done FROM host_resource_daily"
            " WHERE host = 'h' AND day = %s::date",
            (day.isoformat(), day.isoformat()))[0]["done"]
        self.assertTrue(done)
        # Un relevé antidaté ne réécrit pas non plus l'agrégat partiel.
        self._reading_at(day, "23:45", 8)
        self.assertFalse(sizing_history.refresh_host(
            self.db, "h", day.isoformat()))
        metrics = self._day_metrics(day)
        self.assertEqual(metrics["samples"], 4)
        self.assertEqual(metrics["app_cpu_max"], 9)

    def test_turn_refresh_reports_the_new_day(self):
        self.assertTrue(sizing_history.refresh_turns(self.db, "h", "2026-01-01"))
        self.assertFalse(sizing_history.refresh_turns(self.db, "h", "2026-01-01"))


class PruneGateTest(PgTestCase):
    def test_prune_runs_only_when_the_day_row_is_created(self):
        hosts = storage.of(self.db).hosts
        reading = {"host": "test-host", "app_cpu": 1.0,
                   "mem_total_bytes": 1000, "mem_available_bytes": 500}
        with mock.patch.object(sizing_history, "refresh_host",
                               side_effect=[True, False]) as refresh, \
                mock.patch.object(sizing_history, "prune") as prune:
            hosts.record(dict(reading))
            hosts.record(dict(reading))
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(prune.call_count, 1)


class IndexDefinitionTest(PgTestCase):
    def test_hot_query_indexes_are_migrated(self):
        rows = self.db.query(
            "SELECT indexname, indexdef FROM pg_indexes"
            " WHERE schemaname = %s AND indexname IN (%s)"
            % ("%s", ", ".join(["%s"] * len(INDEXES))),
            (self.schema,) + INDEXES)
        by_name = {row["indexname"]: row["indexdef"].lower() for row in rows}
        self.assertEqual(set(by_name), set(INDEXES))
        self.assertIn("where (state <> all", by_name["work_items_open_idx"])
        self.assertIn("promoted", by_name["work_items_open_idx"])
        self.assertIn("(at desc, work_item_id)",
                      by_name["work_item_milestones_merged_at_idx"])
        self.assertIn("coalesce(account", by_name["provider_balances_series_idx"])
        self.assertIn("coalesce(account",
                      by_name["provider_balances_account_time_idx"])
        self.assertIn("^[^[:alnum:]]*(?:un)?hold",
                      by_name["work_item_events_hold_idx"])


class PlanTest(PgTestCase):
    """Le planificateur peut choisir chaque index (prouvé hors coût)."""

    def _plan(self, sql, params=()):
        if not isinstance(self.db, db_mod.PsycopgDriver):
            self.skipTest("EXPLAIN is wrapped by the psql driver")
        self.db.execute("SET enable_seqscan = off")
        try:
            return json.dumps(self.db.query(
                "EXPLAIN (FORMAT JSON) " + sql, params))
        finally:
            self.db.execute("SET enable_seqscan = on")

    def test_open_lots_read_the_partial_index(self):
        plan = self._plan(
            "SELECT id FROM work_items"
            " WHERE state NOT IN ('delivered', 'promoted', 'closed')")
        self.assertIn("work_items_open_idx", plan)

    def test_recent_merges_read_the_partial_milestone_index(self):
        plan = self._plan(
            "SELECT x.work_item_id FROM work_item_milestones x"
            " WHERE x.kind = 'merged'"
            "   AND x.at > now() - make_interval(secs => 604800.0)"
            "   AND NOT agent_mesh_merged_annulled(x.work_item_id, x.at)")
        self.assertIn("work_item_milestones_merged_at_idx", plan)

    def test_hold_events_read_the_partial_journal_index(self):
        plan = self._plan(
            "SELECT id FROM work_item_events"
            " WHERE work_item_id = ANY(ARRAY[1]::bigint[])"
            "   AND note IS NOT NULL"
            "   AND note ~* '^[^[:alnum:]]*(?:un)?hold'"
            "   AND btrim(note, ' ') ~* '^hold:'")
        self.assertIn("work_item_events_hold_idx", plan)


class HoldEventsTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM work_item_events")
        self.db.execute("DELETE FROM work_items")

    def _lot(self):
        return self.db.query(
            "INSERT INTO work_items(title, app, state)"
            " VALUES ('x', 'ameesh', 'intake') RETURNING id")[0]["id"]

    def test_a_hold_preceded_by_nbsp_is_still_returned(self):
        item = self._lot()
        notes = [("\u00a0hold: attente owner", True),   # NBSP : absent de [[:space:]]
                 ("hold: attente CI", True),
                 ("unhold: repris", True),
                 ("note ordinaire", False)]
        ids = {}
        for note, _ in notes:
            ids[note] = self.db.query(
                "INSERT INTO work_item_events(work_item_id, state, note, actor)"
                " VALUES (%s, 'intake', %s, 'tester') RETURNING id",
                (item, note))[0]["id"]
        events = storage.of(self.db).progress.lot_hold_events(
            [item], HOLD_NOTE_PATTERNS)
        got = {int(event["id"]) for event in events}
        for note, wanted in notes:
            self.assertEqual(ids[note] in got, wanted, note)


class OtherNoteFamiliesTest(PgTestCase):
    """B #49740 : le préfiltre hold ne masque pas les autres familles."""

    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM work_item_events")
        self.db.execute("DELETE FROM work_items")

    def test_prod_gate_and_packet_notes_are_still_read(self):
        from ameesh import packet_guard, packet_unit_red, prod_gate
        item = self.db.query(
            "INSERT INTO work_items(title, app, state)"
            " VALUES ('x', 'ameesh', 'intake') RETURNING id")[0]["id"]
        notes = {
            "prod-gate : bloqué": prod_gate.NOTE_PATTERNS,
            "packet-exception incident": (packet_guard.PATTERN,),
            "packet-unit-red: test": (packet_unit_red.PATTERN,),
        }
        progress = storage.of(self.db).progress
        for note, patterns in notes.items():
            ident = self.db.query(
                "INSERT INTO work_item_events(work_item_id, state, note, actor)"
                " VALUES (%s, 'intake', %s, 'tester') RETURNING id",
                (item, note))[0]["id"]
            got = {int(event["id"]) for event in
                   progress.lot_hold_events([item], patterns)}
            self.assertIn(ident, got, note)


class BalancesSeriesTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM provider_balances")
        rows = [
            ("p", "EUR", None, 10, "100000 seconds"),
            ("p", "USD", None, 100, "7200 seconds"),
            ("p", "USD", None, 95, "1800 seconds"),
            ("p", "USD", None, 90, "900 seconds"),
            ("p", "USD", "", 85, "600 seconds"),
            ("q", "GBP", "alt", 5, "60 seconds"),
        ]
        for provider, currency, account, total, age in rows:
            self.db.execute(
                "INSERT INTO provider_balances(provider, currency, account,"
                " total, observed_at)"
                " VALUES (%s, %s, %s, %s, now() - %s::interval)",
                (provider, currency, account, total, age))

    def test_null_and_empty_account_are_one_series(self):
        rows = storage.of(self.db).operations.balances(
            provider=None, since_s=3600)
        # Antérieur de chaque série, puis la fenêtre, dans l'ordre du temps :
        # EUR (avant), USD 100 (avant), puis 95, 90, 85 (le '' de la même
        # série), et GBP.
        self.assertEqual([float(row["total"]) for row in rows],
                         [10, 100, 95, 90, 85, 5])
        self.assertEqual([row.get("account") for row in rows],
                         [None, None, None, None, "", "alt"])

    def test_recent_balance_sees_the_default_account(self):
        ops = storage.of(self.db).operations
        self.assertTrue(ops.recent_balance(provider="q", account="alt",
                                           within_s=3600))
        self.assertFalse(ops.recent_balance(provider="p", account="USD",
                                            within_s=3600))
        self.db.execute(
            "INSERT INTO provider_balances(provider, currency, account, total)"
            " VALUES ('r', 'USD', NULL, 1)")
        self.assertTrue(ops.recent_balance(provider="r", account=None,
                                           within_s=3600))
        self.assertTrue(ops.recent_balance(provider="r", account="",
                                           within_s=3600))


if __name__ == "__main__":
    unittest.main()


class HeldBySqlTest(unittest.TestCase):
    def test_held_by_reads_the_column_not_the_row_body(self):
        from ameesh.storage.postgres.work import WorkItems
        db = mock.Mock()
        db._has_current_item_columns = True
        db.query.return_value = []
        WorkItems(db).held_by(["a"])
        sql = db.query.call_args[0][0]
        # Le `to_jsonb(work_items)` sérialisait le corps du lot à chaque
        # appel (11 ms, 25,4 M fois) ; la colonne suffit.
        self.assertIn("legacy_state", sql)
        self.assertNotIn("to_jsonb", sql)
        self.assertIn("assignee IS NOT NULL", sql)
