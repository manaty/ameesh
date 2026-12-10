# SPDX-License-Identifier: AGPL-3.0-only
"""Runner lifecycle and event scheduling, without a live train or CI."""
import threading
import types
import unittest
from unittest import mock

from ameesh import train, train_runner
from ameesh.runner import Runner


class TrainServiceTest(unittest.TestCase):
    def service(self, passage, **kw):
        return train_runner.Service(object(), [passage], stop=threading.Event(),
                                    report=mock.Mock(), **kw)

    def test_passes_use_distinct_scoped_connections_closed_on_success_and_error(self):
        passage = mock.Mock()
        passage.scheduled_step.side_effect = [({"result": "ci"}, 200), RuntimeError("closed")]
        service = self.service(passage, clock=lambda: 101)
        first, second = mock.Mock(), mock.Mock()
        with mock.patch("ameesh.scoped_db.ScopedDb", side_effect=[first, second]):
            self.assertEqual(service.pass_once(0, 100), 200)
            self.assertEqual(service.pass_once(0, 101),
                             101 + train_runner.PASSAGE_RETRY_S)
        first.close.assert_called_once_with()
        second.close.assert_called_once_with()
        self.assertEqual(passage.scheduled_step.call_args_list,
                         [mock.call(first, 100), mock.call(second, 101)])
        service.report.assert_called_once()

    def test_a_landed_passage_is_repassed_at_once_on_the_same_deadline(self):
        """#2965 (c): landing frees a cutoff the packet overran."""
        passage = mock.Mock()
        passage.scheduled_step.side_effect = [({"result": "landed"}, 200),
                                              ({"result": "ci"}, 300)]
        service = self.service(passage)
        service.pending.clear()
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            self.assertEqual(service.pass_once(0, 100), 200)
        self.assertEqual(service.pending, {0})
        service.pending.clear()
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            self.assertEqual(service.pass_once(0, 101), 300)
        self.assertEqual(service.pending, set())
        self.assertEqual([call.args[1] for call in passage.scheduled_step.call_args_list],
                         [100, 101])

    def test_8096_an_applied_abandon_is_repassed_at_once(self):
        """B cx2 #45448: l'abandon appliqué sous bail porte `recompose`."""
        passage = mock.Mock()
        passage.scheduled_step.side_effect = [({"result": "abandoned"}, 200),
                                              ({"result": "ci"}, 300)]
        service = self.service(passage)
        service.pending.clear()
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            self.assertEqual(service.pass_once(0, 100), 200)
        self.assertEqual(service.pending, {0})
        service.pending.clear()
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            self.assertEqual(service.pass_once(0, 101), 300)
        self.assertEqual(service.pending, set())

    def test_scheduled_step_uses_the_service_recheck_bounds(self):
        """#9866 : plus de calendrier compilé, des bornes de relecture nommées."""
        passage = train_runner.Passage.__new__(train_runner.Passage)
        passage.policy = train.Policy(enabled=True)
        runtime = mock.Mock()
        passage.runtime = mock.Mock(return_value=runtime)
        passage.canon_refusal = mock.Mock(return_value=None)
        passage._notify_paused = mock.Mock()
        passage._notify_incident = mock.Mock()
        passage._step = mock.Mock(return_value={"result": "ci"})
        db = object()
        self.assertEqual(passage.scheduled_step(db, 100),
                         ({"result": "ci"}, 100 + train_runner.IDLE_RECHECK_S))
        passage.runtime.assert_called_once_with(db)
        passage._step.assert_called_once_with(runtime, 100)
        for result, bound in (
                ({"result": "paused"}, train_runner.PAUSED_RECHECK_S),
                ({"result": "busy"}, train_runner.BUSY_RECHECK_S),
                ({"result": "landed"}, train_runner.PASSAGE_RETRY_S),
                ({"result": "invalidated"}, train_runner.PASSAGE_RETRY_S),
                ({"result": "abandoned"}, train_runner.PASSAGE_RETRY_S),
                ({"result": "refused", "recheck": True}, train_runner.PASSAGE_RETRY_S),
                ({"result": "idle"}, train_runner.IDLE_RECHECK_S)):
            with self.subTest(result=result):
                passage._step.return_value = result
                self.assertEqual(passage.scheduled_step(db, 100), (result, 100 + bound))

    def test_8096_a_paused_passage_is_revisited_within_the_recheck_bound(self):
        """#8096 : aucun événement ne réveille une pause ; le service la revoit."""
        passage = train_runner.Passage.__new__(train_runner.Passage)
        passage.policy = train.Policy(enabled=True)
        runtime = mock.Mock()
        passage.runtime = mock.Mock(return_value=runtime)
        passage.canon_refusal = mock.Mock(return_value=None)
        passage._notify_paused = mock.Mock()
        passage._notify_incident = mock.Mock()
        passage._step = mock.Mock(return_value={"result": "paused"})
        db = object()
        self.assertEqual(passage.scheduled_step(db, 100),
                         ({"result": "paused"}, 100 + train_runner.PAUSED_RECHECK_S))
        # Les autres issues gardent la borne inactive.
        passage._step.return_value = {"result": "ci"}
        self.assertEqual(passage.scheduled_step(db, 100),
                         ({"result": "ci"}, 100 + train_runner.IDLE_RECHECK_S))

    def test_standby_host_refreshes_pin_without_executing_a_passage(self):
        for role_held in (False, True):
            with self.subTest(role_held=role_held):
                passage = mock.Mock()
                service = self.service(passage)
                def refresh():
                    service.stop.set()
                    return []
                service.refresh = refresh
                with mock.patch.object(service, "_role_ready", return_value=role_held), \
                     mock.patch.object(service, "_lease_ready", return_value=False), \
                     mock.patch.object(service, "_release_lease"):
                    service.run()
                self.assertTrue(service.stop.is_set())
                passage.scheduled_step.assert_not_called()

    def test_10236_a_refused_lease_names_its_holder_once_per_holder(self):
        """#10236: the losing runner of the pinned host says who holds the lease."""
        lease = train_runner.HostLease(types.SimpleNamespace(runner="r-a", host="h"),
                                       clock=lambda: 100)
        service = self.service(mock.Mock(), lease=lease)
        work = mock.Mock()
        work.land_lock.return_value = None
        holders = [{"owner": "train-service:r-b@h:x", "epoch": 7,
                    "expires_at": "2026-12-10T18:37:44Z"}] * 2 \
            + [{"owner": "train-service:r-c@h:y", "epoch": 8, "expires_at": "z"}]
        work.land_holder.side_effect = holders
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()), \
             mock.patch("ameesh.storage.of", return_value=types.SimpleNamespace(work=work)):
            for _ in holders:
                self.assertFalse(service._lease_ready(100))
            lines = [c.args[0] for c in service.report.call_args_list]
            self.assertEqual(len(lines), 2)
            self.assertIn("held by train-service:r-b@h:x (epoch 7", lines[0])
            self.assertIn("r-c@h:y", lines[1])
            work.land_lock.return_value = 9
            self.assertTrue(service._lease_ready(100))
        self.assertIsNone(service._refused_by)
        work.land_holder.assert_called_with(train_runner.SERVICE_LEASE_KEY)

    def test_10236_a_busy_passage_names_its_holder_once_per_holder(self):
        passage = mock.Mock()
        passage.project.name = "nexlink"
        passage.scheduled_step.side_effect = [
            ({"result": "busy", "holder": "ticket train:a epoch 3"}, 700)] * 2 + [
            ({"result": "ci"}, 800), ({"result": "busy", "holder": "ticket train:a epoch 3"}, 900)]
        service = self.service(passage)
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            for now in (100, 200, 300, 400):
                service.pass_once(0, now)
        lines = [c.args[0] for c in service.report.call_args_list]
        self.assertEqual(lines, ["train passage nexlink busy: target reservation not "
                                 "acquired (ticket train:a epoch 3)"] * 2)

    def test_10236_busy_holder_reads_the_ticket_and_the_lock(self):
        runtime = mock.Mock()
        runtime.ledger.load.return_value = {"reservation": {
            "owner": "train:r6", "epoch": 3816, "deadline": 0}}
        runtime.ledger.ops.land_holder.return_value = None
        self.assertEqual(train_runner.Passage._busy_holder(runtime),
                         "ticket train:r6 epoch 3816 until 1970-01-01T00:00:00Z; lock free")
        runtime.ledger.load.side_effect = RuntimeError("down")
        self.assertEqual(train_runner.Passage._busy_holder(runtime),
                         "unreadable (RuntimeError)")

    def test_stop_prevents_new_connection_and_passage(self):
        passage = mock.Mock()
        service = self.service(passage)
        service.stop.set()
        with mock.patch("ameesh.scoped_db.ScopedDb") as connect:
            self.assertIsNone(service.pass_once(0, 100))
        connect.assert_not_called()
        passage.scheduled_step.assert_not_called()

    def test_a_live_pin_reload_is_reported_and_runs_before_the_passage(self):
        """#3366: the service reloads the effective pin before composing."""
        order = []

        def refresh():
            order.append("refresh")
            return [{"project": "ameesh", "previous": "a" * 40, "pin": "b" * 40}]

        passage = mock.Mock()

        def step(db, now):
            order.append("passage")
            return {"result": "ci"}, 200
        passage.scheduled_step.side_effect = step
        service = self.service(passage, refresh=refresh)
        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()):
            self.assertEqual(service.pass_once(0, 100), 200)
        self.assertEqual(order, ["refresh", "passage"])
        self.assertIn("pin reloaded", service.report.call_args.args[0])

    def test_a_bad_pin_reload_retries_without_a_passage(self):
        passage = mock.Mock()

        def broken():
            raise RuntimeError("bad pin")
        service = self.service(passage, clock=lambda: 100, refresh=broken)
        with mock.patch("ameesh.scoped_db.ScopedDb") as connect:
            self.assertEqual(service.pass_once(0, 100), 100 + train_runner.RELOAD_RETRY_S)
        connect.assert_not_called()
        passage.scheduled_step.assert_not_called()
        self.assertIn("not reloaded", service.report.call_args.args[0])

    def test_cutoff_wait_uses_compiled_deadline_and_event_wakes_without_polling(self):
        service = self.service(mock.Mock(), clock=lambda: 100)
        seen = []

        def passage(index, now):
            seen.append((index, now))
            if len(seen) == 2:
                service.stop.set()
            return 9876

        def wait(timeout):
            self.assertEqual(timeout, 9776)
            service.wake()  # notification, not a periodic CI probe

        with mock.patch.object(service, "pass_once", side_effect=passage), \
             mock.patch.object(service.condition, "wait", side_effect=wait) as waiting:
            service.run()
        self.assertEqual(seen, [(0, 100), (0, 100)])
        waiting.assert_called_once()

    def test_a_failed_passage_is_replayed_and_reapplies_the_durable_queue(self):
        """#7803: without any external event, the service replays the pass.

        ``scheduled_step`` raises at 100 s. Before the fix the failed passage
        returned no deadline, so the loop waited indefinitely (``wait(None)``)
        and a durable requalification request waited for an external event.
        The service now replays the same passage at 160 s and re-enters
        ``pass_once``, which applies the pending requests again.
        """
        passage = mock.Mock()
        passage.scheduled_step.side_effect = [RuntimeError("closed"),
                                              ({"result": "ci"}, 500)]
        clock = [100.0]
        service = self.service(passage, clock=lambda: clock[0])
        applied = mock.Mock()
        service._apply_requalification_requests = applied

        def wait(timeout):
            if clock[0] < 160:
                self.assertEqual(timeout, train_runner.PASSAGE_RETRY_S)
                clock[0] += timeout
            else:
                service.stop.set()

        with mock.patch("ameesh.scoped_db.ScopedDb", return_value=mock.Mock()), \
             mock.patch.object(service.condition, "wait", side_effect=wait):
            service.run()

        self.assertEqual([call.args[1] for call in passage.scheduled_step.call_args_list],
                         [100.0, 160.0])
        self.assertEqual(applied.call_count, 2)
        service.report.assert_called_once_with("train passage failed (RuntimeError: closed)")

    def test_event_filters_project_target_and_terminal_kind_and_coalesces(self):
        passage = types.SimpleNamespace(project=types.SimpleNamespace(name="p", target="main"))
        service = self.service(passage)
        service.pending.clear()
        for fields in (dict(kind="ci-pending", project="p", target="main"),
                       dict(kind="ci-terminal", project="other", target="main"),
                       dict(kind="verdict", project="p", target="release/x")):
            self.assertFalse(service.event(**fields))
        self.assertEqual(service.pending, set())
        for kind in ("ci-terminal", "verdict", "fire"):
            self.assertTrue(service.event(kind=kind, project="p", target="main"))
        self.assertEqual(service.pending, {0})
        service.stop.set()
        self.assertFalse(service.event(kind="fire", project="p", target="main"))

    def test_requalification_event_selects_its_project_without_a_target(self):
        """#7806: the deposit hint is project-scoped, and still narrows by target."""
        passage = types.SimpleNamespace(project=types.SimpleNamespace(name="p", target="main"))
        service = self.service(passage)
        service.pending.clear()
        self.assertFalse(service.event(kind="requalification-request",
                                       project="other", target=""))
        self.assertFalse(service.event(kind="requalification-request",
                                       project="p", target="release/x"))
        self.assertTrue(service.event(kind="requalification-request",
                                      project="p", target=""))
        self.assertEqual(service.pending, {0})

    def test_event_arriving_during_passage_is_not_lost(self):
        passage = types.SimpleNamespace(project=types.SimpleNamespace(name="p", target="main"))
        service = self.service(passage, clock=lambda: 100)
        seen = []

        def run(index, now):
            seen.append(index)
            if len(seen) == 1:
                self.assertTrue(service.event(kind="ci-terminal", project="p", target="main"))
            else:
                service.stop.set()
            return 500

        with mock.patch.object(service, "pass_once", side_effect=run), \
             mock.patch.object(service.condition, "wait", side_effect=AssertionError("lost event")):
            service.run()
        self.assertEqual(seen, [0, 0])

    def test_shutdown_interrupts_the_calendar_wait(self):
        service = self.service(mock.Mock())
        # No work: the service waits indefinitely for an explicit event.
        service.pending.clear()
        service.start()
        service.stop.set()
        service.shutdown()
        self.assertFalse(service.thread.is_alive())

    def test_maintenance_has_its_own_fresh_connection_and_never_runs_passage(self):
        passage = mock.Mock()
        passage.maintain.return_value = 300
        service = self.service(passage)
        first, second = mock.Mock(), mock.Mock()
        with mock.patch("ameesh.scoped_db.ScopedDb", side_effect=[first, second]):
            self.assertEqual(service.maintain_once(0, 100), 300)
            passage.maintain.side_effect = RuntimeError("lost epoch")
            self.assertIsNone(service.maintain_once(0, 200))
        first.close.assert_called_once_with()
        second.close.assert_called_once_with()
        passage.scheduled_step.assert_not_called()
        service.report.assert_called_once()

    def test_renewal_timer_does_not_become_a_ci_poll(self):
        passage = types.SimpleNamespace(maintenance_at=200)
        service = self.service(passage, clock=lambda: 100)
        service.pending.clear()
        service.deadlines[0] = 9876
        service.maintenance[0] = 100

        def wait(timeout):
            self.assertEqual(timeout, 200)
            service.stop.set()

        with mock.patch.object(service, "pass_once", side_effect=AssertionError("CI poll")), \
             mock.patch.object(service, "maintain_once", return_value=300) as renew, \
             mock.patch.object(service.condition, "wait", side_effect=wait):
            service.run()
        renew.assert_called_once_with(0, 100)

    def test_event_and_due_maintenance_share_one_passage_instead_of_double_renewal(self):
        passage = types.SimpleNamespace(maintenance_at=300)
        service = self.service(passage, clock=lambda: 100)
        service.maintenance[0] = 100

        def run(index, now):
            service.stop.set()
            return 9876

        with mock.patch.object(service, "pass_once", side_effect=run) as run_pass, \
             mock.patch.object(service, "maintain_once", side_effect=AssertionError("duplicate")):
            service.run()
        run_pass.assert_called_once_with(0, 100)
        self.assertEqual(service.maintenance, {0: 300})

    def test_runner_guards_and_single_start(self):
        runner = Runner.__new__(Runner)
        passage = types.SimpleNamespace(policy=train.Policy(enabled=True), reservation=object())
        runner.train_passages, runner.train_service = [passage], None
        runner.cfg, runner.stop = object(), threading.Event()
        runner.train_refresh = refresh = object()
        runner.once = runner.dry_run = runner.mediated = False
        with mock.patch.object(train_runner, "Service") as service:
            for guard in ("once", "dry_run", "mediated"):
                setattr(runner, guard, True)
                runner.start_train_service()
                setattr(runner, guard, False)
            runner.train_passages = []
            runner.start_train_service()
            runner.train_passages = [types.SimpleNamespace(policy=train.Policy())]
            runner.start_train_service()
            runner.train_passages = [types.SimpleNamespace(policy=train.Policy(enabled=True))]
            runner.start_train_service()
            service.assert_not_called()
            runner.train_passages = [passage]
            runner.start_train_service()
            runner.start_train_service()
            service.assert_called_once()
            self.assertIs(service.call_args.kwargs["refresh"], refresh)
            service.return_value.start.assert_called_once_with()
