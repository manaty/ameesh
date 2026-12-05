# SPDX-License-Identifier: AGPL-3.0-only
import json
from pathlib import Path
import unittest
from unittest import mock

from ameesh import vm_adapter as vm


class CiHaltWitnessTest(unittest.TestCase):
    def test_documented_enrollment_is_valid_without_target_file(self):
        path = Path(__file__).resolve().parents[1] / 'deploy/vm-adapter/enrollment.example.json'
        enrollment = json.loads(path.read_text())
        enrollment['enabled'] = True
        vm.enrollment(enrollment, local_host='operator-controller')
        target = enrollment['targets']['ci-host']
        self.assertTrue(target['ci_transition'])
        self.assertFalse(any(k in target for k in ('quiesce_argv', 'halt_argv', 'halted_argv')))

    def test_fenced_ci_uses_provider_state_and_preserves_archive_intent(self):
        q, provider, probe = mock.Mock(), mock.Mock(), mock.Mock()
        provider.allowed.return_value = ['poweroff']
        target = {'kind': 'ci', 'ci_transition': {'address': '192.0.2.1'}}
        request = {'result': vm.HALT_SENT}
        self.assertEqual(vm.halted(q, request, target, {'io_timeout_s': 10}, provider,
                                   'running', probe), 'halt pending')
        q.finish.assert_not_called()
        self.assertEqual(vm.halted(q, request, target, {'io_timeout_s': 10}, provider,
                                   'stopped in place', probe), 'halt proven')
        q.finish.assert_called_once_with(request, 'pending', vm.ARCHIVE_INTENT)
        probe.assert_not_called()
        provider.action.assert_not_called()

    def test_agent_still_requires_ssh_witness(self):
        q, provider = mock.Mock(), mock.Mock()
        probe = mock.Mock(return_value=False)
        self.assertEqual(vm.halted(q, {'result': vm.HALT_SENT}, {'halted_argv': ['/witness']},
                                   {'io_timeout_s': 10}, provider, 'stopped in place', probe),
                         'halt witness pending')
        probe.assert_called_once()
        q.finish.assert_not_called()
