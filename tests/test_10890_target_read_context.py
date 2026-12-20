"""Published target reads are shared only within a queue command/pass."""
import unittest
from unittest import mock

from ameesh import review_authors


class TargetReadContextTests(unittest.TestCase):
    def test_reads_once_per_repo_and_target_and_again_next_pass(self):
        with mock.patch.object(review_authors, '_published_target', side_effect=['a', 'b', 'c', 'd']) as read:
            with review_authors.target_read_context():
                self.assertEqual([review_authors.refreshed_target('/repo', 'main') for _ in range(10)], ['a'] * 10)
                with review_authors.target_read_context():
                    self.assertEqual(review_authors.refreshed_target('/repo', 'main'), 'a')
                self.assertEqual(review_authors.refreshed_target('/repo', 'develop'), 'b')
                self.assertEqual(review_authors.refreshed_target('/other', 'main'), 'c')
            with review_authors.target_read_context():
                self.assertEqual(review_authors.refreshed_target('/repo', 'main'), 'd')
            self.assertEqual(read.call_count, 4)

    def test_failure_is_never_replaced_by_a_local_or_previous_result(self):
        with mock.patch.object(review_authors, '_published_target', side_effect=['old', '', 'new']) as read:
            self.assertEqual(review_authors.refreshed_target('/repo', 'main'), 'old')
            with review_authors.target_read_context():
                self.assertEqual(review_authors.refreshed_target('/repo', 'main'), '')
                self.assertEqual(review_authors.refreshed_target('/repo', 'main'), '')
            self.assertEqual(review_authors.refreshed_target('/repo', 'main'), 'new')
            self.assertEqual(read.call_count, 3)

    def test_context_is_cleared_on_exception(self):
        with mock.patch.object(review_authors, '_published_target', side_effect=['a', 'b']):
            with self.assertRaises(RuntimeError):
                with review_authors.target_read_context():
                    review_authors.refreshed_target('/repo', 'main')
                    raise RuntimeError()
            self.assertEqual(review_authors.refreshed_target('/repo', 'main'), 'b')

    def test_queue_show_shares_reads_across_lots(self):
        from types import SimpleNamespace
        from ameesh import lot_class, merge_queue
        rows = [{'work_item_id': n} for n in range(5)]
        store = SimpleNamespace(work=SimpleNamespace(queue=lambda target: rows))
        def classify(db, lot, cfg=None):
            return {'class': review_authors.refreshed_target('/repo', 'main'), 'why': ''}
        args = SimpleNamespace(queue_command='show', target=None, json=True)
        with mock.patch.object(merge_queue.storage, 'of', return_value=store), \
             mock.patch.object(lot_class, 'of_lot', side_effect=classify), \
             mock.patch.object(review_authors, '_published_target', return_value='fresh') as read, \
             mock.patch('builtins.print'):
            self.assertEqual(merge_queue.run(None, None, args), 0)
            self.assertEqual(merge_queue.run(None, None, args), 0)
        self.assertEqual(read.call_count, 2)

    def test_queue_add_shares_reads_during_enrollment(self):
        from types import SimpleNamespace
        from ameesh import merge_queue, resolutions
        args = SimpleNamespace(queue_command='add', repo='/repo', id=1, actor='agent', json=True)
        def enroll(*args, **kwargs):
            for _ in range(3):
                review_authors.refreshed_target('/repo', 'main')
            return {'target': 'main', 'frozen_sha': 'a' * 40}
        with mock.patch.object(resolutions, 'repo_root', return_value='/repo'), \
             mock.patch.object(merge_queue, 'radar_project', return_value=object()), \
             mock.patch.object(merge_queue, 'working_clone', return_value=(object(), None)), \
             mock.patch.object(merge_queue, 'train_enrollment', side_effect=enroll), \
             mock.patch.object(review_authors, '_published_target', return_value='fresh') as read, \
             mock.patch('builtins.print'):
            self.assertEqual(merge_queue.run(None, None, args), 0)
        self.assertEqual(read.call_count, 1)

    def test_train_pass_starts_a_new_context_each_time(self):
        import threading
        from ameesh.train_runner import Service
        runner = Service.__new__(Service)
        runner.condition = threading.Condition()
        runner.stop = threading.Event()
        runner.draining = threading.Event()
        def passage(index, now):
            for _ in range(3):
                review_authors.refreshed_target('/repo', 'main')
        with mock.patch.object(runner, '_pass_once', side_effect=passage), \
             mock.patch.object(review_authors, '_published_target', return_value='fresh') as read:
            runner.pass_once(0, 0)
            runner.pass_once(0, 0)
        self.assertEqual(read.call_count, 2)
