# SPDX-License-Identifier: AGPL-3.0-only
"""#7327 : `work.activity`, la lecture agrégée des lots d'un hôte.

L'équivalence est prouvée contre la lecture par agent de l'interface (qui
appelle `items`) sur une base migrée : mêmes lots non terminaux, même dernière
activité (lots fermés compris, #9968 : une mise à jour d'un lot en attente ne
compte que si son auteur est le titulaire), même troncature à `limit`.
"""
from __future__ import annotations

import unittest

from ameesh import storage
from ameesh.storage import interface

from . import support


class WorkActivityEquivalenceTest(support.PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE work_items RESTART IDENTITY CASCADE")
        self.store = storage.of(self.db).work

    def lot(self, ident: int, assignee: str, state: str, updated: float,
            *, wake: float | None = None, planned: str | None = None,
            close_reason: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO work_items"
            " (id, title, type, state, assignee, updated_at, wake_at,"
            "  planned_start, close_reason)"
            " VALUES (%s, %s, 'evolution', %s, %s, to_timestamp(%s),"
            "         to_timestamp(%s), %s::date, %s)",
            (ident, "lot %d" % ident, state, assignee, updated, wake, planned,
             close_reason))

    def event(self, ident: int, actor: str, *, state: str = 'validated') -> None:
        """La dernière ligne de journal du lot nomme l'auteur de la mise à jour."""
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, %s, %s, %s)",
            (ident, state, "note on lot %d" % ident, actor))

    def test_aggregate_matches_the_per_agent_read(self):
        # a1 : un lot de chaque famille ; le lot fermé est le plus récent et
        # doit borner latest_updated_ts sans apparaître dans `open`.
        self.lot(1, 'a1', 'build', 5000.0, wake=9000.0, planned='2026-01-01')
        self.lot(2, 'a1', 'qa', 4000.0)
        self.lot(3, 'a1', 'blocked', 3000.0, wake=2000.0)
        self.lot(4, 'a1', 'waiting_human', 2500.0)
        self.lot(5, 'a1', 'closed', 9000.0, close_reason='abandoned')
        self.lot(6, 'a1', 'merged', 5500.0)
        # a2 n'a aucun lot ; a3 dépasse la borne de troncature.
        self.lot(7, 'a3', 'build', 7000.0)
        self.lot(8, 'a3', 'qa', 6000.0)
        self.lot(9, 'a3', 'blocked', 5000.0, wake=8000.0)

        names = ['a1', 'a2', 'a3']
        aggregate = self.store.activity(names)
        per_agent = interface.WorkItems.activity(self.store, names)
        self.assertEqual(aggregate, per_agent)

        self.assertEqual([lot['id'] for lot in aggregate['a1']['open']],
                         [1, 2, 3, 4])
        self.assertEqual(aggregate['a1']['latest_updated_ts'], 9000.0)
        self.assertEqual(aggregate['a2'], {'latest_updated_ts': None, 'open': []})
        # planned_start reste None : `items` ne projette pas cette colonne, et
        # held_actions doit lire exactement la même valeur.
        self.assertTrue(all(lot['planned_start'] is None
                            for lot in aggregate['a1']['open']))

        bounded = self.store.activity(names, limit=2)
        self.assertEqual(bounded, interface.WorkItems.activity(self.store, names, limit=2))
        self.assertIsNone(bounded['a3']['open'])
        self.assertIsNone(bounded['a1']['open'])
        self.assertEqual(bounded['a3']['latest_updated_ts'], 7000.0)

    def test_unknown_or_empty_agents_are_zeroed_not_omitted(self):
        self.lot(10, 'a1', 'build', 1000.0)
        out = self.store.activity(['a1', 'inconnu', 'a1'])
        self.assertEqual(set(out), {'a1', 'inconnu'})
        self.assertEqual(out['inconnu'], {'latest_updated_ts': None, 'open': []})
        self.assertEqual(self.store.activity([]), {})

    def test_9968_a_third_party_note_does_not_bound_the_quiet_interval(self):
        """Une note d'un autre acteur sur un lot en attente n'est pas du travail.

        #9968 : `latest_updated_ts` bornait l'intervalle de repos par le
        dernier `updated_at`, sans regarder l'auteur ni l'état — une note de
        mesh-design sur un lot `validated` remettait `idle_since` à zéro et
        l'hôte burst drainé ne s'arrêtait pas. La note du titulaire compte, et
        une mise à jour en `intake`/`build` demande un geste : elle compte
        quel qu'en soit l'auteur.
        """
        self.lot(1, 'a1', 'validated', 5000.0)
        self.lot(2, 'a1', 'validated', 6000.0)
        self.lot(3, 'a1', 'build', 7000.0)
        self.lot(4, 'a1', 'qa', 8000.0)
        self.event(1, 'mesh-design')
        self.event(2, 'a1')
        self.event(3, 'mesh-design')
        self.event(4, 'mesh-design')

        aggregate = self.store.activity(['a1'])
        self.assertEqual(aggregate, interface.WorkItems.activity(self.store, ['a1']))
        # The 8000 note is a third party's on a waiting lot; the 7000 update
        # is in build, and 6000 is the holder's own note.
        self.assertEqual(aggregate['a1']['latest_updated_ts'], 7000.0)
        self.assertEqual(
            [(lot['id'], lot['updated_by']) for lot in aggregate['a1']['open']],
            [(4, 'mesh-design'), (3, 'mesh-design'), (2, 'a1'),
             (1, 'mesh-design')])

    def test_9968_a_host_with_only_third_party_waiting_notes_is_quiet(self):
        self.lot(1, 'a1', 'validated', 9000.0)
        self.event(1, 'mesh-design')
        out = self.store.activity(['a1'])
        self.assertIsNone(out['a1']['latest_updated_ts'])
        # The lot stays in `open` with its author, so the per-lot projection
        # applies the same rule and does not reset the quiet interval either.
        self.assertEqual(out['a1']['open'][0]['updated_by'], 'mesh-design')

    def test_9968_an_unknown_author_keeps_the_conservative_rule(self):
        self.lot(1, 'a1', 'validated', 9000.0)
        out = self.store.activity(['a1'])
        self.assertEqual(out['a1']['latest_updated_ts'], 9000.0)
        self.assertEqual(out['a1']['open'][0]['updated_by'], '')


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
