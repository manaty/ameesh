# SPDX-License-Identifier: AGPL-3.0-only
"""#9912 : panier de relecture de #8029.

(1) Un panier prêt (`work.backlog`, #8119) est du travail qui attend : il
garde le repos ordinaire, comme il interdit le sommeil de `file_decoupage`.
(2) Les routes épuisées sont lues une fois par vue, pas une fois par hôte.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import file_decoupage, host_idle, host_release, mechanics

REST = 600


def store(*, backlog=(), backlog_error=False):
    def read(**kw):
        if backlog_error:
            raise RuntimeError('backlog')
        assert kw == dict(open_only=True, limit=200, ready_only=True), kw
        return list(backlog)
    work = NS(backlog=mock.Mock(side_effect=read))
    operations = NS(open_lots_activity=mock.Mock(return_value=[]))
    return NS(work=work, operations=operations)


class ViewStartableTest(unittest.TestCase):
    def startable(self, st, lots=()):
        with mock.patch.object(host_idle.storage, 'of', return_value=st), \
                mock.patch.object(host_release, 'startable_unassigned_lots',
                                  return_value=list(lots)) as lots_read:
            fn = host_idle.view_startable(None, 1000)
            return fn(), fn(), lots_read

    def test_ready_baskets_are_waiting_work(self):
        st = store(backlog=[dict(id=9, app='ameesh')])
        first, again, lots_read = self.startable(st, [dict(id=1, app='utc')])
        self.assertEqual([r['id'] for r in first], [1, 9])
        self.assertIs(again, first)
        lots_read.assert_called_once()
        st.work.backlog.assert_called_once()

    def test_unreadable_backlog_is_doubt(self):
        first, again, _ = self.startable(store(backlog_error=True))
        self.assertIsNone(first)
        self.assertIsNone(again)

    def test_a_ready_basket_keeps_the_ordinary_rest(self):
        st = store(backlog=[dict(id=9, app='ameesh')])
        members = [dict(name='a', projects=['ameesh'])]
        with mock.patch.object(host_idle.storage, 'of', return_value=st), \
                mock.patch.object(host_release, 'startable_unassigned_lots',
                                  return_value=[]), \
                mock.patch.object(mechanics, 'configured',
                                  return_value=NS(veille_repos_epuise_s=REST)), \
                mock.patch.object(file_decoupage, 'exhausted_projects',
                                  return_value={'ameesh'}):
            self.assertIsNone(host_idle.exhausted_rest(
                None, None, members, host_idle.view_startable(None, 1000)))
            # a basket of a project the host does not serve changes nothing
            st.work.backlog.side_effect = lambda **kw: [dict(id=9, app='utc')]
            self.assertEqual(host_idle.exhausted_rest(
                None, None, members, host_idle.view_startable(None, 1000)), REST)


class ViewExhaustedTest(unittest.TestCase):
    def test_each_project_is_read_once_per_view(self):
        calls = []

        def read(db, projects):
            calls.append(list(projects))
            return {p for p in projects if p != 'nexlink'}
        with mock.patch.object(file_decoupage, 'exhausted_projects', side_effect=read):
            fn = host_idle.view_exhausted(None)
            self.assertEqual(fn(['ameesh', 'nexlink']), {'ameesh'})
            self.assertEqual(fn(['ameesh']), {'ameesh'})
            self.assertEqual(fn(['ameesh', 'utc']), {'ameesh', 'utc'})
        self.assertEqual(calls, [['ameesh', 'nexlink'], ['utc']])

    def test_a_failed_read_stays_doubt_for_the_view(self):
        with mock.patch.object(file_decoupage, 'exhausted_projects',
                               side_effect=[None, {'utc'}]) as read:
            fn = host_idle.view_exhausted(None)
            self.assertIsNone(fn(['ameesh']))
            self.assertIsNone(fn(['ameesh']))
            self.assertEqual(fn(['utc']), {'utc'})
            self.assertIsNone(fn(['ameesh', 'utc']))
        self.assertEqual(read.call_count, 2)

    def test_exhausted_rest_uses_the_view_cache(self):
        members = [dict(name='a', projects=['ameesh'])]
        with mock.patch.object(mechanics, 'configured',
                               return_value=NS(veille_repos_epuise_s=REST)), \
                mock.patch.object(file_decoupage, 'exhausted_projects',
                                  return_value={'ameesh'}) as read:
            fn = host_idle.view_exhausted(None)
            for _host in range(3):
                self.assertEqual(host_idle.exhausted_rest(
                    None, None, members, lambda: [], fn), REST)
        read.assert_called_once()


if __name__ == '__main__':
    unittest.main()
