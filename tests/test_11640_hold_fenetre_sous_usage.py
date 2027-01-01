# SPDX-License-Identifier: AGPL-3.0-only
"""#11640 — hold de découpage sans lot cité : fenêtre datée posée d'office.

Constat (analyse de nuit du 01/01) : six holds de #10810 (« j'attends la
prochaine tâche de sous-usage ») ont compté comme attentes d'agent de plus de
2 h et n'ont bougé qu'à la relance horaire de l'auditeur. La passe de
découpage range désormais un tel hold en fenêtre datée jusqu'à l'heure où la
tâche de sous-usage peut repartir ; le débit la lit comme celle du pilote.

Témoins :
* `next_underuse_at` : queue pas encore ouverte → son ouverture ; fenêtre
  servie → la fenêtre suivante ;
* `date_hold` : marque + réveil, une fois par hold ; rien si un lot cité
  attend, si la tâche est due, ou si un réveil est déjà armé ;
* le débit de bout en bout : avec la marque, ni alerte de capacité ni attente
  d'agent ; sans elle, l'alerte reste.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import cost, debit, file_decoupage as fd, registry, work

from .support import PgTestCase
from .test_3256_debit_capacity import H, mechanics_doc
from .test_8199_quiet_hold_note import SPLIT
from .test_l119_backlog import _Base

DAY = 86400.0


def gauges(now: float, *, key="five_hour", window_s=5 * 3600.0, left_s=4 * 3600.0):
    gauge = cost.Gauge("claude", key, 0.2, now + left_s, window_s)
    return {("claude", "primaire"): [(gauge, now)]}


class NextUnderuseTest(unittest.TestCase):
    def test_the_tail_of_the_current_window_is_the_next_start(self):
        now = 1_800_000_000.0
        at, key = fd.next_underuse_at(gauges(now), set(), now)
        # fenêtre de 5 h : queue d'un quart, 1 h 15 avant le reset
        self.assertAlmostEqual(at, now + 4 * 3600 - 0.25 * 5 * 3600)
        self.assertTrue(key.startswith("claude/primaire/five_hour@"))

    def test_a_served_window_waits_for_the_next_one(self):
        now = 1_800_000_000.0
        _, key = fd.next_underuse_at(gauges(now), set(), now)
        at, _ = fd.next_underuse_at(gauges(now), {key}, now)
        self.assertAlmostEqual(at, now + 4 * 3600 + 5 * 3600 - 0.25 * 5 * 3600)

    def test_a_weekly_window_can_start_at_its_first_quarter(self):
        now = 1_800_000_000.0
        rows = gauges(now, key="seven_day", window_s=7 * DAY, left_s=6 * DAY)
        at, _ = fd.next_underuse_at(rows, set(), now)
        self.assertAlmostEqual(at, now + 6 * DAY - 7 * DAY + 0.25 * 7 * DAY)

    def test_no_dated_gauge_no_window(self):
        self.assertIsNone(fd.next_underuse_at({}, set(), 1_800_000_000.0))


class DateHoldTest(_Base):
    def setUp(self):
        super().setUp()
        self.split = int(work.add(
            self.db, title="Découper la feuille de route de ameesh",
            app="ameesh", source=fd.source_of("ameesh"),
            actor="ameesh:file-decoupage", cfg=self.cfg)["id"])

    def hold(self, text):
        work.note(self.db, self.split, text, actor="human:proprio")
        row = self.db.query(
            "SELECT note, actor, extract(epoch FROM created_at)::float8 AS ts"
            " FROM work_item_events WHERE work_item_id = %s AND note = %s"
            " ORDER BY id DESC LIMIT 1", (self.split, text))[0]
        return {"note": row["note"], "by": row["actor"], "since": row["ts"]}

    def date(self, hold, **kw):
        kw.setdefault("plan_alerts", [])
        kw.setdefault("gauges", gauges(self.now))
        return fd.date_hold(self.db, "ameesh", {"id": self.split}, hold,
                            now=self.now, **kw)

    def marks(self):
        return [row["note"] for row in work.events(self.db, self.split, None)
                if str(row.get("note") or "").startswith(fd.HOLD_WINDOW_NOTE_PREFIX)]

    def test_a_bare_hold_is_dated_once(self):
        hold = self.hold("hold: j'attends la prochaine tâche de sous-usage")
        dated = self.date(hold)
        self.assertIsNotNone(dated)
        self.assertAlmostEqual(dated["due_ts"], self.now + 4 * 3600 - 0.25 * 5 * 3600)
        self.assertEqual(len(self.marks()), 1)
        self.assertIn("[réveil programmé:", self.marks()[0])
        window, due_ts = debit._split_hold_window(
            hold, work.events(self.db, self.split, None))
        self.assertIsNotNone(window)
        self.assertAlmostEqual(due_ts, dated["due_ts"], delta=61)
        # une fois par hold ; le réveil armé suffit aussi à s'abstenir
        self.assertIsNone(self.date(hold))
        self.assertEqual(len(self.marks()), 1)

    def test_the_window_is_capped_to_a_day(self):
        hold = self.hold("hold: j'attends la prochaine tâche de sous-usage")
        dated = self.date(hold, gauges=gauges(
            self.now, key="seven_day", window_s=7 * DAY, left_s=0.5 * DAY))
        self.assertAlmostEqual(dated["due_ts"], self.now + fd.HOLD_WINDOW_MAX_S)

    def test_a_hold_waiting_for_a_cited_lot_is_not_dated(self):
        other = int(work.add(self.db, title="lot libre", app="ameesh",
                             actor="human:proprio", cfg=self.cfg)["id"])
        hold = self.hold("hold: réexamen quand #%d est pris" % other)
        self.assertIsNone(self.date(hold))
        self.assertEqual(self.marks(), [])

    def test_a_hold_citing_only_taken_lots_is_left_to_the_review(self):
        # review_hold peut réveiller le pilote sur ce hold : aucune fenêtre
        # ne doit masquer son attente (relecture de mty-amh-impl-11).
        other = int(work.add(self.db, title="lot pris", app="ameesh",
                             actor="human:proprio", cfg=self.cfg)["id"])
        self.agent("dev0", team="ameesh")
        work.assign(self.db, other, "dev0", actor="human:proprio", cfg=self.cfg)
        hold = self.hold("hold: réexamen quand #%d est pris" % other)
        self.assertIsNone(self.date(hold))
        self.assertEqual(self.marks(), [])

    def test_a_hold_citing_an_external_lot_is_dated(self):
        work.declare_external_executor(self.db, "system:contoso", "human:proprio",
                                       actor="human:proprio", cfg=self.cfg)
        other = int(work.add(self.db, title="geste système", app="ameesh",
                             external_executor="system:contoso",
                             actor="human:proprio", cfg=self.cfg)["id"])
        hold = self.hold("hold: restent les gestes bureau (#%d)" % other)
        self.assertIsNotNone(self.date(hold))

    def test_a_due_underuse_task_is_not_deferred(self):
        hold = self.hold("hold: j'attends la prochaine tâche de sous-usage")
        alert = {"harness": "claude", "account": "primaire",
                 "gauge": "five_hour", "resets_at": self.now + 3600}
        self.assertIsNone(self.date(hold, plan_alerts=[alert]))

    def test_a_pilot_wake_is_kept(self):
        hold = self.hold("hold: j'attends la prochaine tâche de sous-usage")
        work.note(self.db, self.split, "rappel du pilote", actor="human:proprio",
                  wake_ts=self.now + 3600)
        self.assertIsNone(self.date(hold))

    def test_a_declared_window_is_left_alone(self):
        hold = self.hold("hold: fenêtre : attendre le paquet (due 2099-01-01 00:00 UTC)")
        self.assertIsNone(self.date(hold))


class ReadAutomaticWindowTest(PgTestCase):
    """Le débit de bout en bout : la marque tait l'alerte et l'attente."""

    def setUp(self) -> None:
        super().setUp()
        self.now = time.time()
        for index in range(10):
            name = "w%02d" % index
            registry.upsert(self.db, name, harness="deepseek",
                            host=self.cfg.host, cwd=self.tmp)
            self.db.execute(
                "UPDATE agent_registry SET status = 'idle', mode = 'execute',"
                " lease_owner = %s, lease_expires_at = now() + interval '1 hour',"
                " team = 'ameesh' WHERE name = %s",
                ("runner:w%02d" % index, name))
        self.split = int(work.add(
            self.db, title="Découper la feuille de route de ameesh",
            app="ameesh", source=SPLIT, actor="ameesh:file-decoupage")["id"])
        self.db.execute(
            "UPDATE work_items SET created_at = to_timestamp(%s) WHERE id = %s",
            (self.now - 49 * H, self.split))
        self.note = "hold: j'attends la prochaine tâche de sous-usage"
        self.since = float(int(self.now - 3 * H))
        self.db.execute(
            "INSERT INTO work_item_events"
            " (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, 'build', %s, 'human:owner', to_timestamp(%s))",
            (self.split, self.note, self.since))

    def read(self):
        with mock.patch("ameesh.mechanics.configured",
                        return_value=mechanics_doc()), \
                mock.patch("ameesh.sous_utilisation.critical_verdict",
                           return_value=(False, False)):
            return debit.read(self.db, cfg=self.cfg, now=self.now, hours=6,
                              canons=[], jobs=False)

    def test_the_automatic_window_silences_capacity_and_the_wait(self):
        before = self.read()
        self.assertTrue(before["capacity"]["alerts"])
        key = fd.hold_key({"note": self.note, "since": self.since})
        work.note(self.db, self.split,
                  "%s %s prochaine tâche de sous-usage (claude/primaire/x@1)"
                  % (fd.HOLD_WINDOW_NOTE_PREFIX, key),
                  actor="ameesh:file-decoupage", wake_ts=self.now + 2 * H)
        report = self.read()
        self.assertEqual(report["capacity"]["alerts"], [])
        self.assertIn(self.split, [row["lot"] for row in report["window_waits"]])
        self.assertNotIn(self.split, [row["lot"] for row in report["slow_waits"]])


if __name__ == "__main__":
    unittest.main()
