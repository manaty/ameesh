# SPDX-License-Identifier: AGPL-3.0-only
"""#9638: VM health red while an AG3 host drains (01/12 11:58Z).

The drain closes the host's claims (`mode` draining, `claims_open` false):
the runners give their leases back and cannot take a new one. `lacking`
therefore named them all, and `closed_return_probe` only knew a closed
`returning` return, so `readiness` raised `runner holds no lease` on a
healthy host. A control proving a closed drain now excuses every runner
without a lease; they stay proven by `runner_state` (active, execute, venv).
A lease still held stays checked (expiry, host block), and an unreadable or
ambiguous control still refuses.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

from tests.test_8069_vm_sante_inventaire import IDS, OTHER, PROBE, Producer
from tests.test_8069_vm_sante_inventaire import health


class DrainReadinessTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.units = {PROBE: ('active', 'enabled'), OTHER: ('active', 'enabled')}
        self.now = time.time()

    def control(self, mode='draining', claims_open=False):
        return [dict(host='vm', mode=mode, claims_open=claims_open)]

    def producer(self, control, leases):
        return Producer(self.temp.name, units=self.units, control=control, leases=leases)

    def test_closed_drain_without_any_lease_is_green(self):
        producer = self.producer(self.control(), [
            ('probe', None, IDS[PROBE]), ('other', None, IDS[OTHER])])
        code, receipt = producer.run()
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['doctor'])
        status = [argv for argv in producer.calls if 'status' in argv]
        self.assertEqual([argv[-3:] for argv in status], [['host', 'status', 'vm']])
        self.assertIn('--property=EnvironmentFile=/env', status[0])

    def test_closed_drain_with_a_live_lease_is_green(self):
        producer = self.producer(self.control(), [
            ('probe', IDS[PROBE], IDS[PROBE]), ('other', None, IDS[OTHER])])
        code, receipt = producer.run()
        self.assertEqual(code, 0, receipt)

    def test_closed_drain_with_an_expired_lease_is_red(self):
        producer = self.producer(self.control(), [
            ('probe', IDS[PROBE], IDS[PROBE]), ('other', None, IDS[OTHER])])
        command = producer.command

        def expired(argv, end, **kw):
            out = command(argv, end, **kw)
            if argv[-2:] == ['list', '--json']:
                rows = json.loads(out)
                rows[0]['lease_expires_ts'] = time.time() - 1
                out = json.dumps(rows)
            return out
        producer.command = expired
        code, receipt = producer.run()
        self.assertEqual((code, receipt['reason']), (1, 'readiness:ValueError'))
        self.assertTrue(receipt['version_mode'])

    def test_closed_drain_still_refuses_a_blocked_lease(self):
        rows = [dict(name='probe', lease_owner=IDS[PROBE],
                     lease_expires_ts=self.now + 60,
                     status='blocked', status_text='hôte non prêt')]
        with self.assertRaisesRegex(ValueError, 'runner reports host not ready'):
            health.readiness(rows, [IDS[PROBE], IDS[OTHER]], self.now,
                             probe=None, drained=True)

    def test_open_drain_still_requires_every_lease(self):
        producer = self.producer(self.control(claims_open=True), [
            ('probe', IDS[PROBE], IDS[PROBE]), ('other', None, IDS[OTHER])])
        code, receipt = producer.run()
        self.assertEqual((code, receipt['reason']), (1, 'readiness:ValueError'))

    def test_unreadable_control_refuses(self):
        for control in (None, [], [dict(host='other-vm', mode='draining',
                                        claims_open=False)]):
            with self.subTest(control=control), self.assertRaises(ValueError):
                health.closed_drain(control, 'vm')

    def test_control_that_is_not_a_closed_drain_excuses_nobody(self):
        for control in (self.control(claims_open=True), self.control(mode='available'),
                        self.control(mode='returning'), self.control(mode='lost')):
            with self.subTest(control=control[0]):
                self.assertFalse(health.closed_drain(control, 'vm'))

    def test_unreadable_control_keeps_the_producer_red(self):
        producer = self.producer([], [
            ('probe', None, IDS[PROBE]), ('other', None, IDS[OTHER])])
        code, receipt = producer.run()
        self.assertEqual((code, receipt['reason']), (1, 'readiness:ValueError'))

    def test_closed_return_is_never_a_drain(self):
        control = [dict(host='vm', mode='returning', claims_open=False,
                        return_probe='probe')]
        self.assertFalse(health.closed_drain(control, 'vm'))
        self.assertEqual(health.closed_return_probe(control, 'vm'), 'probe')

    def test_probe_and_drain_together_are_ambiguous(self):
        with self.assertRaises(ValueError):
            health.readiness([], [IDS[PROBE]], self.now, probe='probe',
                             drained=True)


if __name__ == '__main__':
    unittest.main()
