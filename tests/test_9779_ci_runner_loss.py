# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from datetime import datetime, timezone

from ameesh.ci_runner_loss import runner_loss_reason


class RunnerLossTest(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        self.job = {'runner_name': 'ci-1-1', 'conclusion': 'failure',
                    'completed_at': '2026-12-04T10:01:00Z',
                    'steps': [{'status': 'completed'}]}

    def reason(self, annotations, job=None):
        return runner_loss_reason(job or self.job, {'ci-1-1'}, self.start, annotations)

    def test_loss_annotation_and_unreadable_annotations(self):
        self.assertEqual(self.reason([{'message': 'Runner lost communication with the server.'}]),
                         'lost communication with the server')
        self.assertEqual(self.reason(None), 'annotations unreadable')
        self.assertEqual(self.reason([]), None)

    def test_no_completed_step(self):
        self.job['steps'] = [{'status': 'in_progress'}]
        self.assertEqual(self.reason([]), 'no completed step')

    def test_only_target_runner_failed_after_quiesce(self):
        for change in ({'runner_name': 'ci-2-1'}, {'conclusion': 'success'},
                       {'completed_at': '2026-12-04T10:00:00Z'}):
            self.assertIsNone(self.reason(None, dict(self.job, **change)))

    def test_malformed_data_is_not_a_clear_result(self):
        with self.assertRaises(ValueError):
            self.reason([], dict(self.job, steps=None))
        with self.assertRaises(ValueError):
            self.reason([{}])


if __name__ == '__main__':
    unittest.main()
