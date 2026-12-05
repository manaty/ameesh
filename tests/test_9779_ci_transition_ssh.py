# SPDX-License-Identifier: AGPL-3.0-only
import subprocess
import unittest
from unittest import mock

from ameesh.ci_transition_ssh import TransportError, invoke


class TransportTest(unittest.TestCase):
    def test_fixed_restricted_ssh_command(self):
        runner = mock.Mock(return_value=mock.Mock(returncode=0))
        invoke('192.0.2.1', '/keys/ci', '/keys/known', 'quiesce', 42, runner=runner)
        args, kwargs = runner.call_args
        self.assertEqual(args[0][-2:], ['vm-operator@192.0.2.1', 'ci-quiesce 42'])
        self.assertIn('StrictHostKeyChecking=yes', args[0])
        self.assertIn('IdentityAgent=none', args[0])
        self.assertEqual(kwargs['timeout'], 125)
        self.assertEqual(kwargs['env'], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})

    def test_invalid_arguments_never_run(self):
        cases = [('host;id', '/key', '/known', 'halt', 1),
                 ('192.0.2.1', 'relative', '/known', 'halt', 1),
                 ('192.0.2.1', '/key', '/known', 'halt;id', 1),
                 ('192.0.2.1', '/key', '/known', 'halt', True),
                 ('192.0.2.1', '/key', '/known', 'halt', 2**63)]
        for args in cases:
            runner = mock.Mock()
            with self.subTest(args=args), self.assertRaises(ValueError):
                invoke(*args, runner=runner)
            runner.assert_not_called()

    def test_timeout_and_failure_are_ambiguous(self):
        for result in (subprocess.TimeoutExpired('ssh', 1), mock.Mock(returncode=1)):
            runner = mock.Mock(side_effect=result) if isinstance(result, Exception) else mock.Mock(return_value=result)
            with self.assertRaisesRegex(TransportError, 'outcome unknown'):
                invoke('192.0.2.1', '/key', '/known', 'halt', 1, runner=runner)
