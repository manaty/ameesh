import importlib.util
import pathlib
import multiprocessing
from unittest import mock
import subprocess
import tempfile
import unittest

PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-exclusion.py'
spec = importlib.util.spec_from_file_location('ci_transition_exclusion', PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def attempt_recovery(lock, entered, release, result):
    def run(*args):
        if args[0] == 'is-system-running':
            return 'running'
        if args[0] == 'list-jobs':
            return '42 poweroff.target start waiting' if entered.is_set() else ''
        if args[0] == 'poweroff':
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test timed out')
            return ''
        raise AssertionError(args)
    try:
        module.recover_if_safe(lambda: result.put('recovered'), run, lock)
    except module.Refused:
        result.put('refused')


def enqueue(lock, entered, release):
    def run(*args):
        if args[0] == 'is-system-running':
            return 'running'
        if args[0] == 'list-jobs':
            return ''
        if args[0] == 'poweroff':
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test timed out')
            return ''
        raise AssertionError(args)
    module.enqueue_poweroff(lambda: True, run, lock)


class ExclusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lock = str(pathlib.Path(self.tmp.name) / 'lock')
        self.jobs = ''
        self.calls = []

    def systemctl(self, *args):
        self.calls.append(args)
        if args[0] == 'is-system-running':
            return 'running\n'
        if args[0] == 'list-jobs':
            return self.jobs
        if args[0] == 'poweroff':
            self.jobs = '42 poweroff.target start waiting\n'
            return ''
        raise AssertionError(args)

    def test_queued_poweroff_blocks_recovery(self):
        module.enqueue_poweroff(lambda: True, self.systemctl, self.lock)
        with self.assertRaises(module.Refused):
            module.recover_if_safe(lambda: self.fail('recovery ran'), self.systemctl, self.lock)
        self.assertIn(('poweroff', '--no-block'), self.calls)

    def test_failed_recheck_does_not_poweroff(self):
        with self.assertRaises(module.Refused):
            module.enqueue_poweroff(lambda: False, self.systemctl, self.lock)
        self.assertNotIn(('poweroff', '--no-block'), self.calls)

    def test_unreadable_jobs_and_systemd_failure_refuse(self):
        self.jobs = 'unparseable'
        with self.assertRaises(module.Refused):
            module.recover_if_safe(lambda: None, self.systemctl, self.lock)
        def failed(*args):
            raise subprocess.TimeoutExpired(args, 30)
        with self.assertRaises(module.Refused):
            module.recover_if_safe(lambda: None, failed, self.lock)

    def test_recovery_waits_for_enqueue_then_refuses(self):
        entered, release = multiprocessing.Event(), multiprocessing.Event()
        result = multiprocessing.Queue()
        halt = multiprocessing.Process(target=enqueue, args=(self.lock, entered, release))
        halt.start()
        self.addCleanup(lambda: halt.terminate() if halt.is_alive() else None)
        self.assertTrue(entered.wait(5))
        recovery = multiprocessing.Process(target=attempt_recovery,
                                           args=(self.lock, entered, release, result))
        recovery.start()
        self.addCleanup(lambda: recovery.terminate() if recovery.is_alive() else None)
        release.set()
        halt.join(5)
        recovery.join(5)
        self.assertEqual(halt.exitcode, 0)
        self.assertEqual(recovery.exitcode, 0)
        self.assertEqual(result.get(timeout=1), 'refused')

    def test_systemctl_accepts_observable_degraded_state(self):
        result = subprocess.CompletedProcess(['systemctl'], 1, 'degraded\n', '')
        with mock.patch.object(module.subprocess, 'run', return_value=result):
            self.assertEqual(module._systemctl('is-system-running'), 'degraded\n')
            with self.assertRaises(subprocess.CalledProcessError):
                module._systemctl('list-jobs', '--no-legend', '--plain')

    def test_recovery_runs_when_no_shutdown(self):
        self.assertEqual(module.recover_if_safe(lambda: 42, self.systemctl, self.lock), 42)


if __name__ == '__main__':
    unittest.main()
