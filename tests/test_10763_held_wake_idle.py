# SPDX-License-Identifier: AGPL-3.0-only
"""#10763: un réveil sous hold ne retient ni ne réveille l'hôte.

AG1 (burst) est restée allumée 24 h sur 24 : codex1 réarmait chaque heure un
réveil sur #10706, un lot `intake` sous son propre hold en attente de #10529.
Chaque tour relançait l'hystérésis ; `wake_holds` marquait l'hôte `busy` de
:42 à :12 et `wake_due` le rappelait dans l'horizon de 15 min, si bien que
30 min de repos n'étaient jamais acquis. Un réveil de lot sous hold est un
sondage de son détenteur : il ne compte pas comme travail de l'hôte. #2466
continue de livrer le réveil quand l'hôte tourne.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import host_idle, host_release, storage, vm_adapter as vm

NOW = 10000
IDLE = 1800.0


def reading(**extra):
    return dict(dict(sampled_ts=NOW, turns_in_progress=0, cpu_count=8,
                     mem_total_bytes=16000, mem_available_bytes=12000,
                     app_cpu=0.25,
                     cgroup={'container': False, 'limits_readable': True}),
                **extra)


def history():
    return [reading(sampled_ts=t) for t in range(7600, NOW + 1, 60)]


def agent(**extra):
    return dict(dict(name='codex1', host='ag1', status='idle', lease_live=True,
                     session_lot_state=None, actionable_lots=0, unread=0,
                     passive_unread=0, status_since_ts=NOW - 3600,
                     last_turn_ts=NOW - 3600), **extra)


def held_lot(**extra):
    # Wake ten minutes away (inside both the 30-min rest and 15-min wake
    # horizons), hold posed before it: still blocking at NOW. The reduced
    # `work.activity` projection carries `type`/planned_start/claims (#56207,
    # #10759); keep the fixture shape real so its contribution is provable.
    return dict(dict(id=10706, state='intake', assignee='codex1',
                     type='evolution', planned_start=None, wake_ts=NOW + 600,
                     wake_claim_ts=None, external_claim_session=None,
                     updated_ts=NOW - 3600), **extra)


class HeldWakeProjectionTest(unittest.TestCase):
    def project(self, *, agents=None, lots=(), holds=None, **kw):
        return host_idle.project(
            reading(), history(),
            [agent()] if agents is None else agents, list(lots),
            now=NOW, idle_after_s=IDLE, holds=holds, **kw)

    def test_held_lot_near_wake_no_longer_keeps_the_host_busy(self):
        lot = held_lot()
        hold = {10706: {'since': NOW - 100}}
        # Without the hold the near wake requires the host, as before.
        self.assertEqual(self.project(lots=[lot])['state'], 'busy')
        self.assertEqual(self.project(lots=[lot], holds=hold)['state'], 'idle')

    def test_held_lot_far_wake_and_poll_only_are_idle(self):
        hold = {10706: {'since': NOW - 100}}
        for delay in (60, 1799, 3600):
            with self.subTest(delay=delay):
                lot = held_lot(wake_ts=NOW + delay)
                self.assertEqual(self.project(lots=[lot], holds=hold)['state'],
                                 'idle')

    def test_a_due_or_passed_wake_does_not_release_the_hold(self):
        # #10763: the hold of `active_holds` lasts until its lift or a state
        # change. A wake that fell due while the host was draining is not
        # consumed and does not turn the parked lot into work.
        hold = {10706: {'since': NOW - 100}}
        for wake in (NOW - 50, NOW - 3600, NOW, NOW + 600):
            with self.subTest(wake=wake):
                self.assertEqual(self.project(
                    lots=[held_lot(wake_ts=wake)], holds=hold)['state'], 'idle')
        # Lifted hold: the past due wake is work again.
        self.assertEqual(self.project(
            lots=[held_lot(wake_ts=NOW - 50)], holds={})['state'], 'busy')
        # An active lot counted by the aggregate `actionable_lots` (SQL reads
        # its wake as due) is subtracted while parked.
        worker = agent(actionable_lots=1)
        self.assertEqual(self.project(
            agents=[worker], lots=[held_lot(wake_ts=NOW - 50)],
            holds=hold)['state'], 'idle')
        self.assertEqual(self.project(agents=[worker],
                                      lots=[held_lot(wake_ts=NOW - 50)])['state'],
                         'busy')

    def test_pending_passive_notify_does_not_keep_the_host_busy(self):
        # The audit suspected pending notify; passive unread (ack, cc, ...)
        # is not a work condition and never held AG1 (#8536).
        notify = agent(passive_unread=7, has_pending_prompt=False)
        self.assertEqual(self.project(agents=[notify], lots=[])['state'], 'idle')

    def test_held_session_lot_wake_does_not_reserve_or_keep_the_host(self):
        lot = held_lot(state='build', wake_ts=NOW + 60)
        worker = agent(session_work_item='10706', session_lot_state='build')
        out = self.project(agents=[worker], lots=[lot],
                           holds={10706: {'since': NOW - 100}})
        self.assertEqual((out['state'], out['leases']), ('idle', 0))


class HeldWakeReadTest(unittest.TestCase):
    def test_open_lot_with_active_hold_is_returned(self):
        lot = held_lot()
        events = [dict(id=1, work_item_id=10706, state='intake', actor='codex1',
                       note='hold: base #10529 validée, réveil horaire',
                       created_ts=NOW - 100)]
        store = mock.Mock()
        store.progress.lot_hold_events.return_value = events
        with mock.patch.object(storage, 'of', return_value=store), \
                mock.patch('ameesh.assignments.is_orchestrator', return_value=False):
            self.assertEqual(host_idle.held_lots('db', [lot]), {10706})
            # Parked whatever its scheduled wake: none, future, due or past.
            for wake in (None, NOW + 600, NOW - 50, NOW - 3600):
                self.assertEqual(host_idle.held_lots(
                    'db', [dict(lot, wake_ts=wake)]), {10706})
            # Lifted hold: no longer parked.
            store.progress.lot_hold_events.return_value = events + [
                dict(id=2, work_item_id=10706, state='intake', actor='codex1',
                     note='unhold: repris', created_ts=NOW - 50)]
            self.assertEqual(host_idle.held_lots('db', [lot]), set())
            # A real state transition ends the hold too.
            store.progress.lot_hold_events.return_value = events + [
                dict(id=3, work_item_id=10706, state='build', actor='codex1',
                     note='', created_ts=NOW - 50)]
            self.assertEqual(host_idle.held_lots('db', [lot]), set())


class HeldWakeAdapterTest(unittest.TestCase):
    def setUp(self):
        self.control = dict(host='ag1', mode='draining', claims_open=False)
        self.controls = {'ag1': self.control, 'hub': {'host': 'hub',
                                                     'mode': 'available'}}
        self.listing = [dict(name='codex1', host='ag1',
                             admitted_hosts=['ag1'], releve='hote',
                             mode='execute', status='idle', actionable_lots=0,
                             unread=0, has_pending_prompt=False)]
        self.lots = [held_lot()]
        self.args = dict(now=NOW, horizon=900, target={})

    def due(self, **extra):
        return vm.wake_due('ag1', self.control, self.listing, self.lots,
                           self.controls, {}, **dict(self.args, **extra))

    def test_wake_due_ignores_the_parked_lots_wake(self):
        self.assertTrue(self.due())
        self.assertFalse(self.due(held_lots={10706}))

    def test_return_targets_still_wake_for_real_work(self):
        # The hold only exempts its own wake; mail still wakes the host.
        self.listing[0]['unread'] = 1
        self.assertTrue(self.due(held_lots={10706}))
        self.listing[0]['unread'] = 0
        # And a non-held scheduled wake still wakes.
        self.lots = [held_lot(id=20000)]
        self.assertTrue(self.due(held_lots={10706}))

    def test_release_check_ignores_the_parked_lots_wake(self):
        until = host_release.drain_wake_until(NOW, 7200, IDLE)
        due = {'codex1': set()}
        held = host_release.release_check(
            'ag1', self.listing, self.lots, controls={}, holds={}, due=due,
            wake_until=until, held_lots={10706})
        self.assertTrue(held['ok'])
        self.assertEqual([l['id'] for l in held['waiting']], [10706])
        self.assertNotIn('wake_ts', held['waiting'][0])
        unheld = host_release.release_check(
            'ag1', self.listing, self.lots, controls={}, holds={}, due=due,
            wake_until=until)
        self.assertFalse(unheld['ok'])
        self.assertEqual(unheld['blockers'][0]['id'], 10706)

    def test_parked_lot_does_not_hold_through_due_or_lease(self):
        # The runner resume queue may still list the lot (its SQL hold
        # reading differs from `active_holds`), and a resting runner may hold
        # its session lease on it: neither wakes nor holds the drain.
        lot = held_lot(wake_ts=NOW - 50)
        due = {'codex1': {10706}}
        parked = host_release.release_check(
            'ag1', self.listing, [lot], controls={}, holds={}, due=due,
            wake_until=NOW + 9000, held_lots={10706})
        self.assertTrue(parked['ok'])
        self.assertEqual([l['id'] for l in parked['waiting']], [10706])
        unheld = host_release.release_check(
            'ag1', self.listing, [lot], controls={}, holds={}, due=due,
            wake_until=NOW + 9000)
        self.assertFalse(unheld['ok'])
        # The same due lot in return_targets: woken without the parked
        # filter, ignored with it.
        self.lots = [lot]
        self.assertTrue(self.due(due=due))
        self.assertFalse(self.due(due=due, held_lots={10706}))
        # Resting lease on the parked session lot: not a busy author.
        leased = dict(self.listing[0], lease_live=True,
                      session_work_item='10706', session_lot_state='intake')
        self.lots = [held_lot(state='intake')]
        check = host_release.release_check(
            'ag1', [leased], self.lots, controls={}, holds={}, due={'codex1': set()},
            wake_until=None, held_lots={10706})
        self.assertTrue(check['ok'])
        check_unheld = host_release.release_check(
            'ag1', [leased], self.lots, controls={}, holds={}, due={'codex1': set()},
            wake_until=None)
        self.assertFalse(check_unheld['ok'])


class TwentyFourHourSimulationTest(unittest.TestCase):
    """#10763 witness asked by mesh-design: hourly wake + min_on 3600.

    A host runs `codex1`, whose held lot on AG1 polls hourly: every wake
    starts a short turn that re-arms the next wake an hour later, and the
    adapter requires `quiet_s = max(idle_after_s, min_on_s, 2 * wake_delay)`
    = 3600 s of rest before halting. Before the guard the host never stayed
    at rest for 24 h; with it the host drains, halts before the next wake and
    stays off, even after the wake fell due unconsumed.
    """

    HOST = 'ag1'
    IDLE_AFTER = 1800.0
    WAKE_HORIZON = 900
    MIN_ON = 3600.0
    QUIET = max(IDLE_AFTER, MIN_ON, 2 * WAKE_HORIZON)

    def reading(self, ts):
        return dict(sampled_ts=ts, turns_in_progress=0, cpu_count=8,
                    mem_total_bytes=16000, mem_available_bytes=12000,
                    app_cpu=0.25,
                    cgroup={'container': False, 'limits_readable': True})

    def simulate(self, *, guard):
        wake_ts = 3600.0        # hourly wake armed by the last poll at t=0
        lot_updated = 0.0
        last_turn = 0.0
        mode = 'available'
        stopped_at = None
        returns = 0
        history = []
        holds = {10706: {'since': 0.0, 'by': 'codex1'}} if guard else {}
        held = {10706} if guard else set()
        for t in range(0, 86400 + 1, 60):
            t = float(t)
            # #2466 delivers the wake while the host runs with open claims.
            # A draining host has closed claims: no turn, the wake stays due.
            if wake_ts <= t and mode == 'available':
                last_turn = lot_updated = t
                wake_ts = t + 3600.0
            history.append(self.reading(t))
            history = history[-70:]
            row = dict(name='codex1', host=self.HOST,
                       admitted_hosts=[self.HOST], releve='hote',
                       mode='execute', status='idle', lease_live=False,
                       session_work_item=None, session_lot_state=None,
                       actionable_lots=1 if wake_ts <= t else 0,
                       unread=0, urgent_unread=0, passive_unread=0,
                       has_pending_prompt=False, restart_requested_ts=None,
                       turn_started_ts=None, status_since_ts=last_turn,
                       last_turn_ts=last_turn)
            lot = dict(id=10706, state='intake', assignee='codex1',
                       type='evolution', planned_start=None, wake_ts=wake_ts,
                       wake_claim_ts=None, external_claim_session=None,
                       updated_ts=lot_updated, activity_ts=lot_updated)
            fp = host_idle.project(
                self.reading(t), list(history), [row], [lot], now=t,
                idle_after_s=self.IDLE_AFTER, holds=holds)
            control = dict(host=self.HOST, mode=mode,
                           claims_open=(mode == 'available'),
                           automatic=True)
            due = host_release.due_without_parked({'codex1': set()}, held)
            if mode == 'available':
                if (fp['state'] == 'idle' and fp['idle_since'] is not None
                        and t - fp['idle_since'] >= self.IDLE_AFTER):
                    mode = 'draining'
            elif mode == 'draining':
                if vm.wake_due(self.HOST, control, [row], [lot],
                               {self.HOST: control}, {}, now=t,
                               horizon=self.WAKE_HORIZON, target={},
                               due=due, held_lots=held):
                    mode = 'available'
                    returns += 1
                elif (fp['state'] == 'idle' and fp['idle_since'] is not None
                      and t - fp['idle_since'] >= self.QUIET):
                    mode = 'stopped'
                    stopped_at = t
                    break
        return dict(mode=mode, stopped_at=stopped_at, returns=returns,
                    wake_ts=wake_ts, lot=lot, history=history, holds=holds,
                    held=held)

    def test_before_the_guard_hourly_wake_never_rests_24h(self):
        out = self.simulate(guard=False)
        self.assertIsNone(out['stopped_at'])
        self.assertEqual(out['mode'], 'available')
        self.assertGreaterEqual(out['returns'], 20)
        self.assertGreaterEqual(out['wake_ts'], 86400 - 3600)

    def test_with_the_guard_the_host_halts_and_stays_off_24h(self):
        out = self.simulate(guard=True)
        self.assertEqual(out['mode'], 'stopped')
        self.assertIsNotNone(out['stopped_at'])
        self.assertLessEqual(out['stopped_at'], 2 * 3600)
        self.assertEqual(out['returns'], 0)
        # The wake due at 3600 was never consumed: past due, the parked lot
        # stays idle and neither wakes nor holds against a due map that
        # still lists it (SQL hold reading divergence).
        lot = dict(out['lot'], wake_ts=3600.0)
        now = 5400.0
        history = [self.reading(ts) for ts in range(0, 5401, 60)]
        row = dict(name='codex1', host=self.HOST, admitted_hosts=[self.HOST],
                   releve='hote', mode='execute', status='idle',
                   lease_live=False, session_work_item=None,
                   session_lot_state=None, actionable_lots=1, unread=0,
                   urgent_unread=0, passive_unread=0,
                   has_pending_prompt=False, restart_requested_ts=None,
                   turn_started_ts=None, status_since_ts=0.0,
                   last_turn_ts=0.0)
        self.assertEqual(host_idle.project(
            self.reading(now), history, [row], [lot], now=now,
            idle_after_s=self.IDLE_AFTER, holds=out['holds'])['state'], 'idle')
        self.assertEqual(host_idle.project(
            self.reading(now), history, [row], [lot], now=now,
            idle_after_s=self.IDLE_AFTER, holds={})['state'], 'busy')
        due = {'codex1': {10706}}
        check = host_release.release_check(
            self.HOST, [row], [lot], controls={}, holds={}, due=due,
            wake_until=host_release.drain_wake_until(now, 7200, IDLE),
            held_lots=out['held'])
        self.assertTrue(check['ok'])
        unheld = host_release.release_check(
            self.HOST, [row], [lot], controls={}, holds={}, due=due,
            wake_until=host_release.drain_wake_until(now, 7200, IDLE))
        self.assertFalse(unheld['ok'])


if __name__ == '__main__':
    unittest.main()
