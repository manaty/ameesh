# SPDX-License-Identifier: AGPL-3.0-only
"""#10182 : `work estimates` lit le début mesuré (`work_item_measures.started_at`)
quand le lot n'a pas de début (`work_items.started_at` nul : exécuteur externe,
ni transition build/qa ni tour), manaty/ameesh#7323.

Le début du lot reste prioritaire ; un début mesuré postérieur à la fin est
écarté ; l'estimation en vigueur au début et `late` suivent le début retenu.
"""
from __future__ import annotations

import unittest

from ameesh import estimates, storage, work

from .support import PgTestCase

T0 = 1_800_000_000.0  # la demande


class MeasuredStartPgTest(PgTestCase):

    def _delivered(self, *, estimate_at=None, lot_start=None):
        """Un lot livré à T0 + 3 h, estimé 2 h, sans début de lot sauf
        `lot_start` ; l'estimation est posée à `estimate_at` (défaut T0)."""
        lot = work.add(self.db, title="external lot", type="bug", app="p",
                       actor="dev5", estimate="2h", estimate_source="design")
        work.close_merged(self.db, lot["id"], sha="abcdef1")
        lid = lot["id"]
        self.db.query("UPDATE work_items SET created_at = to_timestamp(%s),"
                      " started_at = %s WHERE id = %s RETURNING id",
                      (T0, None if lot_start is None else _ts(lot_start), lid))
        self.db.query("UPDATE work_item_milestones SET at = to_timestamp(%s)"
                      " WHERE work_item_id = %s RETURNING id", (T0 + 3 * 3600, lid))
        self.db.query("UPDATE work_item_estimates SET at = to_timestamp(%s)"
                      " WHERE work_item_id = %s RETURNING id",
                      (T0 if estimate_at is None else estimate_at, lid))
        return lid

    def _measure(self, lid, started, merged=T0 + 3 * 3600):
        storage.of(self.db).work.save_measure(lid, dict(
            started_ts=started, merged_ts=merged, total_minutes=60.0,
            agent_minutes=30.0, ci_minutes=None, review_minutes=0.0,
            human_minutes=0.0, agent_source="turns"))

    def _row(self, lid):
        rows = storage.of(self.db).work.estimate_history(app="p", limit=10)
        return next(r for r in rows if int(r["id"]) == lid)

    def test_measure_only_is_counted(self):
        lid = self._delivered()
        self._measure(lid, T0 + 3600)
        row = self._row(lid)
        self.assertEqual(row["started_ts"], T0 + 3600)
        self.assertFalse(row["late"])
        self.assertEqual(row["estimate_minutes"], 120)
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["excluded"]["no_start_ids"], [])
        self.assertEqual(report["overall"]["lots"], 1)
        # 2 h réelles (T0 + 1 h → T0 + 3 h) pour 2 h estimées
        self.assertEqual(report["lots"][0]["ratio"], 1.0)

    def test_lot_start_wins_over_measure(self):
        lid = self._delivered(lot_start=T0 + 1800)
        self._measure(lid, T0 + 3600)
        self.assertEqual(self._row(lid)["started_ts"], T0 + 1800)

    def test_no_start_still_set_aside(self):
        lid = self._delivered()
        self.assertIsNone(self._row(lid)["started_ts"])
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["excluded"]["no_start_ids"], [lid])

    def test_late_follows_measured_start(self):
        # estimation posée après le début mesuré : tardive
        lid = self._delivered(estimate_at=T0 + 7200)
        self._measure(lid, T0 + 3600)
        row = self._row(lid)
        self.assertEqual(row["started_ts"], T0 + 3600)
        self.assertTrue(row["late"])
        self.assertEqual(row["estimate_minutes"], 120)

    def test_estimate_in_force_at_measured_start(self):
        # 2 h posée avant le début mesuré, 4 h après : l'estimation comparée
        # est celle en vigueur au début, pas tardive
        lid = self._delivered()
        self.db.query(
            "INSERT INTO work_item_estimates (work_item_id, minutes, estimated_by,"
            " source, at) VALUES (%s, 240, 'dev5', 'design', to_timestamp(%s))"
            " RETURNING id", (lid, T0 + 7200))
        self._measure(lid, T0 + 3600)
        row = self._row(lid)
        self.assertFalse(row["late"])
        self.assertEqual(row["estimate_minutes"], 120)
        self.assertEqual(row["revisions"], 2)

    def test_incoherent_measure_set_aside(self):
        # début mesuré après la fin retenue (jalon) : écarté
        lid = self._delivered()
        self._measure(lid, T0 + 4 * 3600, merged=T0 + 5 * 3600)
        self.assertIsNone(self._row(lid)["started_ts"])
        report = estimates.report(self.db, app="p")
        self.assertEqual(report["excluded"]["no_start_ids"], [lid])


def _ts(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)


if __name__ == "__main__":
    unittest.main()
