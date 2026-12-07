# SPDX-License-Identifier: AGPL-3.0-only
import json
import threading
import types
import unittest
from unittest import mock

from ameesh import packet_events, packet_watch, release, runner
from .test_2601_packet_watch import Hourly, at, cfg_with


class PacketCIWakeTest(unittest.TestCase):
    def test_service_starts_only_in_active_runner(self):
        instance = runner.Runner.__new__(runner.Runner)
        instance.cfg = types.SimpleNamespace(packet_watch={"projects": ["p"], "role": "release"})
        instance.stop = threading.Event()
        instance.once = instance.dry_run = instance.mediated = False
        with mock.patch.object(packet_events, "Service") as service:
            for mode in ("once", "dry_run", "mediated"):
                setattr(instance, mode, True)
                instance.start_packet_ci_service()
                setattr(instance, mode, False)
            instance.stop.set()
            instance.start_packet_ci_service()
            service.assert_not_called()
            instance.stop.clear()
            instance.start_packet_ci_service()
            instance.start_packet_ci_service()
            service.assert_called_once_with(instance.cfg, instance.stop)
            service.return_value.start.assert_called_once()

    def test_namespace_filter(self):
        cfg = types.SimpleNamespace(schema="mesh")
        item = {"channel": packet_events.CHANNEL,
                "payload": json.dumps({"namespace": "mesh"})}
        self.assertTrue(packet_events.receive(cfg, item))
        item["payload"] = json.dumps({"namespace": "other"})
        self.assertFalse(packet_events.receive(cfg, item))
        item["payload"] = "["
        self.assertFalse(packet_events.receive(cfg, item))

    def test_notification_bypasses_only_cadence(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_with(tmp)
            with mock.patch.object(packet_watch, "check", return_value={}), \
                 mock.patch.object(packet_watch, "_auto_merge", return_value=[]) as merge:
                packet_watch.tick(cfg, None, now=at(4, 5), rules_of=lambda _: Hourly())
                packet_watch.tick(cfg, None, now=at(4, 5) + 1, rules_of=lambda _: Hourly())
                self.assertEqual(merge.call_count, 1)
                packet_watch.tick(cfg, None, now=at(4, 5) + 2,
                                  rules_of=lambda _: Hourly(), ci_notification=True)
                self.assertEqual(merge.call_count, 2)

    def test_notification_requires_elected_role(self):
        cfg = types.SimpleNamespace(release={}, packet_watch={})
        args = types.SimpleNamespace(ci_notification=True)
        with self.assertRaises(release.ReleaseError):
            release._elected_tick(cfg, args)

    def test_standby_does_not_run_packet_watch(self):
        from ameesh import role_run
        cfg = types.SimpleNamespace(host="candidate", release={"role": "pilot"},
                                    packet_watch={"role": "pilot"})
        args = types.SimpleNamespace(release_command="packet-watch", project=None,
                                     now=None, version=None, actor=None,
                                     ci_notification=True)
        with mock.patch.object(role_run, "run", return_value=0) as wrapper, \
             mock.patch.object(release, "_packet_watch") as watch, \
             mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(release.run(cfg, args), 0)
        watch.assert_not_called()
        self.assertIn("--ci-notification", wrapper.call_args.args[1].command)

    def test_wakeup_coalesces_during_running_pass(self):
        stop = threading.Event()
        entered, finish, second = threading.Event(), threading.Event(), threading.Event()
        calls = []
        def run(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                entered.set()
                finish.wait(2)
            else:
                second.set()
        service = packet_events.Service(types.SimpleNamespace(schema="mesh"), stop)
        item = {"channel": packet_events.CHANNEL, "payload": '{"namespace":"mesh"}'}
        with mock.patch.object(packet_events.subprocess, "run", side_effect=run):
            service.start()
            service.event(item)
            self.assertTrue(entered.wait(2))
            service.event(item)
            service.event(item)
            finish.set()
            self.assertTrue(second.wait(2))
            stop.set()
            service.shutdown()
            service.thread.join(2)
        self.assertEqual(len(calls), 2)


from ameesh import storage
from .support import PgTestCase


class PacketCITransactionTest(PgTestCase):
    def test_terminal_carrier_emits_only_after_commit(self):
        listener = storage.of(self.db).wakeups.subscribe([packet_events.CHANNEL])
        self.addCleanup(listener.close)
        storage.of(self.db).ci.open_run(
            "example/repo", 1, head_sha="a" * 40, branch="integration/packet",
            event="push", base="main", work_item_id=None, url=None)
        with self.db.transaction() as tx:
            self.assertTrue(storage.of(tx).ci.conclude("example/repo", 1, "success"))
            self.assertIsNone(listener.wait(0.1))
        item = listener.wait(3)
        self.assertTrue(packet_events.receive(self.cfg, item))
        self.assertFalse(storage.of(self.db).ci.conclude("example/repo", 1, "success"))
        self.assertIsNone(listener.wait(0.1))
