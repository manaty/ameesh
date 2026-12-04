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
        self.thawed = []

    def state(self, unit):
        return self.states[unit]

    def thaw(self, unit, state):
        self.thawed.append(unit)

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
        self.assertEqual(self.systemd.thawed, [R1, R2])
        with self.assertRaises(FileNotFoundError):
            self.journal.read()

    def test_failure_retains_all_obligations_for_retry(self):
        self.systemd.fail = True
        with self.assertRaises(OSError):
            resume_module.resume(self.journal, 5, self.systemd)
        self.assertEqual(self.journal.read()['units'], [R1, R2])
        self.systemd.fail = False
        resume_module.resume(self.journal, 5, self.systemd)

    def test_real_freezer_is_thawed_before_active_is_accepted(self):
        group = pathlib.Path(self.tmp.name, 'system.slice', R1)
        group.mkdir(parents=True)
        freezer = group / 'cgroup.freeze'
        freezer.write_text('1')
        systemd = resume_module.Systemd(cgroup_root=self.tmp.name)
        systemd._run = lambda *args: '/system.slice/' + R1
        systemd.thaw(R1, 'active')
        self.assertEqual(freezer.read_text(), '0')

    def test_active_runner_without_cgroup_is_refused(self):
        systemd = resume_module.Systemd(cgroup_root=self.tmp.name)
        systemd._run = lambda *args: ''
        with self.assertRaises(resume_module.Refused):
            systemd.thaw(R1, 'active')
        systemd.thaw(R1, 'inactive')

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
