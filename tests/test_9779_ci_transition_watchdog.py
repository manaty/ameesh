import importlib.util
import pathlib
import subprocess
import unittest

PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-watchdog.py'
spec = importlib.util.spec_from_file_location('ci_watchdog_9779', PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class WatchdogTest(unittest.TestCase):
    def test_arms_transient_timer_with_default_shutdown_dependencies(self):
        calls = []
        def run(args):
            calls.append(args)
            return 'ActiveState=active\nSubState=waiting\n' if args[0] == 'systemctl' else ''
        self.assertEqual(module.arm(42, 120, run), 'ameesh-ci-resume-42.timer')
        self.assertEqual(calls[0], ['systemd-run', '--unit=ameesh-ci-resume-42',
                                    '--on-active=120s', '--property=DefaultDependencies=yes',
                                    module.RESUME, '42'])
        self.assertEqual(calls[1], ['systemctl', 'show', '--property=ActiveState,SubState',
                                    'ameesh-ci-resume-42.timer'])

    def test_failure_is_never_an_armed_timer(self):
        with self.assertRaises(module.Refused):
            module.arm(1, 60, lambda args: 'inactive')
        def fail(args):
            raise subprocess.TimeoutExpired(args, 30)
        with self.assertRaises(module.Refused):
            module.arm(1, 60, fail)
        for epoch, seconds in [(True, 60), (0, 60), (1, 1), (1, 3601)]:
            with self.assertRaises(ValueError):
                module.arm(epoch, seconds)

    def test_expired_or_unreadable_timer_refuses_subsequent_action(self):
        module.require_armed(42, lambda argv: 'ActiveState=active\nSubState=waiting\n')
        for state in ('ActiveState=active\nSubState=elapsed\n',
                      'ActiveState=inactive\nSubState=dead\n',
                      'ActiveState=active\n',
                      'ActiveState=active\nActiveState=active\nSubState=waiting\n', ''):
            with self.assertRaises(module.Refused):
                module.require_armed(42, lambda argv: state)
        def unavailable(argv):
            raise subprocess.TimeoutExpired(argv, 30)
        with self.assertRaises(module.Refused):
            module.require_armed(42, unavailable)


if __name__ == '__main__':
    unittest.main()
