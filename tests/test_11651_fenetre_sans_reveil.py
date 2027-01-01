# SPDX-License-Identifier: AGPL-3.0-only
"""#11651 — un hold « hold: fenêtre : » sans réveil tombait entre deux règles.

Constat (auditeur, 01/01, staging v2.60.28) : le hold de #10810 de 01:19Z
(« hold: fenêtre : … Réexamen au plus tard 01/01 06:00Z », réveil annulé à la
pose) n'a été ni daté d'office (#11640) ni tenu pour fenêtre par le débit
(attente > 2 h). Deux sorties de `date_hold` en cause :

* une « fenêtre » que le débit ne lit pas comme telle (ni date lisible, ni
  réveil armé, ou échue) la faisait sortir : elle est désormais datée comme
  un hold brut, et le débit lit la marque posée d'office sur une fenêtre sans
  date ;
* les lots cités d'un autre projet (nexlink dans le découpage ameesh) étaient
  comptés comme lots attendus et renvoyés à `review_hold` : ils sont ignorés.
"""
from __future__ import annotations

from ameesh import file_decoupage as fd, work

from . import test_11640_hold_fenetre_sous_usage as t11640


def _only_own_tests(base):
    """La fixture de #11640 sans ses tests (joués dans leur module)."""
    return type("_" + base.__name__, (base,), {
        name: None for name in dir(base) if name.startswith("test")})


class WindowWithoutWakeTest(_only_own_tests(t11640.DateHoldTest)):

    def test_an_expired_window_without_wake_is_dated(self):
        hold = self.hold("hold: fenêtre : prochaine tâche de sous-usage"
                         " [réveil programmé: 2020-01-01 06:00 UTC]")
        self.assertIsNotNone(self.date(hold))
        self.assertEqual(len(self.marks()), 1)

    def test_an_undated_window_is_dated_and_read_by_the_debit(self):
        hold = self.hold("hold: fenêtre : prochaine tâche de sous-usage ou"
                         " constat. Réexamen au plus tard 01/01 06:00Z.")
        self.assertIsNotNone(self.date(hold))

    def test_a_lot_of_another_project_is_not_waited_for(self):
        other = int(work.add(self.db, title="lot nexlink", app="nexlink",
                             actor="human:proprio", cfg=self.cfg)["id"])
        hold = self.hold("hold: fenêtre : prochaine tâche de sous-usage. Deux"
                         " lots nexlink (#%d), hors de ce découpage." % other)
        self.assertEqual(fd.hold_cited_lots(self.db, self.split, hold["note"],
                                            "ameesh"), ([], []))
        self.assertIsNotNone(self.date(hold))

    def test_a_lot_of_the_same_project_still_holds(self):
        other = int(work.add(self.db, title="lot libre", app="ameesh",
                             actor="human:proprio", cfg=self.cfg)["id"])
        hold = self.hold("hold: réexamen quand #%d est pris" % other)
        self.assertEqual(fd.hold_cited_lots(self.db, self.split, hold["note"],
                                            "ameesh"), ([other], [other]))
        self.assertIsNone(self.date(hold))


class ReadUndatedWindowTest(_only_own_tests(t11640.ReadAutomaticWindowTest)):

    def setUp(self) -> None:
        super().setUp()
        self.note = ("hold: fenêtre : prochaine tâche de sous-usage ou constat."
                     " Réexamen au plus tard 01/01 06:00Z.")
        self.db.execute(
            "UPDATE work_item_events SET note = %s WHERE work_item_id = %s"
            " AND note LIKE 'hold:%%'", (self.note, self.split))

    def test_the_automatic_mark_makes_an_undated_window(self):
        before = self.read()
        self.assertIn(self.split, [row["lot"] for row in before["slow_waits"]])
        key = fd.hold_key({"note": self.note, "since": self.since})
        work.note(self.db, self.split,
                  "%s %s prochaine tâche de sous-usage (claude/primaire/x@1)"
                  % (fd.HOLD_WINDOW_NOTE_PREFIX, key),
                  actor="ameesh:file-decoupage", wake_ts=self.now + 2 * 3600)
        report = self.read()
        self.assertIn(self.split, [row["lot"] for row in report["window_waits"]])
        self.assertNotIn(self.split, [row["lot"] for row in report["slow_waits"]])
