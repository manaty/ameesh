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


if __name__ == '__main__':
    unittest.main()
