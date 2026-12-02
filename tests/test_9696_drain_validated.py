# SPDX-License-Identifier: AGPL-3.0-only
"""#9696 : `release_check` ne retient plus la vidange d'un hôte au repos pour
des lots sans travail d'auteur dû.

AG3 le 02/12 : `host drain` refusé deux fois (#9678, #9694), seuls des lots
validated en attente de paquet d'agents placés. Un lot build, un lot qa à geste
dû ou un agent en tour/bail retient toujours la vidange ; le réveil
(`return_targets`) est inchangé."""
from __future__ import annotations

import unittest

from ameesh import host_release

AG3 = 'ameesh-agents-3'


def agent(name, **over):
    return dict(dict(name=name, host=AG3, admitted_hosts=[AG3], mode='execute',
                     status='idle', actionable_lots=0, unread=0, lease_live=False,
                     turn_started_ts=None), **over)


def check(listing, lots):
    return host_release.release_check(AG3, listing, lots, controls={}, holds={})


class ReleaseCheckAuthorWorkTest(unittest.TestCase):
    def test_only_validated_lots_of_placed_agents_leave_the_host_drainable(self):
        listing = [agent('impl-13'), agent('impl-15')]
        lots = [dict(id=9678, state='validated', assignee='impl-13', title='a'),
                dict(id=9694, state='validated', assignee='impl-15', title='b')]
        out = check(listing, lots)
        self.assertTrue(out['ok'])
        self.assertEqual(out['blockers'], [])
        self.assertEqual([l['id'] for l in out['waiting']], [9678, 9694])
        self.assertEqual(out['return_targets'], [])
        text = host_release.release_check_text(out)
        self.assertIn('#9678 validated', text)
        self.assertNotIn('avant la vidange', text)

    def test_a_build_lot_still_holds_the_drain(self):
        listing = [agent('impl-13'), agent('impl-15', actionable_lots=1)]
        lots = [dict(id=9678, state='validated', assignee='impl-13', title='a'),
                dict(id=9700, state='build', assignee='impl-15', title='c')]
        out = check(listing, lots)
        self.assertFalse(out['ok'])
        self.assertEqual([l['id'] for l in out['blockers']], [9700])
        self.assertEqual([l['id'] for l in out['waiting']], [9678])
        self.assertIn('avant la vidange', host_release.release_check_text(out))

    def test_intake_lot_holds_even_without_actionable_count(self):
        out = check([agent('impl-15')],
                    [dict(id=1, state='intake', assignee='impl-15', title='x')])
        self.assertEqual([l['id'] for l in out['blockers']], [1])

    def test_external_waits_do_not_hold(self):
        lots = [dict(id=1, state='waiting_human', assignee='impl-15', title='h'),
                dict(id=2, state='blocked', assignee='impl-15', title='d')]
        out = check([agent('impl-15')], lots)
        self.assertTrue(out['ok'])
        self.assertEqual([l['id'] for l in out['waiting']], [1, 2])

    def test_qa_holds_while_the_author_owes_a_gesture(self):
        lot = [dict(id=3, state='qa', assignee='impl-15', title='q')]
        # freeze missing or fix due: counted in actionable_lots
        self.assertFalse(check([agent('impl-15', actionable_lots=1)], lot)['ok'])
        # waiting for its reviewers: nothing owed by the author
        self.assertTrue(check([agent('impl-15', actionable_lots=0)], lot)['ok'])
        # no count read: doubt, the lot holds
        row = agent('impl-15')
        del row['actionable_lots']
        self.assertFalse(check([row], lot)['ok'])

    def test_a_live_turn_or_lease_holds_any_open_lot(self):
        lot = [dict(id=4, state='validated', assignee='impl-15', title='v')]
        self.assertFalse(check([agent('impl-15', lease_live=True)], lot)['ok'])
        self.assertFalse(check([agent('impl-15', turn_started_ts=1.0)], lot)['ok'])

    def test_done_and_unplaced_lots_are_ignored(self):
        listing = [agent('impl-15'),
                   dict(agent('ailleurs'), host='ameesh-agents-1')]
        lots = [dict(id=5, state='merged', assignee='impl-15', title='m'),
                dict(id=6, state='build', assignee='ailleurs', title='b')]
        out = check(listing, lots)
        self.assertEqual((out['ok'], out['blockers'], out['waiting']), (True, [], []))


if __name__ == '__main__':
    unittest.main()
