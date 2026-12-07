# SPDX-License-Identifier: AGPL-3.0-only
"""#9931: a runner stopped by the drain reads `inactive`, not `failed`.

ameesh-ci-3, 06/12 (root reading by the bureau): the quiesce killed each idle
listener by cgroup.kill, systemd recorded `failed` (Result=signal), and the
next `status` refused, its ready_check requiring `inactive`: rc=1 on every VM.
"""
import importlib.util
import pathlib
import re
import unittest
from unittest import mock

from . import test_3312_ci_runner_drain as original

drain = original.load_drain()
R1 = original.R1
PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-prepare.py'
spec = importlib.util.spec_from_file_location('ci_prepare_9931', PATH)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class Systemctl:
    """systemd as observed on ci-3: a killed unit is failed until reset."""

    def __init__(self):
        self.state = {R1: 'failed'}
        self.calls = []

    def __call__(self, argv, check, timeout):
        self.assertion(argv)
        self.calls.append(argv[1:])
        verb, unit = argv[1], argv[2]
        if verb == 'reset-failed' and self.state[unit] == 'failed':
            self.state[unit] = 'inactive'
        elif verb in ('restart', 'start'):
            self.state[unit] = 'active'

    @staticmethod
    def assertion(argv):
        if argv[0] != 'systemctl' or len(argv) != 3:
            raise AssertionError(argv)


class ResetFailedTest(unittest.TestCase):
    def setUp(self):
        self.systemctl = Systemctl()
        patcher = mock.patch.object(drain.subprocess, 'run', self.systemctl)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_wanted_stop_leaves_the_killed_unit_inactive(self):
        drain.Host().act('stop', R1)
        self.assertEqual(self.systemctl.calls, [['stop', R1], ['reset-failed', R1]])
        self.assertEqual(self.systemctl.state[R1], 'inactive')

    def test_restart_does_not_reset(self):
        drain.Host().act('restart', R1)
        self.assertEqual(self.systemctl.calls, [['restart', R1]])

    def test_status_after_the_drained_stop_passes_ready_check(self):
        drain.Host().act('stop', R1)
        journal, watchdog, host = mock.Mock(), mock.Mock(), mock.Mock()
        journal.read.return_value = {'epoch': 2, 'units': [R1]}
        host.active_units.return_value = []
        systemd = mock.Mock()
        systemd.state.side_effect = lambda unit: self.systemctl.state[unit]
        module = mock.Mock(UNIT_RE=re.compile(drain.UNIT_RE.pattern),
                           runner_units=drain.runner_units)
        self.assertTrue(prepare.ready_check(2, frozenset({R1}), journal, watchdog,
                                            module, host, systemd))

    def test_a_failed_runner_still_refuses_the_halt(self):
        # The proof stays strict: only the drain's own stop is reset.
        journal, watchdog, host = mock.Mock(), mock.Mock(), mock.Mock()
        journal.read.return_value = {'epoch': 2, 'units': [R1]}
        host.active_units.return_value = []
        systemd = mock.Mock()
        systemd.state.return_value = 'failed'
        module = mock.Mock(UNIT_RE=re.compile(drain.UNIT_RE.pattern),
                           runner_units=drain.runner_units)
        with self.assertRaisesRegex(RuntimeError, 'runner stop is not complete'):
            prepare.ready_check(2, frozenset({R1}), journal, watchdog, module, host, systemd)


if __name__ == '__main__':
    unittest.main()
