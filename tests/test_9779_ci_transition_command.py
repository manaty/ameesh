# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util
import contextlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-command.py'
spec = importlib.util.spec_from_file_location('ci_transition_command', PATH)
command = importlib.util.module_from_spec(spec)
spec.loader.exec_module(command)
UNIT = 'actions.runner.example.service'
UNIT_RE = re.compile(r'^actions\.runner\.[A-Za-z0-9_.@-]+\.service$')


class CommandTest(unittest.TestCase):
    def test_enrollment_rejects_writable_or_symlinked_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config'
            path.write_text(json.dumps({'units': [UNIT], 'watchdog_seconds': 90}))
            path.chmod(0o644)
            info = path.stat()
            with mock.patch.object(command.os, 'fstat', return_value=mock.Mock(
                    st_mode=info.st_mode, st_uid=0, st_nlink=1, st_size=info.st_size)):
                self.assertEqual(command.enrollment(path, UNIT_RE)['units'], [UNIT])
            path.chmod(0o666)
            with mock.patch.object(command.os, 'fstat', return_value=mock.Mock(
                    st_mode=path.stat().st_mode, st_uid=0, st_nlink=1, st_size=info.st_size)):
                with self.assertRaises(ValueError):
                    command.enrollment(path, UNIT_RE)
            link = Path(tmp) / 'link'
            link.symlink_to(path)
            with self.assertRaises(OSError):
                command.enrollment(link, UNIT_RE)

    def test_verbs_dispatch_only_to_composed_operations(self):
        journal, watchdog, exclusion, drain, prepare, resume = [mock.Mock() for _ in range(6)]
        exclusion.transition_lock.return_value = contextlib.nullcontext()
        fence = mock.Mock()
        data = {'units': [UNIT], 'watchdog_seconds': 90}
        for verb in ('quiesce', 'resume', 'halt'):
            command.execute(verb, 7, data, journal, watchdog, exclusion, drain, prepare, resume, fence)
        prepare.drain_once.assert_called_once()
        prepare.halt_once.assert_called_once()
        exclusion.recover_if_safe.assert_called_once()
        with self.assertRaises(ValueError):
            command.execute('other', 7, data, journal, watchdog, exclusion, drain, prepare, resume, fence)

    def test_status_checks_under_exclusion_without_enqueuing_halt(self):
        import contextlib
        journal, watchdog, exclusion, drain, prepare, resume = [mock.Mock() for _ in range(6)]
        exclusion.transition_lock.return_value = contextlib.nullcontext()
        command.execute('status', 7, {'units': [UNIT], 'watchdog_seconds': 90},
                        journal, watchdog, exclusion, drain, prepare, resume, mock.Mock())
        exclusion.ensure_not_stopping.assert_called_once()
        prepare.ready_check.assert_called_once()
        prepare.halt_once.assert_not_called()

    def test_quiesce_retry_requires_complete_local_proof(self):
        journal, watchdog, exclusion, drain, prepare, resume = [mock.Mock() for _ in range(6)]
        exclusion.transition_lock.side_effect = contextlib.nullcontext
        prepare.drain_once.side_effect = RuntimeError('already drained')
        args = ('quiesce', 7, {'units': [UNIT], 'watchdog_seconds': 90},
                journal, watchdog, exclusion, drain, prepare, resume, mock.Mock())
        command.execute(*args)
        prepare.ready_check.assert_called_once()
        prepare.ready_check.side_effect = RuntimeError('incomplete proof')
        with self.assertRaisesRegex(RuntimeError, 'incomplete proof'):
            command.execute(*args)

    def test_main_rejects_invalid_requests_before_loading_any_code(self):
        with mock.patch.object(command.os, 'geteuid', return_value=0), \
             mock.patch.object(command, 'load') as load:
            for args in ([], ['halt', '0'], ['halt', '-1'], ['halt', '1', 'extra'],
                         ['arbitrary', '1'], ['halt', '9' * 40]):
                with self.assertRaises(ValueError):
                    command.main(args)
            load.assert_not_called()

    def test_closed_epoch_refuses_delayed_halt_before_dispatch(self):
        epoch_path = PATH.with_name('ci-transition-epoch.py')
        epoch_spec = importlib.util.spec_from_file_location('ci_epoch_command_test', epoch_path)
        epoch_module = importlib.util.module_from_spec(epoch_spec)
        epoch_spec.loader.exec_module(epoch_module)
        with tempfile.TemporaryDirectory() as directory:
            fence = epoch_module.Fence(directory)
            fence.apply(7, 'open')
            fence.apply(7, 'close')
            journal, watchdog, exclusion, drain, prepare, resume = [mock.Mock() for _ in range(6)]
            exclusion.transition_lock.return_value = contextlib.nullcontext()
            with self.assertRaises(epoch_module.Refused):
                command.execute('halt', 7, {'units': [UNIT]}, journal, watchdog,
                                exclusion, drain, prepare, resume, fence)
            prepare.halt_once.assert_not_called()
