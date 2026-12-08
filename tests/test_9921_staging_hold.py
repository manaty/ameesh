# SPDX-License-Identifier: AGPL-3.0-only
"""#9921: a running staging sequence holds the mesh against a halt.

The adapter reads the same shared `staging.sequence` log as the exclusivity
lock and the staging alerts. A `running` latest snapshot (no newer
attestation of its commit) refuses the stop and the halt intent; an
unreadable log is doubt and refuses it too. Once the sequence ends, the next
tick applies the stop if the host rest still holds.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import config, host_release, staging_watch

SHA = "a" * 40


class _Events:
    def __init__(self, rows, attested=(), requests=()):
        self.rows = rows
        self.attested = attested
        self.requests = requests

    def latest_type(self, type_, days, limit):
        if type_ == staging_watch.EVENT:
            return self.rows
        if type_ == staging_watch.REQUEST_EVENT:
            return self.requests
        return self.attested


class _Store:
    def __init__(self, events):
        self.events = events


def snapshot(state="running", *, run="run-1", sha=SHA, row_id=1,
             hosts=None, started=1000.0):
    return {"id": row_id, "data": {
        "run": run, "sha": sha, "state": state, "started": started,
        "deadline": started + 3600,
        "hosts": ({"ameesh-agents-2": {"stage": "installer",
                                        "verdict": "en-cours"}}
                  if hosts is None else hosts)}}


def request_row(state="pending", *, request="req-1", run="run-1", sha=SHA,
                deadline=None, blocked=None, row_id=1):
    data = {"request": request, "sha": sha, "state": state,
            "deadline": time.time() + 300 if deadline is None else deadline}
    if state == "running":
        data["run"] = run
    if blocked:
        data["blocked_reason"] = blocked
    return {"id": row_id, "data": data}


class ActiveRunTest(unittest.TestCase):
    def active(self, rows, attested=()):
        store = _Store(_Events(rows, attested))
        with mock.patch("ameesh.staging_watch.storage.of", return_value=store):
            return staging_watch.active_run(object())

    def test_a_running_sequence_is_active_and_names_its_hosts(self):
        out = self.active([snapshot()])
        self.assertEqual(out["state"], "active")
        self.assertEqual(out["run"], "run-1")
        self.assertEqual(out["sha"], SHA)
        self.assertIn("ameesh-agents-2", out["hosts"])

    def test_a_terminal_snapshot_releases_the_mesh(self):
        self.assertEqual(self.active([snapshot("completed")])["state"], "idle")
        self.assertEqual(self.active([])["state"], "idle")

    def test_a_later_attestation_of_the_commit_releases_it(self):
        out = self.active([snapshot()], [{"id": 2, "data": {"sha": SHA}}])
        self.assertEqual(out["state"], "idle")

    def test_an_unreadable_log_is_unknown_and_never_authorizes_a_halt(self):
        class Broken:
            def latest_type(self, *args, **kwargs):
                raise RuntimeError("db down")

        store = _Store(Broken())
        with mock.patch("ameesh.staging_watch.storage.of", return_value=store):
            out = staging_watch.active_run(object())
        self.assertEqual(out["state"], "unknown")
        self.assertEqual(out["reason"], "RuntimeError")


class ActiveRequestTest(unittest.TestCase):
    """#10031: the drain also refuses while a request precedes the sequence."""

    def active(self, rows):
        store = _Store(_Events([], requests=rows))
        with mock.patch("ameesh.staging_watch.storage.of", return_value=store):
            return staging_watch.active_request(object())

    def test_a_pending_request_is_live(self):
        out = self.active([request_row("pending")])
        self.assertEqual(out["state"], "active")
        self.assertEqual(out["kind"], "pending")
        self.assertEqual(out["run"], "req-1")
        self.assertEqual(out["sha"], SHA)

    def test_a_running_request_before_its_sequence_is_live(self):
        out = self.active([request_row("running")])
        self.assertEqual(out["state"], "active")
        self.assertEqual(out["kind"], "starting")

    def test_a_pending_request_past_its_deadline_is_not_taken(self):
        self.assertEqual(
            self.active([request_row("pending", deadline=1000.0)])["state"],
            "idle")

    def test_a_blocked_request_never_holds(self):
        self.assertEqual(
            self.active([request_row("pending", blocked="ci refused")])["state"],
            "idle")
        self.assertEqual(
            self.active([request_row("running", blocked="stop not proved")])["state"],
            "idle")

    def test_a_terminal_request_holds_nothing(self):
        self.assertEqual(
            self.active([request_row("completed")])["state"], "idle")

    def test_an_unreadable_request_log_is_doubt(self):
        class Broken:
            def latest_type(self, *args, **kwargs):
                raise RuntimeError("db down")

        store = _Store(Broken())
        with mock.patch("ameesh.staging_watch.storage.of", return_value=store):
            out = staging_watch.active_request(object())
        self.assertEqual(out["state"], "unknown")
        self.assertEqual(out["reason"], "RuntimeError")


class HoldGuardTest(unittest.TestCase):
    def test_an_active_sequence_refuses_under_the_shared_lock(self):
        active = {"state": "active", "run": "run-1", "sha": SHA}
        with mock.patch.object(staging_watch, "hold_lock") as lock, \
                mock.patch.object(staging_watch, "active_run",
                                  return_value=active):
            reason = staging_watch.hold_guard(object())
        self.assertIn("staging in progress", reason)
        self.assertIn("run-1", reason)
        lock.assert_called_once()

    def test_an_unreadable_sequence_is_doubt_and_refuses(self):
        unknown = {"state": "unknown", "reason": "db down"}
        with mock.patch.object(staging_watch, "hold_lock"), \
                mock.patch.object(staging_watch, "active_run",
                                  return_value=unknown):
            reason = staging_watch.hold_guard(object())
        self.assertIn("staging state unreadable", reason)

    def test_an_idle_sequence_allows_the_effect(self):
        with mock.patch.object(staging_watch, "hold_lock"), \
                mock.patch.object(staging_watch, "active_run",
                                  return_value={"state": "idle"}):
            self.assertIsNone(staging_watch.hold_guard(object()))


class ReleaseBlockerStagingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = config.Config(resource_interval=60, host_release_settle=1,
                                 host_release_drain_bound=3600)
        self.control = {"host": "vm", "requested_ts": 1000}
        self.reading = {"sampled_ts": 1010, "turns_in_progress": 0}
        self.footprint = dict(state="idle", capacity="burst",
                              baseline_guard=False, unknown=[], runs=0,
                              runs_source="host measure")

    def blocker(self, staging):
        return host_release.release_blocker(
            self.control, [], self.reading, footprint=self.footprint,
            cfg=self.cfg, now=1030, staging=staging)

    def test_a_running_staging_refuses_the_stop(self):
        reason = self.blocker({"state": "active", "run": "run-1", "sha": SHA})
        self.assertIn("staging in progress", reason)
        self.assertIn("run-1", reason)

    def test_the_stop_goes_once_the_staging_has_ended(self):
        self.assertIsNone(self.blocker({"state": "idle"}))

    def test_an_unreadable_staging_refuses_the_stop(self):
        reason = self.blocker({"state": "unknown", "reason": "db down"})
        self.assertIn("staging state unreadable", reason)

    def test_callers_that_do_not_read_staging_are_unchanged(self):
        self.assertIsNone(host_release.release_blocker(
            self.control, [], self.reading, footprint=self.footprint,
            cfg=self.cfg, now=1030))


class AutoDrainStagingTest(unittest.TestCase):
    """#10031: the drain start is refused under the same #9921 hold."""

    def hold(self, sequence, request):
        with mock.patch.object(staging_watch, "active_run",
                               return_value=sequence), \
                mock.patch.object(staging_watch, "active_request",
                                  return_value=request):
            return host_release._staging_hold(object())

    def test_a_running_sequence_refuses_the_drain_start(self):
        reason = self.hold({"state": "active", "run": "run-1", "sha": SHA},
                           {"state": "idle"})
        self.assertIn("staging in progress", reason)
        self.assertIn("run-1", reason)

    def test_an_unreadable_sequence_is_doubt_and_refuses(self):
        reason = self.hold({"state": "unknown", "reason": "db down"},
                           {"state": "idle"})
        self.assertIn("staging state unreadable", reason)

    def test_a_pending_request_refuses_the_drain_start(self):
        reason = self.hold({"state": "idle"},
                           {"state": "active", "kind": "pending",
                            "run": "req-1", "sha": SHA})
        self.assertIn("staging request pending", reason)
        self.assertIn("req-1", reason)

    def test_a_request_before_its_sequence_refuses_the_drain_start(self):
        reason = self.hold({"state": "idle"},
                           {"state": "active", "kind": "starting",
                            "run": "run-1", "sha": SHA})
        self.assertIn("staging request starting", reason)

    def test_an_unreadable_request_log_is_doubt_and_refuses(self):
        reason = self.hold({"state": "idle"},
                           {"state": "unknown", "reason": "db down"})
        self.assertIn("staging requests unreadable", reason)

    def test_an_idle_staging_allows_the_drain(self):
        self.assertIsNone(self.hold({"state": "idle"}, {"state": "idle"}))
