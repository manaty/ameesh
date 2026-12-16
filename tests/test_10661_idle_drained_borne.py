# SPDX-License-Identifier: AGPL-3.0-only
"""#10661: an idle-drained request is processed, superseded or bounded.

AG1 (generation 26, epoch 32), 15/12 23:53Z -> 16/12 05:25Z: the idle-drained
request stayed pending 5 h 30. The worker alternated between `on hysteresis`
(the previous agent wake had stored a 10 876 s delay, inflated by staging
waits before `healthy`; `2 x delay` = 6 h 02) and a staging refusal
(`host no longer idle: staging in progress (...)`) that escaped the tick on
rollback. A later busy of the same generation (04:59Z, done 05:24Z,
`healthy and reconciled`) never settled the stop row.
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests import test_6074_vm_adapter_halt as halt
from tests.test_5925_vm_adapter import policy
from ameesh import vm_adapter as vm


class IdleDrainedBoundTest(halt.HaltTest):
    def tick_with(self, evidence):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store):
            return vm.tick_host(self.cfg, self.db, policy(), 'burst', self.provider,
                                probe=self.probe, evidence=evidence)

    def test_newer_busy_of_the_same_generation_supersedes_the_pending_stop(self):
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '10 minutes'")
        control = self.q.control('burst')
        self.assertEqual(self.q.request('burst', control['generation'],
                                        control['release_epoch'], 'busy'), 'pending')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertIn('newer busy supersedes stop', row['result'])

    def test_a_halt_intent_in_flight_keeps_its_marker_until_the_return_settles_it(self):
        from ameesh import staging_watch
        self.q.finish(self.stop(), 'pending', vm.HALT_INTENT)
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '10 minutes'")
        control = self.q.control('burst')
        self.q.request('burst', control['generation'], control['release_epoch'], 'busy')
        self.assertEqual(self.stop()['result'], vm.HALT_INTENT)
        # Once the gate reopens, the superseded halt keeps its reservation.
        self.db.execute("UPDATE host_lifecycle SET mode='available',claims_open=true "
                        "WHERE host='burst'")
        vm.settle_obsolete(self.db, 'burst')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertEqual(row['result'], staging_watch.HALT_SUPERSEDED)

    def test_a_pending_stop_past_its_bound_is_obsolete_and_returns_the_host(self):
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '6 hours'")
        self.assertEqual(self.tick(), 'idle drain bound exceeded; return requested')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertEqual(row['result'], 'idle drain bound exceeded')
        control = self.q.control('burst')
        self.assertIsNotNone(control['return_requested_ts'])
        busy = [r for r in self.q.pending_all('burst') if r['state'] == 'busy']
        self.assertEqual(len(busy), 1)

    def test_a_repeated_staging_refusal_is_journaled_with_its_cause(self):
        refusal = 'host no longer idle: staging in progress (run-1, aaaaaaaaaaaa)'
        evidence = mock.Mock(side_effect=vm.Refused(refusal))
        for _ in range(2):
            self.assertEqual(self.tick_with(evidence), refusal)
            row = self.stop()
            self.assertEqual(row['status'], 'pending')
            self.assertEqual(row['result'], refusal)
        # Recovery clears the marker and lets the stop proceed.
        self.assertEqual(self.tick(), 'stop prepared')
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)

    def test_staging_refusal_does_not_overwrite_a_durable_stop_intent(self):
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        refusal = 'host no longer idle: staging in progress (run-1, aaaaaaaaaaaa)'
        evidence = mock.Mock(side_effect=vm.Refused(refusal))
        self.assertEqual(self.tick_with(evidence), refusal)
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)

    def test_a_prepared_stop_expires_after_repeated_staging_refusals(self):
        # B de revue #10661 : STOP_PREPARED n'a pas encore d'effet cloud (« poweroff
        # intent » seul) ; la borne doit aussi l'expirer, pas seulement les
        # requêtes sans marqueur, sinon des refus staging répétés le laissent
        # pending pour toujours. Les marqueurs de halt déjà lancé restent, eux,
        # couverts par leurs échéances propres (HALT_MAY_RUN).
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        refusal = 'host no longer idle: staging in progress (run-1, aaaaaaaaaaaa)'
        evidence = mock.Mock(side_effect=vm.Refused(refusal))
        self.assertEqual(self.tick_with(evidence), refusal)
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '6 hours'")
        self.assertEqual(self.tick_with(evidence), 'idle drain bound exceeded; return requested')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertEqual(row['result'], 'idle drain bound exceeded')
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])

    def test_an_unmarked_inflated_agent_wake_delay_no_longer_blocks_the_stop(self):
        # #10475/#10522 applied to agent targets: the old value was measured up
        # to `healthy`; without `wake_measured_for` it falls back to the
        # enrolled delay (900 s) and the 1 h rest hysteresis passes.
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=10876.97, "
                        "wake_measured_for=NULL WHERE host='burst'")
        self.assertEqual(self.tick(), 'stop prepared')


def load_tests(loader, tests, pattern):
    names = sorted(n for n in vars(IdleDrainedBoundTest) if n.startswith('test_'))
    return unittest.TestSuite(IdleDrainedBoundTest(n) for n in names)


if __name__ == '__main__':
    unittest.main()
