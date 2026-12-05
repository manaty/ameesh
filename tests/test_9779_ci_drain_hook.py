import importlib.util
import pathlib
import tempfile
import unittest
from unittest import mock

PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-runner-drain.py'
spec = importlib.util.spec_from_file_location('ci_drain_9779', PATH)
drain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drain)
prepare_spec = importlib.util.spec_from_file_location('ci_prepare_hook_9779', PATH.with_name('ci-transition-prepare.py'))
prepare = importlib.util.module_from_spec(prepare_spec)
prepare_spec.loader.exec_module(prepare)
UNIT = 'actions.runner.manaty-ameesh.ci-1.service'


class DrainHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.group = root / 'system.slice' / UNIT
        self.group.mkdir(parents=True)
        (self.group / 'cgroup.freeze').write_text('0')
        self.steps = []
        self.host = drain.Host(cgroup_root=str(root), lock=str(root / 'lock'),
                               before_stop=lambda unit: self.steps.append(('record', unit)))
        self.host._run = lambda args: {'Restart': 'no', 'RestartForceExitStatus': '',
                                      'ControlGroup': '/system.slice/' + UNIT,
                                      'ActiveState': 'active'}[args[3]]
        self.host._set_freezer = lambda group, value: self.steps.append(('freeze', value))
        self.host._wait_event = lambda *args, **kwargs: None
        self.host._kill_frozen = lambda group: self.steps.append(('kill', group))
        self.host.act = lambda verb, unit: self.steps.append((verb, unit))

    def test_records_before_freezing_and_killing(self):
        with mock.patch.object(drain, 'busy', return_value=False):
            self.assertTrue(self.host.act_if_idle('stop', UNIT))
        self.assertEqual([x[0] for x in self.steps], ['record', 'freeze', 'kill', 'freeze', 'stop'])

    def test_record_failure_thaws_without_kill(self):
        def fail(unit):
            raise OSError('journal unavailable')
        self.host.before_stop = fail
        with mock.patch.object(drain, 'busy', return_value=False):
            with self.assertRaises(OSError):
                self.host.act_if_idle('stop', UNIT)
        self.assertEqual(self.steps, [])

    def test_expired_watchdog_prevents_freeze(self):
        watchdog, journal = mock.Mock(), mock.Mock()
        watchdog.require_armed.side_effect = RuntimeError('timer expired')
        self.host.before_stop = prepare.before_stop(7, journal, watchdog)
        with self.assertRaises(RuntimeError):
            self.host.act_if_idle('stop', UNIT)
        self.assertEqual(self.steps, [])
        journal.record.assert_not_called()

    def test_busy_is_recorded_but_restart_does_not_record_stop(self):
        with mock.patch.object(drain, 'busy', return_value=True):
            self.assertFalse(self.host.act_if_idle('stop', UNIT))
        self.assertEqual(self.steps, [('record', UNIT), ('freeze', '1'), ('freeze', '0')])
        self.steps.clear()
        with mock.patch.object(drain, 'busy', return_value=False):
            self.assertTrue(self.host.act_if_idle('restart', UNIT))
        self.assertNotIn('record', [x[0] for x in self.steps])


if __name__ == '__main__':
    unittest.main()
