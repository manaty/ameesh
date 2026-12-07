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

    def event(self, ident: int, actor: str, *, state: str = 'validated',
              at: float | None = None) -> None:
        """La ligne de journal du lot, à `at` (défaut : maintenant)."""
        self.db.execute(
            "INSERT INTO work_item_events"
            " (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, %s, %s, %s, coalesce(to_timestamp(%s), now()))",
            (ident, state, "note on lot %d" % ident, actor, at))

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
        self.event(1, 'mesh-design', at=5000.0)
        self.event(2, 'a1', at=6000.0)
        self.event(3, 'mesh-design', state='build', at=7000.0)
        self.event(4, 'mesh-design', state='qa', at=8000.0)

        aggregate = self.store.activity(['a1'])
        self.assertEqual(aggregate, interface.WorkItems.activity(self.store, ['a1']))
        # The 8000 note is a third party's on a waiting lot; the 7000 update
        # is in build, and 6000 is the holder's own note.
        self.assertEqual(aggregate['a1']['latest_updated_ts'], 7000.0)
        self.assertEqual(
            [(lot['id'], lot['activity_ts']) for lot in aggregate['a1']['open']],
            [(4, None), (3, 7000.0), (2, 6000.0), (1, None)])

    def test_9968_a_later_third_party_note_keeps_the_holders_last_activity(self):
        """Une note tierce plus récente ne fait pas reculer le repos.

        Le filtre ne garde pas « la dernière ligne du journal » : il garde la
        dernière ligne QUALIFIANTE. Une note du titulaire à 5000, suivie d'une
        note de mesh-design à 8000, laisse `activity_ts` à 5000 ; sinon
        `latest_updated_ts` disparaîtrait et `idle_since` pourrait reculer.
        """
        self.lot(1, 'a1', 'validated', 8000.0)
        self.event(1, 'a1', at=5000.0)
        self.event(1, 'mesh-design', at=8000.0)
        out = self.store.activity(['a1'])
        self.assertEqual(out, interface.WorkItems.activity(self.store, ['a1']))
        self.assertEqual(out['a1']['latest_updated_ts'], 5000.0)
        self.assertEqual(out['a1']['open'][0]['activity_ts'], 5000.0)

    def test_9968_a_host_with_only_third_party_waiting_notes_is_quiet(self):
        self.lot(1, 'a1', 'validated', 9000.0)
        self.event(1, 'mesh-design', at=9000.0)
        out = self.store.activity(['a1'])
        self.assertIsNone(out['a1']['latest_updated_ts'])
        # The lot stays in `open` without a qualifying instant, so the
        # per-lot projection does not reset the quiet interval either.
        self.assertIsNone(out['a1']['open'][0]['activity_ts'])

    def test_9968_an_empty_or_unknown_author_counts(self):
        """Un auteur vide ou « inconnu » peut être le titulaire : il compte.

        #9968 (B de cx2) : ignorer ces lignes rendait `activity_ts` nul ou
        ancien alors qu'elles peuvent être la mise à jour du titulaire, et
        l'hôte pouvait s'arrêter à tort. Le doute ne prouve jamais le repos,
        dans les deux projections (SQL agrégé et repli par lot).
        """
        self.lot(1, 'a1', 'validated', 5000.0)
        self.event(1, '', at=5000.0)
        self.lot(2, 'a1', 'qa', 6000.0)
        self.event(2, interface.UNKNOWN_ACTOR, at=6000.0)
        # Une ligne inconnue plus récente qu'une note tierce reste la
        # dernière activité possible du titulaire.
        self.lot(3, 'a1', 'blocked', 9000.0)
        self.event(3, 'a1', at=5000.0)
        self.event(3, 'mesh-design', at=8000.0)
        self.event(3, interface.UNKNOWN_ACTOR, at=7000.0)

        out = self.store.activity(['a1'])
        self.assertEqual(out, interface.WorkItems.activity(self.store, ['a1']))
        self.assertEqual(out['a1']['latest_updated_ts'], 7000.0)
        self.assertEqual(
            [(lot['id'], lot['activity_ts']) for lot in out['a1']['open']],
            [(3, 7000.0), (2, 6000.0), (1, 5000.0)])

    def test_9968_a_lot_without_journal_keeps_the_updated_at(self):
        # Aucune ligne de journal : auteur inconnu, le doute ne prouve jamais
        # le repos (comportement conservateur d'avant #9968).
        self.lot(1, 'a1', 'validated', 9000.0)
        out = self.store.activity(['a1'])
        self.assertEqual(out['a1']['latest_updated_ts'], 9000.0)
        self.assertEqual(out['a1']['open'][0]['activity_ts'], 9000.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
