# SPDX-License-Identifier: AGPL-3.0-only
"""#9961 : un réveil programmé d'un lot d'agent placé, échu dans la fenêtre
de vidange, retient l'hôte (#9721 essai 3, AG2 le 07/12).

#5465 (build, ameesh-cx1 placé sur AG2) attendait autrui avec un réveil à
08:00Z ; `release_check` le classait « sans retenue » (#9696) alors que
`host_idle.project` passe busy dès `wake_ts < now + idle_after_s` et que
`wake_due` rappelle l'hôte. La garde lit la même règle (`wake_holds`) sur
la fenêtre demandée + `idle_after_s`."""
from __future__ import annotations

import unittest

from ameesh import host_idle, host_release

AG2 = 'ameesh-agents-2'
NOW = 1796626560.0  # 2026-12-07 06:56Z
IDLE = 1800.0


def agent(name, **over):
    return dict(dict(name=name, host=AG2, admitted_hosts=[AG2], mode='execute',
                     status='idle', actionable_lots=0, unread=0, lease_live=False,
                     turn_started_ts=None, session_lot_state=None), **over)


def check(lots, *, duration=7200):
    return host_release.release_check(
        AG2, [agent('ameesh-cx1')], lots, controls={}, holds={},
        due={'ameesh-cx1': set()},
        wake_until=host_release.drain_wake_until(NOW, duration, IDLE))


def lot(wake_ts, state='build', ident=5465):
    return dict(id=ident, state=state, assignee='ameesh-cx1', title='réveil quotidien',
                wake_ts=wake_ts)


class ReleaseCheckWakeTest(unittest.TestCase):
    def test_a_wake_inside_the_window_holds_and_is_named(self):
        wake = NOW + 3840  # 08:00Z, inside 2h + idle_after
        out = check([lot(wake)])
        self.assertFalse(out['ok'])
        self.assertEqual(out['waiting'], [])
        [blocker] = out['blockers']
        self.assertEqual((blocker['id'], blocker['assignee'], blocker['wake_ts']),
                         (5465, 'ameesh-cx1', wake))
        text = host_release.release_check_text(out)
        self.assertIn('#5465', text)
        self.assertIn('ameesh-cx1', text)
        self.assertIn('2026-12-07 08:00Z', text)
        self.assertIn('choisir une fenêtre après ce réveil ou le déplacer', text)
        self.assertNotIn('sans retenue', text)

    def test_a_wake_beyond_the_window_still_waits_without_holding(self):
        out = check([lot(NOW + 7200 + IDLE + 60)])
        self.assertTrue(out['ok'])
        self.assertEqual([l['id'] for l in out['waiting']], [5465])
        self.assertNotIn('wake_ts', out['waiting'][0])
        self.assertIn('sans retenue (#9696) : #5465 build',
                      host_release.release_check_text(out))

    def test_the_requested_window_decides(self):
        wake = NOW + 5 * 3600
        self.assertTrue(check([lot(wake)])['ok'])
        self.assertFalse(check([lot(wake)], duration=8 * 3600)['ok'])

    def test_a_past_unconsumed_wake_holds(self):
        self.assertFalse(check([lot(NOW - 3600)])['ok'])

    def test_a_done_lot_is_ignored(self):
        for state in host_idle.DONE:
            out = check([lot(NOW + 600, state=state)])
            self.assertTrue(out['ok'], state)
            self.assertEqual(out['waiting'], [], state)

    def test_without_a_window_the_reading_is_unchanged(self):
        out = host_release.release_check(
            AG2, [agent('ameesh-cx1')], [lot(NOW + 600)], controls={}, holds={},
            due={'ameesh-cx1': set()})
        self.assertTrue(out['ok'])

    def test_same_rule_as_the_idle_projection(self):
        # the projection's busy edge is the guard's rule over a shorter window
        self.assertTrue(host_idle.wake_holds(lot(NOW + IDLE - 1), NOW + IDLE))
        self.assertFalse(host_idle.wake_holds(lot(NOW + IDLE), NOW + IDLE))
        self.assertFalse(host_idle.wake_holds(lot(None), NOW + IDLE))
        self.assertEqual(host_release.drain_wake_until(NOW, None, IDLE),
                         NOW + host_release.DRAIN_WINDOW_S + IDLE)


if __name__ == '__main__':
    unittest.main()
