import contextlib
import importlib.util
import pathlib
import re
import unittest
from unittest import mock

PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-prepare.py'
spec = importlib.util.spec_from_file_location('ci_prepare_9779', PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class PrepareTest(unittest.TestCase):
    def test_journal_and_timer_are_prepared_under_exclusion(self):
        events = []
        @contextlib.contextmanager
        def lock():
            events.append('lock')
            yield
            events.append('unlock')
        exclusion = mock.Mock(transition_lock=lock)
        exclusion.ensure_not_stopping.side_effect = lambda: events.append('check')
        journal, watchdog = mock.Mock(), mock.Mock()
        journal.begin.side_effect = lambda epoch: events.append(('journal', epoch))
        watchdog.arm.side_effect = lambda epoch, delay: events.append(('timer', epoch, delay))
        module.prepare(7, 60, journal, watchdog, exclusion)
        self.assertEqual(events, ['lock', 'check', ('journal', 7), ('timer', 7, 60), 'unlock'])

    def test_no_journaled_freeze_when_timer_expired(self):
        journal, watchdog = mock.Mock(), mock.Mock()
        watchdog.require_armed.side_effect = RuntimeError('expired')
        with self.assertRaises(RuntimeError):
            module.before_stop(7, journal, watchdog)('actions.runner.x.service')
        journal.record.assert_not_called()
        watchdog.require_armed.side_effect = None
        module.before_stop(7, journal, watchdog)('actions.runner.x.service')
        journal.record.assert_called_once_with(7, 'actions.runner.x.service')

    def test_composed_pass_requires_every_enrolled_runner_and_live_timer(self):
        unit = 'actions.runner.example.service'
        exclusion = mock.Mock()
        exclusion.transition_lock.side_effect = contextlib.nullcontext
        journal, watchdog, host, drain = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        drain.UNIT_RE = re.compile(r'^actions\.runner\.[A-Za-z0-9_.@-]+\.service$')
        drain.runner_units.side_effect = lambda units: list(units)
        host.active_units.side_effect = [[unit], []]
        journal.read.return_value = {'epoch': 7, 'units': [unit]}
        def one_pass(h, *args):
            h.before_stop(unit)
            return []
        drain.one_pass.side_effect = one_pass
        module.drain_once(7, 60, {unit}, journal, watchdog, exclusion, drain, host)
        journal.record.assert_called_once_with(7, unit)
        self.assertEqual(watchdog.require_armed.call_count, 2)

    def test_incomplete_pass_leaves_recovery_obligation(self):
        unit = 'actions.runner.example.service'
        exclusion = mock.Mock()
        exclusion.transition_lock.side_effect = contextlib.nullcontext
        journal, watchdog, host, drain = mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock()
        drain.UNIT_RE = re.compile(r'^actions\.runner\.[A-Za-z0-9_.@-]+\.service$')
        drain.runner_units.side_effect = lambda units: list(units)
        host.active_units.return_value = [unit]
        drain.one_pass.return_value = [unit]
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            module.drain_once(7, 60, {unit}, journal, watchdog, exclusion, drain, host)
        journal.begin.assert_called_once_with(7)
        journal.clear.assert_not_called()


class HaltTest(unittest.TestCase):
    def setUp(self):
        self.unit = 'actions.runner.example.service'
        self.expected = {self.unit}
        self.journal, self.watchdog = mock.Mock(), mock.Mock()
        self.exclusion, self.drain, self.host, self.systemd = [mock.Mock() for _ in range(4)]
        self.drain.UNIT_RE = re.compile(r'^actions\.runner\.[A-Za-z0-9_.@-]+\.service$')
        self.drain.runner_units.side_effect = lambda units: list(units)
        self.host.active_units.return_value = []
        self.systemd.state.return_value = 'inactive'
        self.journal.read.return_value = {'epoch': 7, 'units': [self.unit]}
        self.exclusion.enqueue_poweroff.side_effect = lambda check: check()

    def halt(self):
        module.halt_once(7, self.expected, self.journal, self.watchdog,
                         self.exclusion, self.drain, self.host, self.systemd)

    def test_halt_checks_journal_runner_states_and_armed_watchdog(self):
        self.halt()
        self.systemd.state.assert_called_once_with(self.unit)
        self.watchdog.require_armed.assert_called_once_with(7)

    def test_stale_epoch_incomplete_stop_and_expired_timer_refuse(self):
        self.journal.read.return_value['epoch'] = 8
        with self.assertRaises(RuntimeError):
            self.halt()
        self.journal.read.return_value['epoch'] = 7
        self.systemd.state.return_value = 'deactivating'
        with self.assertRaises(RuntimeError):
            self.halt()
        self.systemd.state.return_value = 'inactive'
        self.watchdog.require_armed.side_effect = RuntimeError('expired')
        with self.assertRaises(RuntimeError):
            self.halt()


if __name__ == '__main__':
    unittest.main()
