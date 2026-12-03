# SPDX-License-Identifier: AGPL-3.0-only
"""#9696 : `release_check` ne retient plus la vidange d'un hôte au repos pour
des lots sans travail d'auteur dû.

AG3 le 02/12 : `host drain` refusé deux fois (#9678, #9694), seuls des lots
validated en attente de paquet d'agents placés. La lecture par lot est
`lot_sessions.actionable` (la file de reprise de l'exécuteur) ; un lot build,
un agent en tour ou à bail sur un lot actif, ou une lecture illisible retient
toujours la vidange ; le réveil (`return_targets`) est inchangé. Le bail d'un
runner au repos sur un lot validated ne retient rien (#8536, avis cx2)."""
from __future__ import annotations

import dataclasses
import unittest

from ameesh import host_lifecycle, host_release, storage

from .test_l165_prise_lots import _Lots

AG3 = 'ameesh-agents-3'


def agent(name, **over):
    return dict(dict(name=name, host=AG3, admitted_hosts=[AG3], mode='execute',
                     status='idle', actionable_lots=0, unread=0, lease_live=False,
                     turn_started_ts=None, session_lot_state=None), **over)


def check(listing, lots, due):
    return host_release.release_check(AG3, listing, lots, controls={}, holds={}, due=due)


class ReleaseCheckAuthorWorkTest(unittest.TestCase):
    def test_only_validated_lots_of_placed_agents_leave_the_host_drainable(self):
        listing = [agent('impl-13'), agent('impl-15')]
        lots = [dict(id=9678, state='validated', assignee='impl-13', title='a'),
                dict(id=9694, state='validated', assignee='impl-15', title='b')]
        out = check(listing, lots, {'impl-13': set(), 'impl-15': set()})
        self.assertTrue(out['ok'])
        self.assertEqual(out['blockers'], [])
        self.assertEqual([l['id'] for l in out['waiting']], [9678, 9694])
        self.assertEqual(out['return_targets'], [])
        text = host_release.release_check_text(out)
        self.assertIn('#9678 validated', text)
        self.assertNotIn('avant la vidange', text)

    def test_a_due_lot_still_holds_the_drain(self):
        listing = [agent('impl-13'), agent('impl-15', actionable_lots=1)]
        lots = [dict(id=9678, state='validated', assignee='impl-13', title='a'),
                dict(id=9700, state='build', assignee='impl-15', title='c')]
        out = check(listing, lots, {'impl-13': set(), 'impl-15': {9700}})
        self.assertFalse(out['ok'])
        self.assertEqual([l['id'] for l in out['blockers']], [9700])
        self.assertEqual([l['id'] for l in out['waiting']], [9678])
        self.assertIn('avant la vidange', host_release.release_check_text(out))

    def test_the_decision_is_per_lot(self):
        # same agent, a qa lot owing a fix and a qa lot waiting on its reviewers
        lots = [dict(id=1, state='qa', assignee='impl-15', title='fix due'),
                dict(id=2, state='qa', assignee='impl-15', title='reviewers'),
                dict(id=3, state='build', assignee='impl-15', title='dependency')]
        out = check([agent('impl-15', actionable_lots=1)], lots, {'impl-15': {1}})
        self.assertEqual([l['id'] for l in out['blockers']], [1])
        self.assertEqual([l['id'] for l in out['waiting']], [2, 3])

    def test_unreadable_or_absent_reading_holds_every_open_lot(self):
        lot = [dict(id=4, state='validated', assignee='impl-15', title='v')]
        self.assertFalse(check([agent('impl-15')], lot, {'impl-15': None})['ok'])
        self.assertFalse(check([agent('impl-15')], lot, {})['ok'])
        self.assertFalse(check([agent('impl-15')], lot, None)['ok'])

    def test_a_resting_lease_on_a_validated_lot_holds_nothing(self):
        lot = [dict(id=4, state='validated', assignee='impl-15', title='v')]
        row = agent('impl-15', lease_live=True, session_lot_state='validated',
                    session_work_item='4')
        self.assertTrue(check([row], lot, {'impl-15': set()})['ok'])

    def test_a_turn_or_a_lease_on_an_active_lot_holds_any_open_lot(self):
        lot = [dict(id=4, state='validated', assignee='impl-15', title='v')]
        due = {'impl-15': set()}
        self.assertFalse(check([agent('impl-15', turn_started_ts=1.0)], lot, due)['ok'])
        self.assertFalse(check([agent('impl-15', status='working')], lot, due)['ok'])
        self.assertFalse(check([agent('impl-15', lease_live=True,
                                      session_lot_state='build')], lot, due)['ok'])

    def test_done_and_unplaced_lots_are_ignored(self):
        listing = [agent('impl-15'), dict(agent('ailleurs'), host='ameesh-agents-1')]
        lots = [dict(id=5, state='merged', assignee='impl-15', title='m'),
                dict(id=6, state='build', assignee='ailleurs', title='b')]
        out = check(listing, lots, {'impl-15': set()})
        self.assertEqual((out['ok'], out['blockers'], out['waiting']), (True, [], []))

    def test_author_due_lots_maps_a_failed_reading_to_doubt(self):
        class Sessions:
            def actionable(self, name):
                if name == 'casse':
                    raise RuntimeError('lecture')
                return [{'id': 7}, {'id': None}]

        class Store:
            lot_sessions = Sessions()

        listing = [agent('ok'), agent('casse'), dict(agent('loin'), host='autre')]
        self.assertEqual(host_release.author_due_lots(Store(), listing, AG3),
                         {'ok': {7}, 'casse': None})


class DrainValidatedTest(_Lots):
    """La condition de fin, sur la vraie lecture (`host drain`)."""

    def setUp(self):
        super().setUp()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})

    def drain(self, host):
        return host_lifecycle.drain(self.cfg, self.db, host, duration=7200,
                                    actor="human:test")

    def mode(self, host):
        rows = self.db.query("SELECT mode FROM host_lifecycle WHERE host = %s", (host,))
        return rows[0]["mode"] if rows else None

    def test_validated_only_drains_and_build_refuses(self):
        self.agent("worker", team="ameesh", host="vm")
        lot = self.lot("en attente de paquet", app="ameesh", assignee="worker")
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (lot["id"],))
        self.drain("vm")
        self.assertEqual(self.mode("vm"), "draining")

        self.agent("builder", team="ameesh", host="vm2")
        build = self.lot("en cours", app="ameesh", assignee="builder")
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (build["id"],))
        with self.assertRaises(ValueError) as caught:
            self.drain("vm2")
        self.assertIn("#%s" % build["id"], str(caught.exception))
        self.assertIsNone(self.mode("vm2"))

    def test_build_waiting_on_an_open_dependency_does_not_hold(self):
        self.agent("worker", team="ameesh", host="vm")
        amont = self.lot("amont", app="ameesh", assignee="human:proprio")
        lot = self.lot("attend amont", app="ameesh", assignee="worker")
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s", (lot["id"],))
        storage.of(self.db).work_dependencies.add(lot["id"], amont["id"], actor="test")
        self.drain("vm")
        self.assertEqual(self.mode("vm"), "draining")


if __name__ == '__main__':
    unittest.main()
