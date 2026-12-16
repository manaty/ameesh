# SPDX-License-Identifier: AGPL-3.0-only
"""#10643: a worker gap after a CI stop intent must not revoke it.

ameesh-ci-2, 16/12: `stop prepared` at 00:39:30Z, then the vm-adapter upgrade
to 2.34.2 left 92 s without a reading (> `observation_gap_s` 90). `observe`
moved `on_since` to 00:40:59Z (VM running throughout, no boot proof, #10606);
the next tick re-proved the rest against that bound, read « CI runners not at
rest », revoked the intent (« CI rest lost before halt », #9989) and returned
the VM, while no runner had been busy since 23:38Z.
"""
import unittest
from unittest import mock

from tests import test_6074_vm_adapter_halt as halt
from tests.test_9931_ci_transition_recovered import ci_policy
from ameesh import vm_adapter as vm


def evidence(last_busy):
    """The real proof's shape: the VM's `on_ts` bounds the rest when given."""
    def fake(cfg, db, host, control, *, now, quiet_s=None, on_ts=None, after=None):
        idle_since = max((v for v in (last_busy(now), on_ts) if v is not None), default=None)
        if quiet_s is not None and (idle_since is None or now - idle_since < quiet_s):
            raise vm.Refused('CI runners not at rest for 3600 s')
        return {'capacity': 'burst', 'unknown': [], 'state': 'idle',
                'idle_since': idle_since}
    return fake


class PreparedIntentGapTest(halt.HaltTest):
    def tick(self, last_busy):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store), \
                mock.patch('ameesh.vm_adapter.ci_stop_evidence', side_effect=evidence(last_busy)):
            return vm.tick_host(self.cfg, self.db, ci_policy(), 'burst', self.provider,
                                probe=self.probe)

    def gap(self):
        # What `observe` writes after a reading gap: a fresh run, VM still up.
        self.db.execute("UPDATE vm_adapter_observations SET on_since=clock_timestamp()")

    def test_on_since_reset_keeps_the_prepared_intent(self):
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        self.gap()
        self.assertEqual(self.tick(lambda now: now - 3800), 'CI fenced halt ready')
        self.assertEqual(self.stop()['status'], 'pending')
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)
        self.assertIsNone(self.q.control('burst')['return_requested_ts'])
        self.provider.action.assert_not_called()

    def test_runner_busy_after_the_intent_still_returns_the_host(self):
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        self.gap()
        self.assertEqual(self.tick(lambda now: now), 'CI rest lost; return requested')
        self.assertEqual(self.stop()['status'], 'obsolete')
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])

    def test_no_intent_yet_still_waits_for_the_reset_bound(self):
        # Before the intent, a reset `on_since` is the conservative bound
        # (#10606): no stop until the hysteresis is proved again.
        self.gap()
        with self.assertRaisesRegex(vm.Refused, 'not at rest'):
            self.tick(lambda now: now - 3800)
        self.assertIsNone(self.stop()['result'])


def load_tests(loader, tests, pattern):
    names = sorted(n for n in vars(PreparedIntentGapTest) if n.startswith('test_'))
    return unittest.TestSuite(PreparedIntentGapTest(n) for n in names)


if __name__ == '__main__':
    unittest.main()
