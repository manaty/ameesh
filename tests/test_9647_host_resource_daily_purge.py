# SPDX-License-Identifier: AGPL-3.0-only
"""#9647 — une journée partiellement purgée garde son agrégat complet.

La purge des relevés bruts est glissante (`sampled_at < now() - 7 days`) et
la purge de `host_resource_daily` ne passe qu'à 90 jours. Un hôte arrêté le
jour D et repris après sept jours peut donc retrouver une partie de ses
relevés de D déjà purgée : finaliser D sur les seuls relevés restants
remplacerait l'agrégat complet par une version tronquée.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

from ameesh import storage
from ameesh.storage.postgres import sizing_history

from .support import PgTestCase


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


class PartiallyPurgedDayTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("DELETE FROM host_resources")
        self.db.execute("DELETE FROM host_resource_daily")

    def _today(self):
        return date.fromisoformat(str(self.db.query(
            "SELECT (now() AT TIME ZONE 'UTC')::date AS d")[0]["d"]))

    def _reading_at(self, day, hhmm, cpu):
        self.db.execute(
            "INSERT INTO host_resources(host, sampled_at, app_cpu,"
            " mem_total_bytes, mem_available_bytes)"
            " VALUES ('h', (%s::date + %s::time) AT TIME ZONE 'UTC', %s, 1000, 400)",
            (day.isoformat(), hhmm, cpu))

    def _seed_aggregate(self, day, metrics):
        """L'agrégat complet de la journée, écrit avant l'arrêt du collecteur."""
        self.db.execute(
            "INSERT INTO host_resource_daily(host, day, host_metrics)"
            " VALUES ('h', %s::date, %s::jsonb)",
            (day.isoformat(), json.dumps(metrics)))
        self.db.execute(
            "UPDATE host_resource_daily"
            " SET refreshed_at = %s::date + time '12:00'"
            " WHERE host = 'h' AND day = %s::date",
            (day.isoformat(), day.isoformat()))

    def _metrics(self, day):
        rows = self.db.query(
            "SELECT host_metrics FROM host_resource_daily"
            " WHERE host = 'h' AND day = %s::date", (day.isoformat(),))
        return decoded(rows[0]["host_metrics"]) if rows else None

    def test_pending_day_partially_purged_is_not_finalized(self):
        today = self._today()
        day = today - timedelta(days=8)
        self._seed_aggregate(day, {"samples": 10, "app_cpu_max": 9.0})
        # La reprise ne retrouve que la fin de la journée : le début est purgé.
        self._reading_at(day, "20:00", 2)
        self._reading_at(today, "09:00", 1)
        self.assertTrue(sizing_history.refresh_host(
            self.db, "h", today.isoformat()))
        self.assertEqual(self._metrics(day),
                         {"samples": 10, "app_cpu_max": 9.0})
        self.assertEqual(self._metrics(today)["samples"], 1)

    def test_backdated_reading_does_not_truncate_a_partially_purged_day(self):
        today = self._today()
        day = today - timedelta(days=8)
        self._seed_aggregate(day, {"samples": 10, "app_cpu_max": 9.0})
        self._reading_at(day, "20:00", 2)
        # Relevé antidaté : le rafraîchissement direct de sa journée non plus
        # ne doit pas remplacer l'agrégat complet.
        self.assertFalse(sizing_history.refresh_host(
            self.db, "h", day.isoformat()))
        self.assertEqual(self._metrics(day),
                         {"samples": 10, "app_cpu_max": 9.0})

    def test_a_day_still_in_retention_is_still_finalized(self):
        today = self._today()
        day = today - timedelta(days=6)
        self._seed_aggregate(day, {"samples": 1, "app_cpu_max": 1.0})
        self._reading_at(day, "20:00", 7)
        self._reading_at(today, "09:00", 2)
        self.assertTrue(sizing_history.refresh_host(
            self.db, "h", today.isoformat()))
        metrics = self._metrics(day)
        self.assertEqual(metrics["samples"], 1)
        self.assertEqual(metrics["app_cpu_max"], 7)

    def test_record_after_a_resume_keeps_the_partially_purged_day(self):
        today = self._today()
        day = today - timedelta(days=8)
        self._seed_aggregate(day, {"samples": 10, "app_cpu_max": 9.0})
        self._reading_at(day, "20:00", 2)
        storage.of(self.db).hosts.record({
            "host": "h", "app_cpu": 1, "mem_total_bytes": 1000,
            "mem_available_bytes": 400})
        self.assertEqual(self._metrics(day),
                         {"samples": 10, "app_cpu_max": 9.0})
