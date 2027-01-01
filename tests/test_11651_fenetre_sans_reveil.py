# SPDX-License-Identifier: AGPL-3.0-only
"""#11651 — un hold « hold: fenêtre : » sans réveil tombait entre deux règles.

Constat (auditeur, 01/01, staging v2.60.28) : le hold de #10810 de 01:19Z
(« hold: fenêtre : … Réexamen au plus tard 01/01 06:00Z », réveil annulé à la
pose) n'a été ni daté d'office (#11640) ni tenu pour fenêtre par le débit
(attente > 2 h). Deux sorties de `date_hold` en cause (pose d'office
retirée en #11707 ; seule la lecture de la marque par le débit reste testée) :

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
