# SPDX-License-Identifier: AGPL-3.0-only
"""#9631 — une note sur un lot livré n'est pas une transition d'état.

Depuis #9625, `work.note` écrit l'état réel de la colonne : sur un lot
`delivered`, chaque note porte donc `delivered`. La transition de livraison,
elle, s'écrit au journal sous son étape `merged`/`promoted`. `lot_transitions`
doit ignorer les lignes `delivered` (sinon le premier lecteur voit une
transition fantôme merged → delivered), dans le pilote PostgreSQL comme dans
le repli Python.
"""
from __future__ import annotations

import unittest

from ameesh import storage
from ameesh import work
from ameesh.storage.interface import _transitions

from tests.support import PgTestCase


class DeliveredNoteFallbackTest(unittest.TestCase):
    """Le repli de `lot_transitions` (lecture du journal complet)."""

    def test_delivered_rows_are_ignored_before_the_previous_state(self):
        events = [
            {"id": 1, "work_item_id": 7, "state": "intake", "note": "création"},
            {"id": 2, "work_item_id": 7, "state": "merged", "note": "fusion"},
            {"id": 3, "work_item_id": 7, "state": "delivered", "note": "note 1"},
            {"id": 4, "work_item_id": 7, "state": "delivered", "note": "note 2"},
            {"id": 5, "work_item_id": 7, "state": "build", "note": "correction"},
            {"id": 6, "work_item_id": 7, "state": "merged", "note": "refusion"},
        ]
        rows = _transitions(events)
        self.assertEqual([row["id"] for row in rows], [1, 2, 5, 6])
        for row in rows:
            self.assertNotIn("note", row)

    def test_delivered_first_event_is_not_a_transition(self):
        # Un journal restauré peut commencer par une note `delivered` : elle
        # n'est pas un état précédent, la première vraie transition sort seule.
        rows = _transitions([
            {"id": 1, "work_item_id": 8, "state": "delivered", "note": "restauré"},
            {"id": 2, "work_item_id": 8, "state": "merged", "note": "fusion"},
        ])
        self.assertEqual([(row["id"], row["state"]) for row in rows], [(2, "merged")])


class DeliveredNoteTransitionsTest(PgTestCase):
    """Le pilote PostgreSQL ne rend pas les notes comme des transitions."""

    def setUp(self) -> None:
        super().setUp()
        self.lot = int(work.add(self.db, title="notes d'un lot livré")["id"])
        self.st = storage.of(self.db)

    def _states(self):
        return [row["state"] for row in self.st.progress.lot_transitions([self.lot])]

    def test_notes_on_delivered_lot_are_not_transitions(self):
        work.close_merged(self.db, self.lot, sha="a" * 40, actor="test")
        for index in range(2):
            work.note(self.db, self.lot, "note %d" % index, actor="test")
        self.assertEqual(self._states(), ["intake", "merged"])
        # le repli Python lit le même journal et dit la même chose
        self.assertEqual(self.st.progress.lot_transitions([self.lot]),
                         _transitions(self.st.progress.lot_events([self.lot])))

    def test_correction_after_delivered_notes_stays_a_transition(self):
        work.close_merged(self.db, self.lot, sha="a" * 40, actor="test")
        work.note(self.db, self.lot, "note après fusion", actor="test")
        work.move(self.db, self.lot, "build", correct="mauvaise fusion", actor="test")
        work.note(self.db, self.lot, "note en build", actor="test")
        work.move(self.db, self.lot, "qa", actor="test")
        work.close_merged(self.db, self.lot, sha="b" * 40, actor="test")
        states = self._states()
        self.assertEqual(states, ["intake", "merged", "build", "qa", "merged"])
        self.assertNotIn("delivered", states)

    def test_hold_note_on_delivered_lot_is_still_read(self):
        work.close_merged(self.db, self.lot, sha="a" * 40, actor="test")
        work.note(self.db, self.lot, "hold: attente du propriétaire", actor="test")
        holds = self.st.progress.lot_hold_events([self.lot], [r"^hold:"])
        self.assertEqual([row["state"] for row in holds if row.get("note")],
                         ["delivered"])
        # aucune note ordinaire ne s'ajoute au flux ciblé des retenues
        self.assertEqual([row["id"] for row in self.st.progress.lot_hold_events(
            [self.lot], [])],
            [row["id"] for row in self.st.progress.lot_transitions([self.lot])])
