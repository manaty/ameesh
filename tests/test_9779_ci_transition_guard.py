# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from ameesh.ci_transition_guard import Unreadable, before_drain, after_drain, runners_online


class BeforeDrainTest(unittest.TestCase):
    def setUp(self):
        self.runners = {'total_count': 1, 'runners': [
            {'name': 'ci-1-1', 'status': 'online', 'busy': False}]}
        self.runs = {'total_count': 0, 'workflow_runs': []}
        self.jobs = {'total_count': 0, 'jobs': []}

    def read(self, path):
        if '/actions/runners?' in path:
            return self.runners
        if '/jobs?' in path:
            return self.jobs
        return self.runs

    def guard(self):
        return before_drain(self.read, 'manaty/ameesh', {'ci-1-1'})

    def test_idle_and_busy_or_offline_runner(self):
        self.assertTrue(self.guard())
        self.runners['runners'][0]['busy'] = True
        self.assertFalse(self.guard())
        self.runners['runners'][0].update(busy=False, status='offline')
        self.assertFalse(self.guard())

    def test_return_requires_every_named_runner_online(self):
        self.assertTrue(runners_online(self.read, 'manaty/ameesh', {'ci-1-1'}))
        self.runners['runners'][0]['status'] = 'offline'
        self.assertFalse(runners_online(self.read, 'manaty/ameesh', {'ci-1-1'}))
        with self.assertRaises(Unreadable):
            runners_online(self.read, 'manaty/ameesh', {'ci-1-1', 'ci-1-2'})

    def test_queued_or_running_job_refuses(self):
        self.runs = {'total_count': 1, 'workflow_runs': [{'id': 42}]}
        for status in ('queued', 'in_progress'):
            self.jobs = {'total_count': 1, 'jobs': [{'status': status}]}
            self.assertFalse(self.guard())

    def test_truncation_missing_identity_and_read_error_refuse(self):
        self.runners['total_count'] = 2
        with self.assertRaises(Unreadable):
            self.guard()
        self.runners = {'total_count': 0, 'runners': []}
        with self.assertRaises(Unreadable):
            self.guard()
        def failed(_):
            raise OSError('secret must not appear in error')
        with self.assertRaisesRegex(Unreadable, '^GitHub read failed$'):
            before_drain(failed, 'manaty/ameesh', {'ci-1-1'})


    def test_after_drain_refuses_running_or_target_assignment(self):
        self.runs = {'total_count': 1, 'workflow_runs': [{'id': 42}]}
        self.jobs = {'total_count': 1, 'jobs': [{'status': 'in_progress', 'runner_name': 'other'}]}
        self.assertFalse(after_drain(self.read, 'manaty/ameesh', {'ci-1-1'}))
        self.jobs['jobs'][0] = {'status': 'queued', 'runner_name': 'ci-1-1'}
        self.assertFalse(after_drain(self.read, 'manaty/ameesh', {'ci-1-1'}))
        self.jobs['jobs'][0] = {'status': 'queued', 'runner_name': None}
        self.assertTrue(after_drain(self.read, 'manaty/ameesh', {'ci-1-1'}))
        self.jobs['total_count'] = 2
        with self.assertRaises(Unreadable):
            after_drain(self.read, 'manaty/ameesh', {'ci-1-1'})


if __name__ == '__main__':
    unittest.main()
