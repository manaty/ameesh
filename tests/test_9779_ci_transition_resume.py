import importlib.util
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / 'deploy/ci-flotte'
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

journal_module = load('ci_journal_resume_test', 'ci-transition-journal.py')
resume_module = load('ci_resume_test', 'ci-transition-resume.py')
R1 = 'actions.runner.manaty-ameesh.ci-1.service'
R2 = 'actions.runner.manaty-ameesh.ci-2.service'


class Systemd:
    def __init__(self):
        self.states = {R1: 'inactive', R2: 'active'}
        self.started = []
        self.fail = False

    def state(self, unit):
        return self.states[unit]

    def start(self, unit):
        if self.fail:
            raise OSError('systemd unavailable')
        self.started.append(unit)
        self.states[unit] = 'active'


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.journal = journal_module.Journal(self.tmp.name)
        self.journal.begin(5)
        self.journal.record(5, R1)
        self.journal.record(5, R2)
        self.systemd = Systemd()

    def test_only_inactive_recorded_runner_started_and_journal_cleared(self):
        resume_module.resume(self.journal, 5, self.systemd)
        self.assertEqual(self.systemd.started, [R1])
        with self.assertRaises(FileNotFoundError):
            self.journal.read()

    def test_failure_retains_all_obligations_for_retry(self):
        self.systemd.fail = True
        with self.assertRaises(OSError):
            resume_module.resume(self.journal, 5, self.systemd)
        self.assertEqual(self.journal.read()['units'], [R1, R2])
        self.systemd.fail = False
        resume_module.resume(self.journal, 5, self.systemd)

    def test_fenced_epoch_and_transitional_state_refuse(self):
        with self.assertRaises(resume_module.Refused):
            resume_module.resume(self.journal, 6, self.systemd)
        self.systemd.states[R1] = 'deactivating'
        with self.assertRaises(resume_module.Refused):
            resume_module.resume(self.journal, 5, self.systemd)
        self.assertEqual(self.systemd.started, [])
        self.assertEqual(self.journal.read()['epoch'], 5)


if __name__ == '__main__':
    unittest.main()
