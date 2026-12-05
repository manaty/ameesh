# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from unittest import mock
from datetime import datetime, timezone

from ameesh.ci_runner_loss import runner_loss_reason
from ameesh import ci_runner_loss


class RunnerLossTest(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        self.job = {'runner_name': 'ci-1-1', 'conclusion': 'failure',
                    'completed_at': '2026-12-04T10:01:00Z',
                    'steps': [{'status': 'completed'}]}

    def reason(self, annotations, job=None):
        return runner_loss_reason(job or self.job, {'ci-1-1'}, self.start, annotations)

    def test_pending_loss_is_exposed_as_an_alert(self):
        db = mock.Mock()
        db.query.side_effect = [[dict(repo='manaty/ameesh', run_id=7, run_attempt=2,
                                      job_id=42, host='ci-1', runner_name='ci-1-1',
                                      state='pending', since=123)], []]
        alert = ci_runner_loss.alerts(db)[0]
        self.assertEqual((alert['type'], alert['run_attempt'], alert['job_id']),
                         ('ci_runner_lost', 2, 42))
        from ameesh.exploitation import alert_key
        self.assertNotEqual(alert_key(alert), alert_key(dict(alert, job_id=43)))

    def test_fake_github_loss_is_recorded_and_retry_is_idempotent(self):
        job = dict(self.job, id=42, status='completed')
        def read(path):
            if '/check-runs/' in path:
                raise AssertionError('Checks access must not be used')
            if '/jobs?' in path:
                return {'total_count': 1, 'jobs': [job]}
            runs = ([{'id': 7, 'run_attempt': 1, 'head_sha': 'a' * 40, 'updated_at': '2026-12-04T10:02:00Z'}]
                    if 'status=completed' in path else [])
            return {'total_count': len(runs), 'workflow_runs': runs}

        class Queue:
            def __init__(self):
                self.events = {}

            def ci_runner_loss_emit(self, host, event):
                self.events.setdefault((event['repo'], event['run_id'], event['run_attempt'], event['job_id']),
                                       (host, event.copy()))

        queue = Queue()
        for _ in range(2):
            ci_runner_loss.inspect_and_record(read, 'manaty/ameesh', {'ci-1-1'},
                                             self.start, 'ci-1', queue)
        self.assertEqual(list(queue.events.values()), [
            ('ci-1', {'repo': 'manaty/ameesh', 'run_id': 7, 'job_id': 42,
                      'runner_name': 'ci-1-1', 'run_attempt': 1, 'head_sha': 'a' * 40,
                      'criterion': 'annotations unreadable'})])

    def test_inspection_is_not_acknowledged_if_a_loss_cannot_be_recorded(self):
        event = {'repo': 'example/project', 'run_id': 1, 'job_id': 2,
                 'runner_name': 'ci-1-1', 'criterion': 'annotations unreadable'}
        queue = mock.Mock()
        queue.ci_runner_loss_emit.side_effect = OSError('database unavailable')
        with mock.patch.object(ci_runner_loss, 'inspect_runs', return_value=[event]):
            with self.assertRaises(OSError):
                ci_runner_loss.inspect_and_record(None, 'example/project', {'ci-1-1'},
                                                  self.start, 'ci-1', queue)
        queue.ci_runner_loss_emit.assert_called_once_with('ci-1', event)

    def test_loss_annotation_and_unreadable_annotations(self):
        self.assertEqual(self.reason([{'message': 'Runner lost communication with the server.'}]),
                         'lost communication with the server')
        self.assertEqual(self.reason(None), 'annotations unreadable')
        self.assertEqual(self.reason([]), None)

    def test_completion_in_boundary_second_is_inspected(self):
        self.start = self.start.replace(microsecond=500000)
        self.job['completed_at'] = '2026-12-04T10:00:00Z'
        self.assertEqual(self.reason(None), 'annotations unreadable')

    def test_no_completed_step(self):
        self.job['steps'] = [{'status': 'in_progress'}]
        self.assertEqual(self.reason([]), 'no completed step')

    def test_only_target_runner_failed_after_quiesce(self):
        for change in ({'runner_name': 'ci-2-1'}, {'conclusion': 'success'},
                       {'completed_at': '2026-12-04T09:59:59Z'}):
            self.assertIsNone(self.reason(None, dict(self.job, **change)))

    def test_malformed_data_is_not_a_clear_result(self):
        with self.assertRaises(ValueError):
            self.reason([], dict(self.job, steps=None))
        with self.assertRaises(ValueError):
            self.reason([{}])


if __name__ == '__main__':
    unittest.main()


class InspectRunTest(unittest.TestCase):
    def test_event_and_unreadable_annotations(self):
        from ameesh.ci_runner_loss import inspect_run
        start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        job = {'id': 42, 'status': 'completed', 'runner_name': 'ci-1-1',
               'conclusion': 'failure', 'completed_at': '2026-12-04T10:01:00Z',
               'steps': [{'status': 'completed'}]}
        def read(path):
            if '/jobs?' in path:
                return {'total_count': 1, 'jobs': [job]}
            raise OSError('unavailable')
        self.assertEqual(inspect_run(read, 'manaty/ameesh', 7, {'ci-1-1'}, start),
                         [{'repo': 'manaty/ameesh', 'run_id': 7, 'job_id': 42,
                           'runner_name': 'ci-1-1', 'criterion': 'annotations unreadable'}])

    def test_incomplete_listing_refused(self):
        from ameesh.ci_runner_loss import inspect_run
        with self.assertRaises(ValueError):
            inspect_run(lambda _: {'total_count': 2, 'jobs': []}, 'manaty/ameesh', 7,
                        {'ci-1-1'}, datetime.now(timezone.utc))


class InspectRunsTest(unittest.TestCase):
    def test_running_workflow_can_contain_lost_completed_job(self):
        from ameesh.ci_runner_loss import inspect_runs
        start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        job = {'id': 42, 'status': 'completed', 'runner_name': 'ci-1-1',
               'conclusion': 'failure', 'completed_at': '2026-12-04T10:01:00Z',
               'steps': []}
        def read(path):
            if '/annotations?' in path:
                return []
            if '/jobs?' in path:
                return {'total_count': 2, 'jobs': [job, {'id': 43, 'status': 'in_progress'}]}
            if 'status=in_progress' in path:
                return {'total_count': 1, 'workflow_runs': [
                    {'id': 7, 'run_attempt': 1, 'head_sha': 'a' * 40, 'updated_at': '2026-12-04T10:02:00Z'}]}
            return {'total_count': 0, 'workflow_runs': []}
        events = inspect_runs(read, 'manaty/ameesh', {'ci-1-1'}, start)
        self.assertEqual([(e['run_id'], e['job_id'], e['criterion']) for e in events],
                         [(7, 42, 'annotations unreadable')])

    def test_incomplete_listing_is_not_a_clear_result(self):
        from ameesh.ci_runner_loss import inspect_runs
        with self.assertRaises(ValueError):
            inspect_runs(lambda _: {'total_count': 101, 'workflow_runs': []},
                         'manaty/ameesh', {'ci-1-1'}, datetime.now(timezone.utc))

class PaginatedInspectionTest(unittest.TestCase):
    def test_loss_on_second_job_page_and_duplicate_page_rejected(self):
        start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        first = [{'id': i, 'status': 'in_progress'} for i in range(1, 101)]
        lost = {'id': 101, 'status': 'completed', 'runner_name': 'ci-1-1',
                'conclusion': 'failure', 'completed_at': '2026-12-04T10:01:00Z',
                'steps': []}
        def read(path):
            if '/annotations?' in path:
                return []
            return {'total_count': 101, 'jobs': [lost] if '&page=2' in path else first}
        events = ci_runner_loss.inspect_run(read, 'manaty/ameesh', 7, {'ci-1-1'}, start)
        self.assertEqual([(e['job_id'], e['criterion']) for e in events], [(101, 'annotations unreadable')])
        def duplicate(path):
            return {'total_count': 101, 'jobs': [first[0]] if '&page=2' in path else first}
        with self.assertRaises(ValueError):
            ci_runner_loss.inspect_run(duplicate, 'manaty/ameesh', 7, {'ci-1-1'}, start)

    def test_completed_history_is_paginated_and_recent_run_is_inspected(self):
        start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        old = [{'id': i, 'updated_at': '2026-12-03T00:00:00Z'} for i in range(1, 101)]
        recent = {'id': 101, 'run_attempt': 1, 'head_sha': 'a' * 40, 'updated_at': '2026-12-04T10:01:00Z'}
        def read(path):
            if 'status=completed' in path:
                return {'total_count': 101, 'workflow_runs': [recent] if '&page=2' in path else old}
            return {'total_count': 0, 'workflow_runs': []}
        with mock.patch.object(ci_runner_loss, 'inspect_run', return_value=[{'job_id': 9}]) as inspect:
            self.assertEqual(ci_runner_loss.inspect_runs(read, 'manaty/ameesh', {'ci-1-1'}, start), [{'job_id': 9, 'run_attempt': 1, 'head_sha': 'a' * 40}])
        self.assertEqual(inspect.call_args.args[2], 101)

    def test_changed_or_duplicate_pages_refuse_inspection(self):
        start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        old = [{'id': i, 'updated_at': '2026-12-03T00:00:00Z'} for i in range(1, 101)]
        for second in ({'total_count': 102, 'workflow_runs': [old[0]]},
                       {'total_count': 101, 'workflow_runs': [old[0]]}):
            def read(path):
                if 'status=completed' in path:
                    return second if '&page=2' in path else {'total_count': 101, 'workflow_runs': old}
                return {'total_count': 0, 'workflow_runs': []}
            with self.assertRaises(ValueError):
                ci_runner_loss.inspect_runs(read, 'manaty/ameesh', {'ci-1-1'}, start)
