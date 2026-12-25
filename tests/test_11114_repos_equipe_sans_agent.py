# SPDX-License-Identifier: AGPL-3.0-only
"""#11114 : n'est « travail prêt » pour le repos du mesh que ce que la prise
pourrait attribuer.

Le drainage d'AG2 était refusé (« 1 ready lot(s) waiting ») par un panier
d'une équipe sans agent réveillable (#3900). Un panier d'équipe sans agent, un
lot réservé à un exécutant externe et un lot tenu par un hold de pilote ne
tiennent plus le repos ; un lot prenable le tient toujours, et une lecture en
échec garde tout compté.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import backlog, host_idle, host_release

NOW = 1_000_000.0
AGENTS = [dict(name='impl-1', projects=['ameesh']),
          # un agent retiré ou éphémère n'arme pas son équipe
          dict(name='old', projects=['liquichain'], retired_ts=1.0),
          dict(name='tmp', projects=['liquichain'], ephemeral=True)]


def store(*, lots=(), baskets=(), listing=AGENTS):
    work = NS(backlog=mock.Mock(return_value=list(baskets)))
    operations = NS(open_lots_activity=mock.Mock(return_value=[]),
                    listing=mock.Mock(return_value=list(listing)))
    return NS(work=work, operations=operations), list(lots)


class ViewStartableTest(unittest.TestCase):
    def startable(self, *, lots=(), baskets=(), holds=None, holds_error=False,
                  listing=AGENTS):
        st, lots = store(lots=lots, baskets=baskets, listing=listing)

        def read_holds(db, rows, *, cfg=None):
            if holds_error:
                raise RuntimeError('holds')
            return dict(holds or {})
        with mock.patch.object(host_idle.storage, 'of', return_value=st), \
                mock.patch('ameesh.storage.of', return_value=st), \
                mock.patch.object(host_release, 'startable_unassigned_lots',
                                  return_value=lots), \
                mock.patch.object(backlog, '_take_holds', side_effect=read_holds):
            got = host_idle.view_startable(None, NOW)()
        return None if got is None else [int(item['id']) for item in got]

    def test_basket_of_a_team_without_wakeable_agent_does_not_wait(self):
        self.assertEqual(self.startable(
            baskets=[dict(id=3900, app='liquichain'), dict(id=9, app='ameesh')]),
            [9])

    def test_external_executor_lot_does_not_wait(self):
        self.assertEqual(self.startable(lots=[
            dict(id=1, app='ameesh', external_executor='bureau'),
            dict(id=2, app='ameesh')]), [2])

    def test_held_lot_does_not_wait(self):
        self.assertEqual(self.startable(
            lots=[dict(id=1, app='ameesh'), dict(id=2, app='ameesh')],
            holds={1: dict(since=NOW - 60)}), [2])

    def test_expired_hold_wake_lets_the_lot_wait(self):
        self.assertEqual(self.startable(
            lots=[dict(id=1, app='ameesh', wake_ts=NOW - 10)],
            holds={1: dict(since=NOW - 60)}), [1])

    def test_takeable_lot_and_unknown_project_still_wait(self):
        self.assertEqual(self.startable(lots=[dict(id=1, app='ameesh'),
                                              dict(id=2, app='')]), [1, 2])

    def test_unreadable_filter_keeps_everything_counted(self):
        self.assertEqual(self.startable(
            baskets=[dict(id=3900, app='liquichain')], holds_error=True), [3900])


class MeshRestBlockerTest(unittest.TestCase):
    def blocker(self, **kw):
        st, lots = store(**kw)
        with mock.patch.object(host_idle.storage, 'of', return_value=st), \
                mock.patch('ameesh.storage.of', return_value=st), \
                mock.patch.object(host_release, 'startable_unassigned_lots',
                                  return_value=lots), \
                mock.patch.object(backlog, '_take_holds', return_value={}):
            return host_release._mesh_rest_blocker(
                None, mock.Mock(), [], listing=[], readings={}, controls={},
                now=NOW) or ''

    def test_unstaffed_basket_no_longer_holds_the_rest(self):
        self.assertNotIn('ready lot', self.blocker(
            baskets=[dict(id=3900, app='liquichain')]))

    def test_takeable_lot_still_holds_the_rest(self):
        self.assertEqual(self.blocker(lots=[dict(id=1, app='ameesh')]),
                         'mesh not at rest: 1 ready lot(s) waiting')


if __name__ == '__main__':
    unittest.main()
