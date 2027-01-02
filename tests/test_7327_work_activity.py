# SPDX-License-Identifier: AGPL-3.0-only
"""#7327 : `work.activity`, la lecture agrégée des lots d'un hôte.

L'équivalence est prouvée contre la lecture par agent de l'interface (qui
appelle `items`) sur une base migrée : mêmes lots non terminaux, même dernière
activité (lots fermés compris, #9968 : une mise à jour d'un lot en attente ne
compte que si son auteur est le titulaire), même troncature à `limit`.

#10755 : la projection PostgreSQL complète borne la troncature sur les lots
NON TERMINAUX — un long historique fermé ne masque plus l'unique lot ouvert
ni son réveil. Le repli `items`, lui, reste réellement tronqué sur tous les
états : son `open` None est conservé et documenté comme inconnu.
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
        # #56207 : `planned_start` et `type` sont projetés (le lot 1 porte la
        # date 2026-01-01) et le repli les lit par `planned_starts` : même
        # résultat exact que la projection agrégée.
        by_id = {lot['id']: lot for lot in aggregate['a1']['open']}
        self.assertEqual(by_id[1]['planned_start'], '2026-01-01')
        self.assertTrue(all(lot['planned_start'] is None
                            for ident, lot in by_id.items() if ident != 1))
        self.assertTrue(all(lot['type'] == 'evolution'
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

    def test_10755_closed_history_does_not_hide_the_single_open_lot(self):
        """R3 : 1 022 lots clos et un seul lot ouvert, avec son réveil.

        AG2 (17/12) : mesh-design cumulait 1 022 lots clos abandonnés et un
        seul lot `build` porteur d'un réveil. `count(*) < limit` comptait les
        clos AVANT le filtre d'état : `open` valait None, la carte de l'hôte
        restait `unknown` (« agent/lot activity unreadable ») et le réveil
        n'était jamais lu.
        """
        self.fill(
            "INSERT INTO work_items"
            " (id, title, type, state, assignee, updated_at, close_reason)"
            " SELECT g, 'lot ' || g, 'evolution', 'closed', 'a1',"
            "        to_timestamp(g), 'abandoned'"
            " FROM generate_series(1, 1022) g")
        self.lot(1023, 'a1', 'build', 1.0, wake=1234.0)

        out = self.store.activity(['a1'])
        self.assertEqual(out['a1']['latest_updated_ts'], 1022.0)
        self.assertEqual(out['a1']['open'], [{
            'id': 1023, 'state': 'build', 'assignee': 'a1',
            'type': 'evolution', 'planned_start': None, 'wake_ts': 1234.0,
            'wake_claim_ts': None, 'external_claim_session': None,
            'updated_ts': 1.0, 'activity_ts': 1.0,
            'started_ts': None, 'assigned_ts': None, 'holder_ts': None,
            'branch': None}])
        # Le repli reste réellement tronqué sur tous les états : ses 2 lignes
        # sont des clos, le lot ouvert n'y figure pas et `open` reste inconnu.
        # La projection complète, elle, connaît le décompte exact.
        fallback = interface.WorkItems.activity(self.store, ['a1'], limit=2)
        self.assertEqual(fallback['a1']['latest_updated_ts'], 1022.0)
        self.assertIsNone(fallback['a1']['open'])

    def test_10755_limit_counts_non_terminal_lots_and_keeps_wakes(self):
        self.fill(
            "INSERT INTO work_items"
            " (id, title, type, state, assignee, updated_at, close_reason)"
            " SELECT g, 'lot ' || g, 'evolution', 'closed', 'a1',"
            "        to_timestamp(g), 'abandoned'"
            " FROM generate_series(1, 10) g")
        self.lot(20, 'a1', 'build', 20.0, wake=2020.0)
        self.lot(21, 'a1', 'qa', 21.0)
        self.lot(22, 'a1', 'blocked', 22.0, wake=3030.0)

        # 3 lots non terminaux pour limit=3 : la lecture est tronquée, même
        # avec de l'historique fermé en plus, et le maximum global reste lu.
        bounded = self.store.activity(['a1'], limit=3)
        self.assertIsNone(bounded['a1']['open'])
        self.assertEqual(bounded['a1']['latest_updated_ts'], 22.0)
        # À limit=4, les 3 non terminaux sont rendus complets : réveils
        # conservés, closes absents.
        complete = self.store.activity(['a1'], limit=4)
        self.assertEqual(
            [(lot['id'], lot['wake_ts']) for lot in complete['a1']['open']],
            [(22, 3030.0), (21, None), (20, 2020.0)])
        self.assertEqual(complete['a1']['latest_updated_ts'], 22.0)

    def test_10755_history_only_keeps_recent_activity_and_empty_open(self):
        self.fill(
            "INSERT INTO work_items"
            " (id, title, type, state, assignee, updated_at, close_reason)"
            " SELECT g, 'lot ' || g, 'evolution', 'closed', 'a1',"
            "        to_timestamp(g), 'abandoned'"
            " FROM generate_series(1, 1000) g")
        self.lot(1001, 'a1', 'closed', 9000.0, close_reason='abandoned')

        out = self.store.activity(['a1'])
        self.assertEqual(out['a1']['latest_updated_ts'], 9000.0)
        self.assertEqual(out['a1']['open'], [])
        # Le repli sur 2 lignes est tronqué (il lit des clos) : `open` reste
        # None et ne doit jamais devenir un « aucun ouvert ».
        fallback = interface.WorkItems.activity(self.store, ['a1'], limit=2)
        self.assertEqual(fallback['a1']['latest_updated_ts'], 9000.0)
        self.assertIsNone(fallback['a1']['open'])

    def test_10755_default_limit_bounds_thousand_non_terminal_lots(self):
        self.lot(1, 'a1', 'closed', 5000.0, close_reason='abandoned')
        self.fill(
            "INSERT INTO work_items"
            " (id, title, type, state, assignee, updated_at)"
            " SELECT g, 'lot ' || g, 'evolution', 'build', 'a1',"
            "        to_timestamp(g)"
            " FROM generate_series(1000, 1999) g")
        out = self.store.activity(['a1'])
        self.assertIsNone(out['a1']['open'])
        self.assertEqual(out['a1']['latest_updated_ts'], 5000.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
