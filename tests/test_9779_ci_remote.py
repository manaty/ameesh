# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util
from pathlib import Path
import unittest
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / 'deploy/vm-adapter/remote/ci-remote.py'
spec = importlib.util.spec_from_file_location('ci_remote', PATH)
remote = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remote)


class RemoteTest(unittest.TestCase):
    def test_only_exact_commands_and_bounded_epoch(self):
        for verb in ('quiesce', 'status', 'resume', 'halt'):
            self.assertEqual(remote.parse('ci-' + verb + ' 42'), (verb, '42'))
        for value in (None, '', 'ci-halt 0', 'ci-halt 01', 'ci-halt 1;id',
                      'ci-halt 1\n', 'ci-halt 1 extra', 'ci-halt 9223372036854775808',
                      'ci-halt\t1', 'ci-other 1', '/bin/true', 'ci-alive 1'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                remote.parse(value)

    def test_dispatch_invokes_only_fixed_command_and_scrubbed_environment(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0))
        with mock.patch.object(remote.os, 'geteuid', return_value=1000):
            self.assertEqual(remote.main(['dispatch'], {'SSH_ORIGINAL_COMMAND': 'ci-status 2',
                                                        'SECRET': 'ignored'}, runner=run), 0)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ['/usr/bin/sudo', '-n', remote.COMMAND, 'status', '2'])
        self.assertEqual(kwargs['env'], remote.ENV)

    def test_invalid_or_root_requests_never_invoke_sudo(self):
        run = mock.Mock()
        with mock.patch.object(remote.os, 'geteuid', return_value=1000):
            self.assertEqual(remote.main(['dispatch'], {'SSH_ORIGINAL_COMMAND': 'ci-halt 1;id'}, runner=run), 1)
        with mock.patch.object(remote.os, 'geteuid', return_value=0):
            self.assertEqual(remote.main(['dispatch'], {'SSH_ORIGINAL_COMMAND': 'ci-halt 1'}, runner=run), 2)
        run.assert_not_called()
