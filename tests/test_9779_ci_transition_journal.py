import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

PATH = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte/ci-transition-journal.py'
spec = importlib.util.spec_from_file_location('ci_transition_journal', PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
UNIT = 'actions.runner.manaty-ameesh.ci-1.service'


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = module.Journal(self.tmp.name)

    def test_records_are_idempotent_and_epoch_fenced(self):
        self.journal.begin(7)
        self.journal.record(7, UNIT)
        self.journal.record(7, UNIT)
        self.assertEqual(self.journal.read(), {'epoch': 7, 'units': [UNIT]})
        with self.assertRaises(module.Refused):
            self.journal.record(8, UNIT)
        with self.assertRaises(module.Refused):
            self.journal.clear(8)
        self.journal.clear(7)
        with self.assertRaises(FileNotFoundError):
            self.journal.read()

    def test_interrupted_write_keeps_previous_obligations(self):
        self.journal.begin(7)
        self.journal.record(7, UNIT)
        with mock.patch.object(module.os, 'replace', side_effect=OSError('power lost')):
            with self.assertRaises(OSError):
                self.journal.record(7, 'actions.runner.manaty-ameesh.ci-2.service')
        self.assertEqual(self.journal.read()['units'], [UNIT])
        self.assertEqual(os.listdir(self.tmp.name), ['transition.json'])

    def test_recovery_receipt_is_atomic_and_epoch_fenced(self):
        self.journal.begin(7)
        self.journal.record(7, UNIT)
        with mock.patch.object(module.os, 'replace', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.journal.clear(7)
        self.assertEqual(self.journal.read()['units'], [UNIT])
        self.journal.clear(7)
        self.assertEqual(self.journal.recovered(7)['units'], [UNIT])
        with self.assertRaises(module.Refused):
            self.journal.recovered(8)
        self.journal.begin(8)
        with self.assertRaises(module.Refused):
            self.journal.recovered(7)

    def test_rejects_existing_journal_and_untrusted_inputs(self):
        self.journal.begin(7)
        with self.assertRaises(module.Refused):
            self.journal.begin(8)
        with self.assertRaises(module.Refused):
            self.journal.record(7, '../../ssh.service')
        pathlib.Path(self.tmp.name, 'transition.json').write_text(json.dumps({'epoch': 7, 'units': ['ssh.service']}))
        with self.assertRaises(module.Refused):
            self.journal.read()

    def test_rejects_untrusted_directory_and_symlink(self):
        os.chmod(self.tmp.name, 0o755)
        with self.assertRaises(module.Refused):
            self.journal.begin(1)
        os.chmod(self.tmp.name, 0o700)
        os.symlink('/dev/null', pathlib.Path(self.tmp.name, 'transition.json'))
        with self.assertRaises(OSError):
            self.journal.read()


if __name__ == '__main__':
    unittest.main()
