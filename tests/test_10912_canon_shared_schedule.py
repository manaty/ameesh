# SPDX-License-Identifier: AGPL-3.0-only
"""A restarted runner must refresh before its shared result goes stale."""
import types
import unittest
from unittest import mock

from ameesh import canon_sync, runner


class SharedScheduleTest(unittest.TestCase):
    def test_shared_completion_age_is_carried_to_runner(self):
        canon = types.SimpleNamespace(id='team', root='/canon', is_default=True,
            untrusted=False, readable=True, load_findings=[], sources=[
                types.SimpleNamespace(member='root', commit='abc', mode='git')])
        store = mock.Mock()
        store.shared_sync.return_value = dict(status='ok', diagnostic='',
            sync_signature='signature', completed_age_s=280.0, checked_age_s=290.0)
        with mock.patch.object(canon_sync, 'state_key', return_value=''), \
             mock.patch.object(canon_sync, '_sync_signature_payload', return_value={}), \
             mock.patch.object(canon_sync.hashlib, 'sha256') as sha, \
             mock.patch.object(canon_sync.storage, 'of', return_value=types.SimpleNamespace(canon=store)):
            sha.return_value.hexdigest.return_value = 'signature'
            report = canon_sync.periodic_sync(mock.Mock(), canon, 'host', 300, unsettled=True)
        self.assertTrue(report.shared)
        self.assertEqual(report.shared_age_s, 290.0)

    def test_shared_result_near_expiry_advances_next_pass(self):
        stop = mock.Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        fake = types.SimpleNamespace(stop=stop, canon_sync_interval=300,
                                     _canon_shared_wait=10,
                                     _canon_sync_pass=lambda: True)
        with mock.patch.object(runner.time, 'monotonic', side_effect=[100, 102]):
            runner.Runner._canon_sync_loop(fake)
        stop.wait.assert_called_once_with(8)
