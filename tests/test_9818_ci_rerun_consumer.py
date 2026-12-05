# SPDX-License-Identifier: AGPL-3.0-only
"""#9818: the CI watcher consumes #9779's persisted runner losses.

One ``rerun-failed-jobs`` request per (run, attempt), the durable marker spent
before the request (a watcher restart never replays it), a refused request kept
as an alert, and the demand settled by the following attempt observed.
"""
from types import SimpleNamespace
from unittest import mock
import threading
import unittest

from ameesh import ci, ci_runner_loss
from ameesh import db as db_mod
from ameesh.exploitation import alert_key
from ameesh.modules.dev.plan_github import GithubError
from ameesh.storage.postgres.vm_adapter import Queue
from tests.support import PgTestCase

REPO = 'example/project'
HEAD = 'a' * 40
RUN = 100


def run(attempt=1, status='completed', head=HEAD, run_id=RUN, conclusion='failure'):
    """The GitHub run reading the consumer makes decisions on."""
    return {'id': run_id, 'run_attempt': attempt, 'status': status,
            'head_sha': head, 'conclusion': conclusion}


class RerunConsumerTest(PgTestCase):
    def setUp(self):
        # The bench schema is shared by the class: each test starts without a
        # loss row, as a fresh adapter would.
        self.db.execute("DELETE FROM ci_vm_runner_loss")

    def emit(self, job_id=42, attempt=1, head=HEAD, repo=REPO, run_id=RUN):
        Queue(self.db).ci_runner_loss_emit('ci-1', {
            'repo': repo, 'run_id': run_id, 'run_attempt': attempt,
            'head_sha': head, 'job_id': job_id, 'runner_name': 'ci-1-1',
            'criterion': 'lost communication with the server'})

    def states(self, attempt=1, repo=REPO, run_id=RUN):
        return [row['state'] for row in self.db.query(
            "SELECT state FROM ci_vm_runner_loss "
            "WHERE repo=%s AND run_id=%s AND run_attempt=%s ORDER BY job_id",
            (repo, run_id, attempt))]

    def run_consumer(self, *, response=None, error=None, repos=(REPO,), rerun=None):
        read = (mock.Mock(side_effect=error) if error is not None
                else mock.Mock(return_value=response))
        rerun = rerun or mock.Mock()
        records = ci_runner_loss.consume(self.db, list(repos), read=read,
                                         rerun=rerun)
        return records, read, rerun

    def loss_alerts(self):
        return [alert for alert in ci_runner_loss.alerts(self.db)
                if alert['type'] == 'ci_runner_lost']

    def test_one_loss_is_rerun_once_and_a_restart_does_not_replay(self):
        self.emit()
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_args_list, [mock.call(REPO, RUN)])
        self.assertEqual(self.states(), ['rerun_requested'])

        # a fresh watcher pass (new read/rerun functions) reads the durable
        # marker: no second request.
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['rerun_requested'])

        # the following attempt was observed: the demand is settled.
        _, _, rerun = self.run_consumer(response=run(attempt=2))
        self.assertEqual(self.states(), ['superseded'])
        self.assertEqual(rerun.call_count, 0)

    def test_two_lost_jobs_of_one_attempt_share_the_single_request(self):
        self.emit(42)
        self.emit(43)
        records, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 1)
        self.assertEqual(records[0]['jobs'], [42, 43])
        self.assertEqual(self.states(), ['rerun_requested', 'rerun_requested'])

    def test_late_loss_is_covered_by_the_request_already_sent(self):
        self.emit(42)
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 1)
        self.emit(43)
        rerun.reset_mock()
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['rerun_requested', 'rerun_requested'])

    def test_stale_group_cannot_claim_a_late_loss_twice(self):
        # B read the group before the late loss existed and before the first
        # request was spent.
        self.emit(42)
        stale = ci_runner_loss.due(self.db, [REPO])
        # A claims the attempt and sends the one request.
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 1)
        # a later inspection inserts a late loss of the same attempt; B now
        # runs with its stale group snapshot.
        self.emit(43)
        rerun.reset_mock()
        read = mock.Mock(return_value=run())
        with mock.patch.object(ci_runner_loss, 'due', return_value=stale):
            records = ci_runner_loss.consume(self.db, [REPO], read=read,
                                             rerun=rerun)
        self.assertEqual(records, [])
        self.assertEqual(rerun.call_count, 0, 'a stale group sent a second POST')
        # the late loss is covered by the request already sent.
        self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['rerun_requested', 'rerun_requested'])

    def test_concurrent_claims_of_one_attempt_allow_one_request(self):
        self.emit(42)
        barrier = threading.Barrier(2)
        outcome, errors = [], []

        def claim():
            other = db_mod.connect(self.cfg)
            try:
                barrier.wait(timeout=10)
                outcome.append(bool(ci_runner_loss._claim(other, REPO, RUN, 1)))
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                other.close()

        threads = [threading.Thread(target=claim, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(sum(outcome), 1)

    def test_forbidden_rerun_keeps_the_demand_and_raises_the_alert(self):
        self.emit()
        pending = self.loss_alerts()[0]
        rerun = mock.Mock(side_effect=GithubError('HTTP 403', status=403))
        _, _, _ = self.run_consumer(response=run(), rerun=rerun)
        self.assertEqual(rerun.call_count, 1)
        self.assertEqual(self.states(), ['failed'])
        failed = self.loss_alerts()[0]
        self.assertEqual(failed['state'], 'failed')
        self.assertNotEqual(alert_key(pending), alert_key(failed),
                            'a refused rerun is a new actionable episode')
        # the demand is kept, without any automatic replay.
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['failed'])

    def test_late_loss_after_a_refused_request_never_replays_it(self):
        self.emit(42)
        rerun = mock.Mock(side_effect=GithubError('HTTP 403', status=403))
        _, _, _ = self.run_consumer(response=run(), rerun=rerun)
        self.assertEqual(self.states(), ['failed'])
        self.emit(43)  # a later inspection names another lost job of the attempt
        _, _, rerun = self.run_consumer(response=run())
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['failed', 'failed'])

    def test_running_run_or_moved_head_is_never_rerun(self):
        self.emit()
        _, _, rerun = self.run_consumer(response=run(status='in_progress'))
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['pending'])
        # the following attempt settles the demand without a request.
        _, _, rerun = self.run_consumer(response=run(attempt=2))
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['superseded'])
        # a new loss on an old attempt whose head moved is stale too.
        self.emit(43)
        _, _, rerun = self.run_consumer(response=run(head='b' * 40))
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['superseded', 'superseded'])

    def test_unreadable_run_keeps_the_loss_pending_without_rerun(self):
        self.emit()
        _, _, rerun = self.run_consumer(error=GithubError('server error', status=500))
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['pending'])
        self.assertEqual(len(self.loss_alerts()), 1)

    def test_disappeared_run_keeps_the_demand_as_an_alert(self):
        self.emit()
        _, _, rerun = self.run_consumer(error=GithubError('gone', status=404))
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['failed'])
        self.assertEqual(len(self.loss_alerts()), 1)

    def test_loss_outside_the_watched_repositories_stays_pending(self):
        self.emit()
        _, read, rerun = self.run_consumer(response=run(), repos=('other/repo',))
        self.assertEqual(read.call_count, 0)
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['pending'])
        self.assertEqual(len(self.loss_alerts()), 1)

    def test_dry_run_neither_claims_nor_reruns(self):
        self.emit()
        read, rerun = mock.Mock(return_value=run()), mock.Mock()
        ci_runner_loss.consume(self.db, [REPO], read=read, rerun=rerun, dry_run=True)
        self.assertEqual(read.call_count, 0)
        self.assertEqual(rerun.call_count, 0)
        self.assertEqual(self.states(), ['pending'])


class WatcherConsumerWiringTest(unittest.TestCase):
    def test_tick_consumes_persisted_losses_after_the_repository_pass(self):
        watcher = ci.Watcher(SimpleNamespace(state_dir=None), api=mock.Mock())
        watcher.repos = lambda: [REPO]
        watcher._disk_refusal_messages = lambda *a: []
        watcher._watch = lambda db, repo: []
        db = object()
        with mock.patch.object(ci.storage, 'of') as storage_of, \
                mock.patch('ameesh.plan_github.flush_reads'), \
                mock.patch.object(ci_runner_loss, 'consume') as consume:
            watcher.tick(db)
        storage_of.return_value.ci.watch_success.assert_called_once_with(REPO)
        consume.assert_called_once()
        args, kwargs = consume.call_args
        self.assertIs(args[0], db)
        self.assertEqual(args[1], [REPO])
        self.assertIs(kwargs['read'], watcher.api)
        self.assertEqual(kwargs['rerun'], watcher._rerun_failed_jobs)

    def test_rerun_uses_the_mesh_gh_actions_write_channel(self):
        watcher = ci.Watcher(SimpleNamespace(), api=mock.Mock())
        from ameesh import plan_github
        with mock.patch.object(plan_github, 'Gh'), \
                mock.patch.object(plan_github, '_json') as post:
            watcher._rerun_failed_jobs(REPO, RUN)
        self.assertEqual(post.call_args.args[1],
                         ['api', '-X', 'POST',
                          'repos/example/project/actions/runs/100/rerun-failed-jobs'])


if __name__ == '__main__':
    unittest.main()
