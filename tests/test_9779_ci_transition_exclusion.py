import importlib.util
import pathlib
import subprocess
import tempfile
import unittest

PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-exclusion.py'
spec = importlib.util.spec_from_file_location('ci_transition_exclusion', PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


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

    def test_recovery_runs_when_no_shutdown(self):
        self.assertEqual(module.recover_if_safe(lambda: 42, self.systemctl, self.lock), 42)


if __name__ == '__main__':
    unittest.main()
