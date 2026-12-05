# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from ameesh.ci_loss_inspection import github_candidate, inspect_due


class InspectionTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        self.queue = mock.Mock()
        self.queue.ci_inspection_due.return_value = [dict(
            epoch=1, scans=0, host='ci-1', candidates=[{'job_id': 3}],
            deadline_at=self.now + timedelta(hours=2))]
        self.queue.ci_inspection_complete_scan.side_effect = lambda _epoch, _scans, state: state
        self.queue.ci_inspection_record_loss.return_value = True

    def test_empty_scan_stays_open_then_terminal_loss_is_persisted(self):
        inspect = mock.Mock(return_value=(False, []))
        self.assertEqual(inspect_due(self.queue, self.now, inspect), [(1, 'open')])
        self.queue.ci_inspection_record_loss.assert_not_called()
        event = {'job_id': 3}
        inspect.return_value = (True, [event])
        self.assertEqual(inspect_due(self.queue, self.now, inspect), [(1, 'closed')])
        self.queue.ci_inspection_record_loss.assert_called_once_with(1, 'ci-1', event)

    def test_deadline_is_indeterminate_without_network(self):
        inspect = mock.Mock()
        self.assertEqual(inspect_due(self.queue, self.now + timedelta(hours=2), inspect),
                         [(1, 'indeterminate')])
        inspect.assert_not_called()
        self.queue.ci_inspection_record_loss.assert_not_called()

    def test_unreadable_candidate_keeps_obligation_open(self):
        inspect = mock.Mock(side_effect=OSError('unavailable'))
        self.assertEqual(inspect_due(self.queue, self.now, inspect), [(1, 'open')])
        self.queue.ci_inspection_record_loss.assert_not_called()

    def test_persistence_failure_prevents_completion(self):
        self.queue.ci_inspection_record_loss.side_effect = OSError('database unavailable')
        with self.assertRaises(OSError):
            inspect_due(self.queue, self.now, lambda *_: (True, [{'job_id': 3}]))
        self.queue.ci_inspection_complete_scan.assert_not_called()

    def test_candidate_remains_open_until_a_conclusion_is_read(self):
        candidate = dict(kind='job', run_id=7, run_attempt=2, head_sha='a' * 40,
                         job_id=3, runner_name='ci-1-1',
                         quiesce_started='2026-12-05T00:00:00Z')
        obligation = {'repo': 'example/project'}
        read = mock.Mock(return_value={'id': 3, 'run_id': 7, 'status': 'in_progress'})
        self.assertEqual(github_candidate(read, obligation, candidate), (False, []))
        read.return_value = dict(id=3, run_id=7, status='completed', conclusion='failure',
                                 runner_name='ci-1-1', completed_at='2026-12-05T00:02:00Z',
                                 steps=[])
        done, losses = github_candidate(read, obligation, candidate)
        self.assertTrue(done)
        self.assertEqual((losses[0]['run_attempt'], losses[0]['criterion']),
                         (2, 'annotations unreadable'))

    def test_worker_loads_read_only_credential_and_runs_inspections(self):
        from pathlib import Path
        from ameesh import vm_adapter
        db = mock.Mock()
        with mock.patch.object(vm_adapter, 'github_credential_env', return_value={'token': 'token'}) as credential, \
             mock.patch('ameesh.ci_github_reader.GitHubReader') as reader, \
             mock.patch('ameesh.ci_loss_inspection.inspect_due', return_value=[(1, 'closed')]) as inspect:
            self.assertEqual(vm_adapter.run_ci_inspection_tick(db, '/credentials'), [(1, 'closed')])
        credential.assert_called_once_with(Path('/credentials/github-ci.env'))
        reader.assert_called_once_with('token')
        self.assertIs(inspect.call_args.args[0].db, db)

class CandidateEvidenceTest(unittest.TestCase):
    def test_idle_runner_needs_no_obligation_candidates(self):
        from ameesh.ci_transition_guard import halt_candidates
        read = mock.Mock(return_value={'total_count': 1, 'runners': [
            {'name': 'ci-1-1', 'busy': False}]})
        self.assertEqual(halt_candidates(read, 'example/project', {'ci-1-1'},
                                        datetime.now(timezone.utc)), [])
        self.assertEqual(read.call_count, 1)

    def test_unidentified_busy_runner_keeps_in_progress_runs(self):
        from ameesh.ci_transition_guard import halt_candidates
        def read(path):
            if '/actions/runners?' in path:
                return {'total_count': 1, 'runners': [{'name': 'ci-1-1', 'busy': True}]}
            if 'status=in_progress' in path:
                return {'total_count': 1, 'workflow_runs': [{'id': 7, 'run_attempt': 2,
                                                             'head_sha': 'a' * 40}]}
            if 'status=queued' in path:
                return {'total_count': 0, 'workflow_runs': []}
            return {'total_count': 0, 'jobs': []}
        candidates = halt_candidates(read, 'example/project', {'ci-1-1'},
                                     datetime.now(timezone.utc))
        self.assertEqual([(c['kind'], c['run_id']) for c in candidates], [('run', 7)])


if __name__ == '__main__':
    unittest.main()
