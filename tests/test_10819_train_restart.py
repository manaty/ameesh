# SPDX-License-Identifier: AGPL-3.0-only
"""Train passages participate in runner drainage and keep their target lease."""
import threading
import types
import unittest
from unittest import mock

from ameesh import train, train_runner, train_runtime
from ameesh.runner import Runner


class TrainRestartTest(unittest.TestCase):
    def test_automatic_restarts_wait_for_active_train(self):
        runner = Runner.__new__(Runner)
        runner.lock, runner.workers = threading.Lock(), {}
        runner.background = mock.Mock()
        runner.background.running_count.return_value = 0
        runner.train_service = mock.Mock()
        runner._runtime_quiet = mock.Mock()
        runner._runtime_quiet.observer.side_effect = lambda quiet: quiet
        runner.restart_for_stale, runner.restart_for_runtime = True, False
        with mock.patch("ameesh.runner.runtime_restart.interpreteur_remplace", return_value=""), \
             mock.patch("ameesh.runner.runtime_restart.enfants_actifs", return_value=[]):
            for active in (True, False):
                runner.train_service.active_passage.return_value = active
                self.assertEqual(runner._stale_restart_ready(), not active)
                runner.restart_for_runtime = True
                self.assertEqual(runner._runtime_restart_ready(), not active)
                runner.restart_for_runtime = False

    def test_drain_waits_for_active_passage_and_stops_new_passes(self):
        entered, finish = threading.Event(), threading.Event()
        passage = mock.Mock()
        passage.scheduled_step.side_effect = lambda *a: (entered.set(), finish.wait(2), ({"result": "ci"}, None))[-1]
        draining = threading.Event()
        service = train_runner.Service(object(), [passage], stop=threading.Event(),
                                       draining=draining, report=mock.Mock())
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            thread = threading.Thread(target=service.pass_once, args=(0, 0))
            thread.start()
            self.assertTrue(entered.wait(1))
            draining.set()
            runner = Runner.__new__(Runner)
            runner.lock, runner.workers = threading.Lock(), {}
            runner._drain_woken = False
            runner.background = mock.Mock()
            runner.background.running_count.return_value = 0
            runner.train_service = service
            runner._drain_since, runner._drain_deadline, runner.drain_seconds = 0, float("inf"), 60
            self.assertFalse(runner._drained())
            self.assertIsNone(service.pass_once(0, 1))
            finish.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(runner._drained())
        self.assertEqual(passage.scheduled_step.call_count, 1)

    def test_target_heartbeat_renews_same_epoch_without_saving_train(self):
        done = threading.Event()
        engine = types.SimpleNamespace(epoch=7)
        passage = train_runner.Passage.__new__(train_runner.Passage)
        passage.cfg = object()
        passage.notify = mock.Mock()
        ledger = mock.Mock()
        ledger.key, ledger.owner = "target", "train:runner"
        ledger.load.return_value = None
        passage.reservation_ledger = mock.Mock(return_value=ledger)
        db = mock.Mock()
        ops = mock.Mock()
        def renew(*args, **kwargs):
            done.set()
            return 7
        ops.land_lock.side_effect = renew
        with mock.patch.object(train_runner.land, "LOCK_TTL_S", 0.02), \
             mock.patch("ameesh.scoped_db.ScopedDb", return_value=db), \
             mock.patch.object(train_runner.storage, "of", return_value=types.SimpleNamespace(work=ops)):
            thread = threading.Thread(target=passage._target_beat, args=(engine, done))
            thread.start()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        ops.land_lock.assert_called_once_with("target", "train:runner", 0.02, epoch=7)
        ledger.save.assert_not_called()
        db.close.assert_called_once()

    def test_runtime_checks_abandon_after_prevalidation_before_push(self):
        plan = {"head": "a", "base": "b", "id": "p"}
        ledger = mock.Mock()
        ledger.load.return_value = {"plan": plan, "abandon_request": {"plan": "p"}}
        runtime = train_runtime.Runtime.__new__(train_runtime.Runtime)
        runtime.ledger, runtime.repository = ledger, mock.Mock()
        runtime.prevalidation = mock.Mock()
        runtime._current, runtime._held = mock.Mock(), mock.Mock()
        with self.assertRaises(train.AbandonPending):
            runtime.publish(plan, 7)
        runtime.prevalidation.assert_called_once_with("a", "b")
        runtime.repository.publish.assert_not_called()

class AbandonRaceTest(unittest.TestCase):
    def setUp(self):
        self.plan = {"id": "packet", "head": "a" * 40}
        self.state = {"phase": "publishing", "revision": 1, "plan": self.plan,
                      "abandon_request": {"plan": "packet", "actor": "pilot"}}
        self.ports = mock.Mock()
        self.ports.acquire.return_value = 7
        self.ports.abandon.side_effect = lambda state, revision, epoch: dict(state, revision=revision + 1)
        self.ports.published.return_value = self.plan["head"]
        self.engine = train.Engine(self.ports, source="x", target="main", policy=train.Policy())
        self.engine.epoch = 7

    def test_published_plan_waits_until_its_runs_are_cancelled(self):
        self.ports.cancel_ci.side_effect = [False, True]
        waiting = self.engine._requested_abandon(self.state, 10)
        self.assertEqual(waiting["result"], "abandon-pending")
        self.assertTrue(waiting["recheck"])
        self.assertEqual(waiting["state"]["phase"], "publishing")
        self.assertEqual(waiting["state"]["abandon_claimed"], "packet")
        self.assertEqual(self.ports.abandon.call_count, 1)
        result = self.engine._requested_abandon(waiting["state"], 11)
        self.assertEqual(result["result"], "abandoned")
        self.assertEqual(result["state"]["phase"], "invalidated")
        self.assertNotIn("abandon_claimed", result["state"])
        self.assertEqual(self.ports.cancel_ci.call_count, 2)

    def test_unreadable_remote_retains_the_claim_and_retries(self):
        self.ports.published.side_effect = train.TrainError("forge unavailable")
        result = self.engine._requested_abandon(self.state, 10)
        self.assertEqual(result["result"], "abandon-pending")
        self.assertTrue(result["recheck"])
        self.assertEqual(result["state"]["phase"], "publishing")
        self.assertEqual(result["state"]["abandon_claimed"], "packet")
        self.ports.cancel_ci.assert_not_called()

    def test_absent_ref_after_failed_publication_can_be_abandoned(self):
        self.state.update(phase="draining", draining_from="publishing")
        self.ports.published.return_value = None
        result = self.engine._requested_abandon(self.state, 10)
        self.assertEqual(result["result"], "abandoned")
        self.ports.cancel_ci.assert_not_called()

    def test_absent_ref_after_ci_remains_pending(self):
        self.state.update(phase="draining", draining_from="ci")
        self.ports.published.return_value = None
        self.assertEqual(self.engine._requested_abandon(self.state, 10)["result"], "abandon-pending")

class CancelRunsTest(unittest.TestCase):
    def test_unsent_dispatch_abandon_succeeds_but_push_still_waits(self):
        from ameesh import train_ci
        dispatch = train_ci.Workflow(".github/workflows/test.yml", ("test",),
                                     event="workflow_dispatch",
                                     sources=((".github/workflows/test.yml", "d" * 40),))
        push = train_ci.Workflow(".github/workflows/push.yml", ("test",),
                                 sources=((".github/workflows/push.yml", "d" * 40),))
        adapter = train_ci.GitHub("org/repo", [dispatch], gh=mock.Mock())
        plan = {"id": "packet", "head": "a" * 40, "branch": "integration/p"}
        ports = mock.Mock()
        ports.acquire.return_value = 7
        ports.published.return_value = plan["head"]
        ports.abandon.side_effect = lambda state, revision, epoch: dict(state, revision=revision + 1)
        ports.cancel_ci.side_effect = adapter.cancel
        engine = train.Engine(ports, source="x", target="main", policy=train.Policy())
        engine.epoch = 7
        with mock.patch.object(adapter, "_runs", return_value=[]):
            for phase, origin, dispatch in (("publishing", None, None),
                                            ("draining", "publishing", None),
                                            ("ci-intent", None, None),
                                            ("ci-intent", None, {"state": "unsent"}),
                                            ("draining", "ci-intent", {"state": "unsent"})):
                state = {"phase": phase, "draining_from": origin, "revision": 1,
                         "plan": plan, "ci_dispatch": dispatch,
                         "abandon_request": {"plan": "packet", "actor": "pilot"}}
                self.assertEqual(engine._requested_abandon(state, 10)["result"], "abandoned")
            for phase, dispatch in (("ci-intent", {"state": "sending"}),
                                    ("ci-intent", {"state": "uncertain"}),
                                    ("ci", None)):
                state = {"phase": phase, "revision": 1, "plan": plan,
                         "ci_dispatch": dispatch,
                         "abandon_request": {"plan": "packet", "actor": "pilot"}}
                self.assertEqual(engine._requested_abandon(state, 10)["result"], "abandon-pending")
            with mock.patch.object(adapter, "_due", return_value=[push]):
                self.assertFalse(adapter.cancel(plan, dispatch_unsent=True))

    def test_dispatch_run_not_yet_visible_is_pending(self):
        from ameesh import train_ci
        workflow = train_ci.Workflow(".github/workflows/test.yml", ("test",),
                                     event="workflow_dispatch",
                                     sources=((".github/workflows/test.yml", "d" * 40),))
        adapter = train_ci.GitHub("org/repo", [workflow], gh=mock.Mock())
        with mock.patch.object(adapter, "_runs", return_value=[]):
            self.assertFalse(adapter.cancel({"head": "a" * 40, "branch": "integration/p"}))

    def test_waits_for_push_run_and_confirms_cancellation(self):
        from ameesh import train_ci
        workflow = train_ci.Workflow(".github/workflows/test.yml", ("test",),
                                     sources=((".github/workflows/test.yml", "d" * 40),))
        gh = mock.Mock(return_value=types.SimpleNamespace(returncode=0))
        adapter = train_ci.GitHub("org/repo", [workflow], gh=gh)
        plan = {"head": "a" * 40, "branch": "integration/p"}
        with mock.patch.object(adapter, "_runs", side_effect=[[], [{"id": 12, "status": "in_progress"}],
                                                                [{"id": 12, "status": "completed"}]]):
            self.assertFalse(adapter.cancel(plan))
            self.assertFalse(adapter.cancel(plan))
            self.assertTrue(adapter.cancel(plan))
        gh.assert_called_once_with(["run", "cancel", "12", "--repo", "org/repo"])

class ExpiredTargetTest(unittest.TestCase):
    def test_expired_ticket_renews_ordinary_lock_for_either_epoch(self):
        for epoch in (7, 8):
            with self.subTest(epoch=epoch):
                done = threading.Event()
                engine = types.SimpleNamespace(epoch=epoch)
                passage = train_runner.Passage.__new__(train_runner.Passage)
                passage.cfg, passage.notify = object(), mock.Mock()
                ledger = mock.Mock()
                ledger.key, ledger.owner = "target", "train:runner"
                ledger.load.return_value = {"phase": "ci", "reservation": {"epoch": 7}}
                ledger._expired.return_value = True
                passage.reservation_ledger = mock.Mock(return_value=ledger)
                ops = mock.Mock()
                def renew(*args, **kwargs):
                    done.set()
                    return epoch
                ops.land_lock.side_effect = renew
                db = mock.Mock()
                with mock.patch.object(train_runner.land, "LOCK_TTL_S", 0.02), \
                     mock.patch("ameesh.scoped_db.ScopedDb", return_value=db), \
                     mock.patch.object(train_runner.storage, "of", return_value=types.SimpleNamespace(work=ops)):
                    thread = threading.Thread(target=passage._target_beat, args=(engine, done))
                    thread.start()
                    thread.join(2)
                self.assertFalse(thread.is_alive())
                ops.land_lock.assert_called_once_with("target", "train:runner", 0.02, epoch=epoch)
                ledger._ticket.assert_not_called()
                ledger._renew.assert_not_called()

    def test_successor_settles_recorded_claim_once(self):
        plan = {"id": "packet", "head": "a" * 40, "branch": "integration/packet"}
        state = {"phase": "publishing", "revision": 1, "plan": plan,
                 "abandon_request": {"plan": "packet", "actor": "pilot"}}
        ports = mock.Mock()
        ports.acquire.return_value = 7
        ports.abandon.side_effect = lambda value, revision, epoch: dict(value, revision=revision + 1)
        ports.published.return_value = plan["head"]
        ports.cancel_ci.side_effect = [False, True]
        engine = train.Engine(ports, source="x", target="main", policy=train.Policy())
        engine.epoch = 7
        pending = engine._requested_abandon(state, 10)
        self.assertEqual(pending["result"], "abandon-pending")
        # The old holder dies; a different engine resumes the durable document.
        successor = train.Engine(ports, source="x", target="main", policy=train.Policy())
        successor.epoch = 8
        ports.acquire.return_value = 8
        result = successor._requested_abandon(pending["state"], 11)
        self.assertEqual(result["result"], "abandoned")
        events = result["state"]["abandon_events"]
        self.assertEqual([event["kind"] for event in events], ["claimed", "settled"])
        self.assertTrue(all(event["actor"] == "pilot" and event["branch"] == plan["branch"] for event in events))
        self.assertEqual(ports.abandon.call_count, 2)
