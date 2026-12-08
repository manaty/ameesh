# SPDX-License-Identifier: AGPL-3.0-only
"""#9931: a fenced CI cycle recovered after quiesce must not strand the drain.

ameesh-ci-3, 06/12: `ci-status 2` failed after a successful quiesce; the
cycle resumed the runners and freed the slot, but the idle-drained request
kept `halt intent`, then `halt deadline passed`, forever (VM up, claims closed).
"""
import unittest
from unittest import mock

from tests import test_6074_vm_adapter_halt as halt
from tests.test_5925_vm_adapter import policy
from ameesh import vm_adapter as vm


def ci_policy():
    value = policy()
    value['targets']['burst'] = dict(value['targets']['burst'], kind='ci',
                                     ci_transition={'repo': 'manaty/ameesh'})
    return value


class RecoveredTransitionTest(halt.HaltTest):
    def tick(self):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store):
            return vm.tick_host(self.cfg, self.db, ci_policy(), 'burst', self.provider,
                                probe=self.probe)

    def slot(self, host):
        if host is None:
            self.db.execute("UPDATE ci_vm_transition_lease SET host=NULL,expires_at=NULL,"
                            "phase='idle',proof_after=NULL,return_requested=false WHERE singleton")
        else:
            self.db.execute("UPDATE ci_vm_transition_lease SET host=%s,epoch=epoch+1,"
                            "phase='draining',expires_at=clock_timestamp()+interval '15 minutes' "
                            "WHERE singleton", (host,))

    def recovered(self, marker):
        self.slot(None)
        self.q.finish(self.stop(), 'pending', marker)
        self.assertEqual(self.tick(), 'CI transition recovered; return requested')
        self.assertEqual(self.stop()['status'], 'obsolete')
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])
        self.probe.assert_not_called()
        self.provider.action.assert_not_called()

    def test_recovered_cycle_returns_the_host_to_active(self):
        self.recovered(vm.HALT_INTENT)

    def test_recovered_cycle_past_the_deadline_returns_too(self):
        self.recovered(vm.HALT_LATE)

    def test_held_slot_is_left_to_the_fenced_controller(self):
        self.slot('burst')
        self.q.finish(self.stop(), 'pending', vm.HALT_INTENT)
        self.assertEqual(self.tick(), 'CI slot active')
        self.assertEqual(self.stop()['result'], vm.HALT_INTENT)
        self.assertIsNone(self.q.control('burst')['return_requested_ts'])

    def test_stopped_in_place_after_halt_keeps_the_archive_path(self):
        self.slot(None)
        self.q.finish(self.stop(), 'pending', vm.HALT_SENT)
        self.provider.state.return_value = 'stopped in place'
        self.assertEqual(self.tick(), 'halt proven')

    def test_a_prepared_stop_lost_to_busy_runners_returns_the_host(self):
        # #9989: no halt was authorized yet. A rest proof lost after the stop
        # intent must revoke it, not keep the CI VM drained and billed.
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        with mock.patch('ameesh.vm_adapter.ci_stop_evidence',
                        side_effect=vm.Refused('CI runner busy: ameesh-ci-3-1')):
            self.assertEqual(self.tick(), 'CI rest lost; return requested')
        self.assertEqual(self.stop()['status'], 'obsolete')
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])
        self.probe.assert_not_called()
        self.provider.action.assert_not_called()


def load_tests(loader, tests, pattern):
    # The #6074 fixture alone: its own tests are not repeated for a CI target.
    names = sorted(n for n in vars(RecoveredTransitionTest) if n.startswith('test_'))
    return unittest.TestSuite(RecoveredTransitionTest(n) for n in names)


if __name__ == '__main__':
    unittest.main()
