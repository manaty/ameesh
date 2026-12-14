# SPDX-License-Identifier: AGPL-3.0-only
"""#10258: VM health must not turn red during a controlled runner restart.

The producer refused every `deactivating`/`activating` runner as
`runners-before:ValueError`, so a staging read during a restart wave (the
runner drains up to its 35 min TimeoutStopSec) failed and rolled back:
84 red receipts on 10/12 and one staging lost for 1h55. A bounded controlled
transition is now left out of the proven runner set; a stable inactive or
failed unit, a crash loop and any stable wrong mode still refuse.

#10258 B1: the green receipt publishes the runners proven after the probe,
reads readiness on that same set, then re-probes their identity. A runner
that came back without a lease, or a process replaced during the probe, is
never covered by the earlier snapshot.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import support  # isolate the session environment

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'vm_health_10258', ROOT / 'deploy/vm-adapter/remote/checks/health.py')
health = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(health)

PROBE = 'ameesh-runner-agent@probe.service'
OTHER = 'ameesh-runner-agent@other.service'
PID_PROBE, PID_OTHER, PID_NEW = 101, 202, 303
RUNNER = {PROBE: 'runner-probe@vm', OTHER: 'runner-other@vm'}


def show(values):
    return ''.join('%s=%s\n' % (key, value) for key, value in values.items())


class RestartTransitionTest(unittest.TestCase):
    """A bounded controlled transition, never a stable bad state."""

    NOW = 1000.0

    def values(self, **kw):
        base = dict(MainPID=0, ActiveState='activating', SubState='start',
                    NeedDaemonReload='no', Result='success',
                    InactiveEnterTimestampMonotonic='0')
        base.update(kw)
        return base

    def test_controlled_start_stop_gap_and_old_systemd_are_transitions(self):
        for values in (
                self.values(),
                self.values(ActiveState='deactivating', SubState='stop-sigterm'),
                self.values(ActiveState='active', SubState='stop-sigterm'),
                self.values(ActiveState='inactive', SubState='dead',
                            InactiveEnterTimestampMonotonic=str(
                                int(self.NOW * 1_000_000) - 5_000_000))):
            with self.subTest(values=values):
                self.assertTrue(health.restarting(values, lambda: self.NOW))

    def test_stable_failure_crash_loop_and_stale_gap_are_refused(self):
        for values in (
                self.values(ActiveState='failed', SubState='failed', Result='timeout'),
                self.values(ActiveState='activating', SubState='auto-restart',
                            Result='exit-code'),
                self.values(ActiveState='inactive', SubState='dead',
                            InactiveEnterTimestampMonotonic='0'),
                self.values(ActiveState='inactive', SubState='dead',
                            InactiveEnterTimestampMonotonic=str(
                                int(self.NOW * 1_000_000) - 31_000_000)),
                self.values(ActiveState='inactive', SubState='dead',
                            InactiveEnterTimestampMonotonic=''),
                self.values(ActiveState='active', SubState='running')):
            with self.subTest(values=values):
                self.assertFalse(health.restarting(values, lambda: self.NOW))


class RunnerStateTransitionTest(unittest.TestCase):
    def state(self, values, *, now=1000.0):
        verifier = SimpleNamespace(verifier=mock.Mock())
        run = mock.Mock(return_value=show(values))
        return health.runner_state(
            PROBE, Path('/venv'), verifier, time.monotonic() + 5,
            proc=Path('/nonexistent-proc'), run=run, now=lambda: now), verifier

    def test_a_bounded_transition_returns_none_without_probing_a_pid(self):
        for values in (
                dict(MainPID=0, ActiveState='activating', SubState='start',
                     NeedDaemonReload='no', Result='success',
                     InactiveEnterTimestampMonotonic='0'),
                dict(MainPID=3910515, ActiveState='deactivating',
                     SubState='stop-sigterm', NeedDaemonReload='no',
                     Result='success', InactiveEnterTimestampMonotonic='0')):
            with self.subTest(values=values):
                state, verifier = self.state(values)
                self.assertIsNone(state)
                verifier.verifier.assert_not_called()

    def test_pending_daemon_reload_is_never_a_transition(self):
        with self.assertRaises(ValueError):
            self.state(dict(MainPID=0, ActiveState='activating', SubState='start',
                            NeedDaemonReload='yes', Result='success',
                            InactiveEnterTimestampMonotonic='0'))

    def test_stable_stopped_failed_or_crashed_runner_is_refused(self):
        for values in (
                dict(MainPID=0, ActiveState='inactive', SubState='dead',
                     NeedDaemonReload='no', Result='success',
                     InactiveEnterTimestampMonotonic='0'),
                dict(MainPID=0, ActiveState='failed', SubState='failed',
                     NeedDaemonReload='no', Result='timeout',
                     InactiveEnterTimestampMonotonic='0'),
                dict(MainPID=0, ActiveState='activating', SubState='auto-restart',
                     NeedDaemonReload='no', Result='exit-code',
                     InactiveEnterTimestampMonotonic='0')):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.state(values)


class ProducerRestartTest(unittest.TestCase):
    """produce() against a fake user manager, registry and host control."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.boot = self.root / 'boot'
        self.boot.write_text('boot\n')
        self.receipt = self.root / 'health.json'
        self.card = dict(venv='/venv', verifier='/verifier.py',
                         environment_file='/env', receipt=str(self.receipt))
        self.units = [PROBE, OTHER]
        self.rows = [dict(name='probe', lease_owner=RUNNER[PROBE], status='idle',
                          runner_seen_owner=RUNNER[PROBE], runner_seen_host='vm',
                          lease_expires_ts=time.time() + 60),
                     dict(name='other', lease_owner=RUNNER[OTHER], status='idle',
                          runner_seen_owner=RUNNER[OTHER], runner_seen_host='vm',
                          lease_expires_ts=time.time() + 60)]

    def command(self, argv, end, **kw):
        if 'list-units' in argv:
            return json.dumps([dict(unit=unit, active='active') for unit in self.units])
        if 'default.target' in argv:
            return ' '.join(self.units) + '\n'
        if 'show' in argv:
            return '\n\n'.join('Id=%s\nActiveState=active\nUnitFileState=enabled' % unit
                               for unit in self.units) + '\n'
        if '-c' in argv:
            return json.dumps(dict(version='1.2.3',
                                   source={'url': 'file:///src-' + 'a' * 40}))
        if 'list' in argv:
            return json.dumps(self.rows)
        if 'host' in argv and 'status' in argv:
            return json.dumps([dict(host='vm', mode='active', claims_open=True)])
        return ''

    def run_producer(self, states):
        calls = {}

        def state(unit, *args, **kwargs):
            calls[unit] = calls.get(unit, 0) + 1
            return states(unit, calls[unit])

        verifier = SimpleNamespace(venv_installe=mock.Mock(return_value=Path('/live')))
        spec = SimpleNamespace(loader=SimpleNamespace(exec_module=mock.Mock()))
        stderr = io.StringIO()
        with mock.patch.object(health.os, 'geteuid', return_value=1000), \
                mock.patch.object(health.importlib.util, 'spec_from_file_location',
                                  return_value=spec), \
                mock.patch.object(health.importlib.util, 'module_from_spec',
                                  return_value=verifier), \
                mock.patch.object(health, 'runner_state', side_effect=state), \
                mock.patch.object(health, 'command', side_effect=self.command), \
                contextlib.redirect_stderr(stderr):
            code = health.produce(boot=self.boot, reader=lambda *args: self.card)
        return code, json.loads(self.receipt.read_text()), stderr.getvalue()

    def test_one_runner_restarting_keeps_the_receipt_green(self):
        # The other runner holds no lease: a transient unit is not required.
        self.rows = self.rows[:1]

        def states(unit, call):
            return ((PID_PROBE, 'execute', RUNNER[PROBE])
                    if unit == PROBE else None)

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, output), (0, ''), receipt)
        self.assertTrue(receipt['version_mode'] and receipt['doctor'])
        self.assertEqual(receipt['mode'], 'execute')
        self.assertEqual(receipt['pids'], [PID_PROBE])
        self.assertNotIn('reason', receipt)

    def test_a_drain_that_ends_inside_the_probe_is_green(self):
        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            return None if call == 1 else (PID_NEW, 'execute', RUNNER[OTHER])

        code, receipt, _ = self.run_producer(states)
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['version_mode'] and receipt['doctor'])
        # The runner that came back is readiness-proven and published.
        self.assertEqual(receipt['pids'], [PID_NEW, PID_PROBE])

    def test_a_runner_that_returns_without_a_lease_is_red(self):
        # #10258 B1 (ameesh-cx2): the before snapshot proved PROBE only;
        # OTHER returns during the probe but holds no lease. It must not be
        # covered by a green doctor read from the earlier set.
        self.rows = self.rows[:1]

        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            return None if call == 1 else (PID_NEW, 'execute', RUNNER[OTHER])

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, receipt['reason']), (1, 'readiness:ValueError'))
        self.assertTrue(receipt['version_mode'])
        self.assertFalse(receipt['doctor'])
        self.assertEqual(receipt['pids'], [PID_NEW, PID_PROBE])
        self.assertEqual(output, 'vm-health readiness:ValueError motif=lease\n')

    def test_a_restart_completed_inside_the_probe_keeps_version_mode(self):
        def states(unit, call):
            pid = PID_PROBE if unit == PROBE else (PID_OTHER if call == 1 else PID_NEW)
            return pid, 'execute', RUNNER[unit]

        code, receipt, _ = self.run_producer(states)
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt['version_mode'])
        # The replaced process is readiness-proven on its after identity.
        self.assertEqual(receipt['pids'], [PID_NEW, PID_PROBE])

    def test_disjoint_before_and_after_sets_publish_the_proven_after_runner(self):
        # #10258 B1: PROBE leaves during the probe, OTHER returns with a
        # lease. Only the after process is published, and its readiness is
        # read from the after set, not from the before snapshot.
        self.rows = self.rows[1:]

        def states(unit, call):
            if unit == PROBE:
                return (PID_PROBE, 'execute', RUNNER[PROBE]) if call == 1 else None
            return None if call == 1 else (PID_NEW, 'execute', RUNNER[OTHER])

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, output), (0, ''), receipt)
        self.assertTrue(receipt['version_mode'] and receipt['doctor'])
        self.assertEqual(receipt['pids'], [PID_NEW])

    def test_a_transition_finishing_during_readiness_keeps_the_published_set(self):
        # After the probe, OTHER is still transitioning; it returns while
        # readiness is read. It is not published, and its return must not
        # invalidate the proof for PROBE, which is published and stable.
        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            return None if call <= 2 else (PID_NEW, 'execute', RUNNER[OTHER])

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, output), (0, ''), receipt)
        self.assertTrue(receipt['version_mode'] and receipt['doctor'])
        self.assertEqual(receipt['pids'], [PID_PROBE])

    def test_a_transition_finishing_during_readiness_in_dry_run_is_red(self):
        # OTHER is still transitioning after the probe, then comes back in
        # dry-run while readiness is read. It is not published, but a live
        # runner in a bad mode must invalidate version_mode and doctor too.
        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            return None if call <= 2 else (PID_NEW, 'dry-run', RUNNER[OTHER])

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, receipt['reason']), (1, 'runners-after:ValueError'))
        self.assertFalse(receipt['version_mode'])
        self.assertFalse(receipt['doctor'])
        self.assertEqual(output, 'vm-health runners-after:ValueError motif=mode\n')

    def test_a_process_replaced_after_readiness_is_red(self):
        # #10258 B1: readiness is read for PID_NEW, then the process is
        # replaced again before publication. The published identity is not
        # stable, so neither doctor nor version_mode may claim it.
        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            pid = {1: PID_OTHER, 2: PID_NEW, 3: PID_NEW + 1}[call]
            return pid, 'execute', RUNNER[OTHER]

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, receipt['reason']), (1, 'runners-after:ValueError'))
        self.assertFalse(receipt['version_mode'])
        self.assertFalse(receipt['doctor'])
        self.assertEqual(output, 'vm-health runners-after:ValueError motif=changed\n')

    def test_a_runner_that_comes_back_in_dry_run_is_red(self):
        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            return None if call == 1 else (PID_OTHER, 'dry-run', RUNNER[OTHER])

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, receipt['reason']), (1, 'runners-after:ValueError'))
        self.assertFalse(receipt['version_mode'])
        self.assertEqual(output, 'vm-health runners-after:ValueError motif=mode\n')

    def test_a_stable_dry_run_runner_is_still_red(self):
        def states(unit, call):
            mode = 'dry-run' if unit == OTHER else 'execute'
            return (PID_OTHER if unit == OTHER else PID_PROBE), mode, RUNNER[unit]

        code, receipt, output = self.run_producer(states)
        self.assertEqual((code, receipt['reason']), (1, 'runners-before:ValueError'))
        self.assertFalse(receipt['version_mode'])
        self.assertEqual(output, 'vm-health runners-before:ValueError motif=mode\n')

    def test_a_runner_id_change_during_the_probe_is_red(self):
        def states(unit, call):
            if unit == PROBE:
                return PID_PROBE, 'execute', RUNNER[PROBE]
            runner = RUNNER[OTHER] if call == 1 else 'runner-other@elsewhere'
            return PID_OTHER, 'execute', runner

        code, receipt, _ = self.run_producer(states)
        self.assertEqual((code, receipt['reason']), (1, 'runners-after:ValueError'))
        self.assertFalse(receipt['version_mode'])

    def test_all_runners_transient_is_inconclusive_not_red(self):
        # #10452 (reverses the #10258 choice): with every runner in a
        # bounded transition nothing is proven either way. No receipt is
        # written; the previous one expires under the usual rules.
        previous = dict(schema=health.SCHEMA, version_mode=True, doctor=True)
        self.receipt.write_text(json.dumps(previous))

        def states(unit, call):
            return None

        code, receipt, output = self.run_producer(states)
        self.assertEqual(code, 0)
        self.assertEqual(receipt, previous)
        self.assertEqual(output, 'vm-health inconclusive runners-before:transition\n')


    def test_all_runners_transient_after_the_probe_is_inconclusive(self):
        previous = dict(schema=health.SCHEMA, version_mode=True, doctor=True)
        self.receipt.write_text(json.dumps(previous))

        def states(unit, call):
            return (PID_PROBE, 'execute', RUNNER[PROBE]) if call == 1 else None

        code, receipt, output = self.run_producer(states)
        self.assertEqual(code, 0)
        self.assertEqual(receipt, previous)
        self.assertEqual(output, 'vm-health inconclusive runners-after:transition\n')

    def test_a_red_doctor_is_kept_when_every_runner_restarts_after_it(self):
        # #10452 B (ameesh-cx2): doctor fails after a proven runners-before,
        # then every runner enters a transition before runners-after. The
        # failure must be published red, never dropped as inconclusive while
        # the previous green receipt is still valid.
        previous = dict(schema=health.SCHEMA, version_mode=True, doctor=True)
        self.receipt.write_text(json.dumps(previous))
        command = self.command

        def failing(argv, end, **kw):
            if 'doctor' in argv:
                raise ValueError('doctor red')
            return command(argv, end, **kw)
        self.command = failing

        def states(unit, call):
            return (PID_PROBE, 'execute', RUNNER[PROBE]) if call == 1 else None

        code, receipt, output = self.run_producer(states)
        self.assertEqual(code, 1)
        self.assertFalse(receipt['version_mode'] or receipt['doctor'])
        self.assertEqual(receipt['reason'], 'runners-after:ValueError')
        self.assertEqual(output, 'vm-health doctor:ValueError\n'
                                 'vm-health runners-after:ValueError motif=none-proven\n')


if __name__ == '__main__':
    unittest.main()
