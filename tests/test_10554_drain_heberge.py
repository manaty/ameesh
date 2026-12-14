# SPDX-License-Identifier: AGPL-3.0-only
"""#10554 : un job qu'aucun runner auto-hébergé du dépôt ne peut prendre
(macos-26, hébergé GitHub) ne retient pas l'arrêt des VM CI Linux ; un job
aux labels ambigus le retient toujours (précédent #7935)."""
import unittest
from ameesh.ci_transition_guard import Unreadable, before_drain, after_drain

LINUX = [{'name': 'self-hosted'}, {'name': 'Linux'}, {'name': 'X64'}]


class HostedJobsTest(unittest.TestCase):
    def setUp(self):
        self.runners = {'total_count': 2, 'runners': [
            {'name': 'ci-1-1', 'status': 'online', 'busy': False, 'labels': LINUX},
            {'name': 'ci-2-1', 'status': 'offline', 'busy': False, 'labels': LINUX}]}
        self.runs = {'total_count': 1, 'workflow_runs': [{'id': 49369558312}]}
        self.set_jobs([{'status': 'queued', 'labels': ['macos-26'], 'runner_name': None}] * 5)

    def set_jobs(self, jobs):
        self.jobs = {'total_count': len(jobs), 'jobs': jobs}

    def read(self, path):
        if '/actions/runners?' in path:
            return self.runners
        if '/jobs?' in path:
            return self.jobs
        return self.runs

    def before(self):
        return before_drain(self.read, 'manaty/ameesh', {'ci-1-1'})

    def after(self):
        return after_drain(self.read, 'manaty/ameesh', {'ci-1-1'})

    def test_queued_macos_jobs_do_not_hold_linux_drain(self):
        # Rejeu du constat de #8026 (14/12 20:24Z) : cinq jobs macos-26 en file.
        self.assertTrue(self.before())
        self.assertTrue(self.after())

    def test_running_hosted_job_off_target_does_not_hold(self):
        self.set_jobs([{'status': 'in_progress', 'labels': ['MacOS-26'],
                        'runner_name': 'GitHub Actions 12'}])
        self.assertTrue(self.before())
        self.assertTrue(self.after())

    def test_job_a_registered_runner_could_take_holds(self):
        for labels in (['self-hosted', 'linux'], ['linux'], ['self-hosted', 'gpu']):
            self.set_jobs([{'status': 'queued', 'labels': labels, 'runner_name': None}])
            self.assertFalse(self.before(), labels)

    def test_unknown_labels_hold(self):
        # B de ameesh-cx2 : un label inconnu de tous n'est pas une preuve
        # d'hébergement GitHub.
        for labels in (['gpu-custom'], ['macos-26', 'gpu-custom'], ['self-hosted', 'macos-26'],
                       ['macos-26-gpu-custom'], ['ubuntu-99-invented'], ['ubuntu-24.04-arm-x'],
                       ['macos-26-intel-large'], ['windows-latest-gpu']):
            self.set_jobs([{'status': 'queued', 'labels': labels, 'runner_name': None}])
            self.assertFalse(self.before(), labels)
            self.set_jobs([{'status': 'in_progress', 'labels': labels, 'runner_name': 'x'}])
            self.assertFalse(self.after(), labels)

    def test_hosted_image_carried_by_a_registered_runner_holds(self):
        self.runners['runners'][1]['labels'] = LINUX + [{'name': 'ubuntu-24.04'}]
        self.set_jobs([{'status': 'queued', 'labels': ['ubuntu-24.04'], 'runner_name': None}])
        self.assertFalse(self.before())
        for labels in (['ubuntu-latest'], ['windows-2025'], ['macos-26-intel'], ['ubuntu-24.04-arm'],
                       ['macos-latest-xlarge'], ['windows-11-arm']):
            self.set_jobs([{'status': 'queued', 'labels': labels, 'runner_name': None}])
            self.assertTrue(self.before(), labels)

    def test_ambiguous_labels_hold(self):
        for job in ({'status': 'queued'}, {'status': 'queued', 'labels': []},
                    {'status': 'queued', 'labels': None},
                    {'status': 'in_progress', 'labels': ['macos-26'], 'runner_name': 'ci-1-1'}):
            self.set_jobs([job])
            self.assertFalse(self.before(), job)
        self.set_jobs([{'status': 'in_progress', 'labels': ['macos-26'], 'runner_name': 'ci-2-1'}])
        self.assertFalse(self.after())

    def test_runner_without_readable_labels_exempts_nothing(self):
        del self.runners['runners'][1]['labels']
        self.assertFalse(self.before())
        self.set_jobs([{'status': 'in_progress', 'labels': ['macos-26'],
                        'runner_name': 'GitHub Actions 12'}])
        self.assertFalse(self.after())

    def test_malformed_labels_refuse(self):
        self.set_jobs([{'status': 'queued', 'labels': 'macos-26'}])
        with self.assertRaises(Unreadable):
            self.before()
        self.set_jobs([{'status': 'in_progress', 'labels': ['macos-26', 3]}])
        with self.assertRaises(Unreadable):
            self.after()


if __name__ == '__main__':
    unittest.main()
