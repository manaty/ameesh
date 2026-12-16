# SPDX-License-Identifier: AGPL-3.0-only
"""#4148 (B of #3167): strict host release ordering, adapter protocol and runs.

#4435: the release scanner also covers a one-shot executor and the mediated
hosts scanned by their server, from a planned return to the closed return.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from ameesh import (config, db as db_mod, host_idle, host_lifecycle,
                    host_release, registry, storage, work)
from ameesh.mediated_executor import server as mediated_server
from ameesh.runner import Runner

from .support import PgTestCase, scaled


class RunsEvidenceTest(unittest.TestCase):
    def test_a_real_measure_is_usable(self):
        self.assertEqual(host_release.runs_evidence(
            {"runs": 0, "runs_source": "host measure"}), (True, 0, "host measure"))
        self.assertEqual(host_release.runs_evidence(
            {"runs": 2, "runs_source": "declared registry"}), (True, 2, "declared registry"))

    def test_placeholder_or_unreadable_is_unknown_never_zero(self):
        for footprint in ({"runs": 0, "runs_source": "aucune interface de déclaration"},
                          {"runs": 0},
                          {"runs": None, "runs_source": "host measure"},
                          {"runs": -1, "runs_source": "host measure"},
                          {"runs": True, "runs_source": "host measure"},
                          {}):
            with self.subTest(footprint=footprint):
                known, count, source = host_release.runs_evidence(footprint)
                self.assertFalse(known)
                self.assertIsNone(count)
                self.assertTrue(source)


class CanonReadTest(unittest.TestCase):
    def test_duplicate_canon_id_is_not_an_unreadable_canon(self):
        duplicate = NS(id="same", readable=True)
        with mock.patch("ameesh.canon.configured", return_value=[object(), object()]), \
                mock.patch("ameesh.canon.load_configured", return_value=[duplicate]), \
                mock.patch("ameesh.canon.from_config", return_value=duplicate):
            canons, unknown = host_release._canon_read(config.Config())
        self.assertEqual([canon.id for canon in canons], ["same"])
        self.assertFalse(unknown)

    def test_a_canon_read_failure_is_unknown(self):
        with mock.patch("ameesh.canon.configured", return_value=[object()]), \
                mock.patch("ameesh.canon.load_configured", return_value=[]), \
                mock.patch("ameesh.canon.from_config", side_effect=RuntimeError("io")):
            _canons, unknown = host_release._canon_read(config.Config())
        self.assertTrue(unknown)


class StagingOffTest(unittest.TestCase):
    """#9984: a burst host really stopped by the VM adapter is off for staging."""

    @staticmethod
    def canon(capacity="burst"):
        return NS(hosts=[NS(title="ag2", fiche=NS(data={"capacity": capacity}))])

    @staticmethod
    def control(**extra):
        row = dict(host="ag2", mode="draining", release_state="idle-drained",
                   claims_open=False, generation=4, release_epoch=2)
        row.update(extra)
        return row

    def reason(self, control=None, capacity="burst", status="done",
               powering=False, held=None):
        store = NS(host_lifecycle=NS(get=lambda host: control or self.control()))
        queue = mock.Mock()
        queue.status.return_value = status
        queue.powering.return_value = powering
        queue.stopped_since_done.return_value = held
        with mock.patch.object(host_release.storage, "of", return_value=store), \
                mock.patch("ameesh.storage.postgres.vm_adapter.Queue",
                           return_value=queue):
            return host_release.staging_off_reason(
                None, object(), "ag2", canons=[self.canon(capacity)])

    def test_a_settled_stop_is_off_with_the_exact_marker(self):
        reason = self.reason()
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith(host_release.STAGING_OFF_MARKER))
        self.assertIn("generation 4", reason)

    def test_any_doubt_keeps_the_host_required(self):
        cases = {
            "lost": dict(control=self.control(mode="lost")),
            "wake in progress": dict(control=self.control(mode="available")),
            "release not settled": dict(control=self.control(release_state="draining")),
            "claims open": dict(control=self.control(claims_open=True)),
            "wake requested": dict(control=self.control(return_requested_ts=1.0)),
            "power-on in flight": dict(powering=True),
            "stop request pending": dict(status="pending"),
            "stop request obsolete": dict(status="obsolete"),
            "baseline host": dict(capacity="baseline"),
            "no control": dict(control=NS()),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                if "control" in kwargs and not kwargs["control"]:
                    store = NS(host_lifecycle=NS(get=lambda host: None))
                    with mock.patch.object(host_release.storage, "of",
                                           return_value=store):
                        self.assertIsNone(host_release.staging_off_reason(
                            None, object(), "ag2", canons=[self.canon()]))
                else:
                    self.assertIsNone(self.reason(**kwargs))

    def test_a_stop_of_an_earlier_epoch_still_holds(self):
        # #10374: stop done in epoch 1, draining request opens epoch 2.
        reason = self.reason(status=None, held=1)
        self.assertTrue(reason.startswith(host_release.STAGING_OFF_MARKER))
        self.assertIn("release epoch 1", reason)
        self.assertIsNone(self.reason(status=None, held=None))
        # The fallback never stands in for the current epoch's own request.
        self.assertIsNone(self.reason(status="pending", held=2))
        for doubt in (dict(powering=True),
                      dict(control=self.control(return_requested_ts=1.0)),
                      dict(control=self.control(claims_open=True))):
            with self.subTest(doubt):
                self.assertIsNone(self.reason(status=None, held=1, **doubt))

    def test_an_unreadable_canon_is_doubt(self):
        with mock.patch.object(host_release, "_canon_read",
                               return_value=([], True)):
            self.assertIsNone(host_release.staging_off_reason(
                config.Config(), object(), "ag2"))


class DecisionTest(unittest.TestCase):
    def footprint(self, **extra):
        return dict(dict(state="idle", capacity="burst", baseline_guard=False,
                         unknown=[], runs=0, runs_source="host measure"), **extra)

    def test_auto_drain_requires_a_hook_a_burst_host_and_declared_zero_runs(self):
        self.assertIsNone(host_release.auto_drain_blocker(
            self.footprint(), None, hook="/hook"))
        for fp, hook, held in (
                (self.footprint(), None, None),
                (self.footprint(capacity="baseline"), "/hook", None),
                (self.footprint(baseline_guard=True), "/hook", None),
                (self.footprint(state="busy"), "/hook", None),
                (self.footprint(unknown=["stale"]), "/hook", None),
                (self.footprint(runs_source="aucune interface de déclaration"),
                 "/hook", None),
                (self.footprint(runs=1), "/hook", None),
                (self.footprint(), "/hook", {"host": "vm"})):
            with self.subTest(fp=fp, hook=hook, held=held):
                self.assertIsNotNone(host_release.auto_drain_blocker(
                    fp, None, hook=hook, held=held))
        self.assertIsNotNone(host_release.auto_drain_blocker(
            self.footprint(), {"mode": "draining"}, hook="/hook"))

    def test_release_needs_a_post_withdrawal_quiet_reading_and_no_lease(self):
        cfg = config.Config(resource_interval=60, host_release_settle=1,
                            host_release_drain_bound=3600)
        control = {"host": "vm", "requested_ts": 1000}
        reading = {"sampled_ts": 1010, "turns_in_progress": 0}
        self.assertIsNone(host_release.release_blocker(
            control, [], reading, footprint=self.footprint(), cfg=cfg, now=1030))
        for reason, listing, sample, fp in (
                ("runs unknown", [], 1010,
                 self.footprint(runs_source="aucune interface de déclaration")),
                ("declared runs", [], 1010, self.footprint(runs=1)),
                ("turn", [], 1010, self.footprint()),
                ("lease", [{"host": "vm", "lease_live": True}], 1010,
                 self.footprint()),
                ("before withdrawal", [], 900, self.footprint()),
                ("stale", [], 1, self.footprint())):
            with self.subTest(reason=reason):
                row = dict(reading, turns_in_progress=1 if reason == "turn" else 0,
                           sampled_ts=sample)
                self.assertIsNotNone(host_release.release_blocker(
                    control, listing, row, footprint=fp, cfg=cfg, now=1030))
        self.assertIn("overdue", host_release.release_blocker(
            control, [], reading, footprint=self.footprint(), cfg=cfg, now=5000))

    def test_return_only_wakes_a_host_its_agent_cannot_leave(self):
        control = {"host": "vm", "mode": "draining", "claims_open": False}
        listing = [dict(name="pinned", host="vm", mode="execute", status="idle",
                        actionable_lots=1, unread=0, admitted_hosts=["vm"]),
                   dict(name="movable", host="vm", mode="execute", status="idle",
                        actionable_lots=1, unread=0, admitted_hosts=["vm", "other"]),
                   dict(name="elected", host="vm", mode="execute", status="idle",
                        releve="election", actionable_lots=1, unread=0,
                        admitted_hosts=["vm"]),
                   dict(name="nowhere", host="vm", mode="execute", status="idle",
                        actionable_lots=1, unread=0, admitted_hosts=[])]
        self.assertEqual(host_release.return_targets(
            control, listing, {"vm": control, "other": {"host": "other",
                                                        "mode": "available"}},
            known_hosts={"vm", "other"}, holds={}), ["pinned"])
        self.assertEqual(host_release.return_targets(
            control, listing, {"vm": control},
            known_hosts={"vm"}, holds={"vm": {}}), [])


class HostReleaseTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_lifecycle, host_release_locks, host_resources, host_holds "
                        "CASCADE")
        self.api = storage.of(self.db)
        self.tmpdir = tempfile.mkdtemp(dir=self.tmp)
        self.log = os.path.join(self.tmpdir, "hook.log")
        self.script = os.path.join(self.tmpdir, "hook.py")
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent("""\
                import os, sys, time
                state, host = sys.argv[1], sys.argv[2]
                with open(os.environ["HOOK_LOG"], "a", encoding="utf-8") as fh:
                    fh.write("%s %s %s\\n" % (state, host,
                                              os.environ.get("AMEESH_HOST_GENERATION", "")))
                fail = os.environ.get("HOOK_FAIL", "")
                if state in fail.split(","):
                    sys.exit(7)
                # #5932: queued asynchronous transition (normal wait, not 0/1).
                wait = os.environ.get("HOOK_WAIT", "")
                if state in wait.split(","):
                    sys.exit(75)
                barrier = os.environ.get("HOOK_BARRIER")
                if barrier and state == "idle-drained":
                    open(barrier + ".started", "w", encoding="utf-8").close()
                    while not os.path.exists(barrier + ".release"):
                        time.sleep(0.05)
                """))
        self._env = {"HOOK_LOG": self.log}
        self._old = {key: os.environ.get(key)
                     for key in ("HOOK_LOG", "HOOK_FAIL", "HOOK_RUNS",
                                 "HOOK_BARRIER", "HOOK_WAIT")}
        for key in ("HOOK_FAIL", "HOOK_RUNS", "HOOK_BARRIER", "HOOK_WAIT"):
            os.environ.pop(key, None)
        os.environ.update(self._env)
        self.addCleanup(self._restore_env)
        self._runs = mock.patch.object(
            host_release, "runs_evidence", return_value=(True, 0, "host measure"))
        self._runs.start()
        self.addCleanup(self._runs.stop)
        self._runs_stopped = False
        self.cfg = dataclasses.replace(
            self.cfg, host="vm", resource_interval=60, idle_after_s=60,
            host_release_settle=0, host_release_drain_bound=3600,
            host_release_retry=1, host_release_interval=0,
            # #5629 : un crochet retenu par une barrière est tué passé ce délai
            # (puis `busy`) ; sous psql chargé, la fenêtre entre la barrière
            # et ses assertions dépasse 5 s : le délai suit l'échelle du banc
            lifecycle_hook_timeout=scaled(5),
            lifecycle_hooks={"vm": "%s %s" % (sys.executable, self.script)})

    def _restore_env(self):
        for key, old in self._old.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    def add_agent(self, name="worker", *, host="vm", admitted=("vm",), **extra):
        registry.upsert(self.db, name, harness="deepseek", host=host,
                        cwd="/work/" + name, mode="execute")
        self.db.execute(
            "UPDATE agent_registry SET status='idle', status_since=now()-interval '1 hour', "
            "admitted_hosts=string_to_array(%s, ',') WHERE name=%s",
            (",".join(admitted) or None, name))
        for key, value in extra.items():
            self.db.execute("UPDATE agent_registry SET %s=%%s WHERE name=%%s" % key,
                            (value, name))
        return name

    def reading(self, *, host="vm", ts=None, turns=0, **extra):
        row = self.api.hosts.record(dict({
            "host": host, "turns_in_progress": turns, "cpu_count": 8,
            "mem_total_bytes": 16 * 1024 ** 3, "mem_available_bytes": 12 * 1024 ** 3,
            "app_cpu": 0.1, "load1": 0.1,
            "cgroup": {"container": False, "limits_readable": True}}, **extra))
        if ts is not None:
            self.db.execute("UPDATE host_resources SET sampled_at=to_timestamp(%s) "
                            "WHERE id=%s", (float(ts), row["id"]))
            row["sampled_ts"] = float(ts)
        return row

    def quiet_history(self, *, host="vm", now=None, idle=120):
        now = time.time() if now is None else float(now)
        for offset in (idle, idle / 2.0, 0):
            self.reading(host=host, ts=now - offset)

    def calls(self):
        try:
            with open(self.log, encoding="utf-8") as fh:
                return [line.split() for line in fh if line.strip()]
        except FileNotFoundError:
            return []

    def states(self):
        """Adapter state calls, without the read-only `runs` declarations."""
        return [call[0] for call in self.calls() if call[0] != "runs"]

    def clear_calls(self):
        open(self.log, "w", encoding="utf-8").close()

    def unknown_runs(self):
        if not self._runs_stopped:
            self._runs.stop()
            self._runs_stopped = True

    def once(self, *, local_host=None, now=None, actor="runner-test"):
        return host_release.once(self.cfg, self.db, local_host=local_host,
                                 actor=actor, now=now)

    def control(self, host="vm"):
        return self.api.host_lifecycle.get(host)

    def test_a_running_staging_sequence_refuses_the_automatic_drain(self):
        """#10031: the hold already refuses the halt; it also refuses the drain
        start that would close the claims under a rolling restart."""
        self.add_agent()
        self.quiet_history()
        now = time.time()
        active = {"state": "active", "run": "run-10031", "sha": "a" * 40}
        with mock.patch("ameesh.staging_watch.active_run",
                        return_value=active):
            self.once(local_host="vm", now=now)
        self.assertIsNone(self.control())
        self.assertEqual(self.states(), [])

    def test_a_pending_staging_request_refuses_the_automatic_drain(self):
        """#10031: before the first sequence snapshot the host is only
        `draining`, which `staging-off` does not report: the drain would leave
        the sequence a host with closed claims for its rolling restart."""
        self.add_agent()
        self.quiet_history()
        now = time.time()
        pending = {"state": "active", "kind": "pending", "run": "req-10031",
                   "sha": "a" * 40}
        with mock.patch("ameesh.staging_watch.active_run",
                        return_value={"state": "idle"}), \
                mock.patch("ameesh.staging_watch.active_request",
                           return_value=pending):
            self.once(local_host="vm", now=now)
        self.assertIsNone(self.control())
        self.assertEqual(self.states(), [])

    def test_idle_burst_is_drained_then_released_and_claims_stay_closed(self):
        self.add_agent()
        self.quiet_history()
        now = time.time()
        self.once(local_host="vm", now=now)
        control = self.control()
        self.assertEqual((control["mode"], control["release_state"],
                          control["automatic"]), ("draining", "draining", True))
        self.assertFalse(control["claims_open"])
        self.assertEqual(self.states(), ["draining"])
        self.assertIsNone(registry.claim(self.db, "worker", "other", ttl_seconds=60))
        # A post-withdrawal quiet reading proves the drain, then the adapter
        # is told to release the resource.
        self.reading()
        self.once(now=time.time())
        control = self.control()
        self.assertEqual((control["release_state"], control["hook_state"]),
                         ("idle-drained", "idle-drained"))
        self.assertFalse(control["claims_open"])
        self.assertEqual([call[0] for call in self.calls()],
                         ["draining", "idle-drained"])
        self.assertIsNone(registry.claim(self.db, "worker", "other", ttl_seconds=60))
        # Replay: the journal keeps one call per generation and state.
        self.once(now=time.time() + 1)
        self.assertEqual([call[0] for call in self.calls()],
                         ["draining", "idle-drained"])

    def test_baseline_guard_and_hold_are_never_drained(self):
        self.add_agent()
        self.quiet_history()
        now = time.time()
        with mock.patch.object(host_idle, "snapshot",
                               return_value={"vm": dict(
                                   state="idle", capacity="baseline",
                                   baseline_guard=False, unknown=[],
                                   runs=0, runs_source="host measure")}):
            self.once(local_host="vm", now=now)
            self.assertIsNone(self.control())
        with mock.patch.object(host_idle, "snapshot",
                               return_value={"vm": dict(
                                   state="idle", capacity="burst",
                                   baseline_guard=True, unknown=[],
                                   runs=0, runs_source="host measure")}):
            self.once(local_host="vm", now=now)
            self.assertIsNone(self.control())
        self.api.hosts.hold("vm", reason="maintenance", author="human:op",
                            seconds=600)
        self.once(local_host="vm", now=now)
        self.assertIsNone(self.control())

    def test_explicit_baseline_cards_never_lift_the_elected_guard(self):
        # #5914 (cx3's negative test): AG1 and AG2 carry `capacity: baseline`,
        # which fills the baseline; AG3 (here `vm`) holds an elected role,
        # then is its ready reserve. The real singleton projection of the
        # automatic drain must still read the election and refuse the drain.
        self.add_agent()
        self.quiet_history()
        canon = NS(hosts=[NS(title=h, policy=None,
                             fiche=NS(data={"capacity": "baseline"}))
                          for h in ("ag1", "ag2")])
        roles = (dict(holder="vm", candidates=[dict(host="vm", ready=True)]),
                 dict(holder="ag1", candidates=[dict(host="ag1", ready=True),
                                                dict(host="vm", ready=True)]))
        with mock.patch.object(host_release, "_canon_read",
                               return_value=([canon], False)), \
                mock.patch.object(host_lifecycle, "critical_names",
                                  return_value={"pilot"}):
            for role in roles:
                with mock.patch("ameesh.election.status", return_value=role):
                    self.once(local_host="vm", now=time.time())
                self.assertIsNone(self.control(), role)
            self.assertEqual(self.states(), [])
            # Control: without an elected role the same burst host drains.
            with mock.patch("ameesh.election.status",
                            return_value=dict(holder="ag1", candidates=[])):
                self.once(local_host="vm", now=time.time())
        self.assertEqual(self.control()["mode"], "draining")
        self.assertEqual(self.states(), ["draining"])

    def test_unknown_runs_never_drain_and_raise_the_147_alert(self):
        self.add_agent()
        self.quiet_history()
        self.unknown_runs()
        self.once(local_host="vm", now=time.time())
        self.assertIsNone(self.control())
        alerts = host_release.alerts(self.cfg, self.db, time.time())
        self.assertEqual([alert["type"] for alert in alerts],
                         ["host_release_no_runs"])
        self.assertIn("#4147", alerts[0]["detail"])

    def test_runs_interface_none_drains_and_releases_without_the_alert(self):
        # #5905: the real A projection, not a mocked run count
        self.unknown_runs()
        self.cfg = dataclasses.replace(self.cfg, runs_interfaces={"vm": "none"})
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.assertEqual(self.control()["mode"], "draining")
        self.reading()
        self.once(local_host="vm", now=time.time() + 1)
        self.assertEqual(self.states(), ["draining", "idle-drained"])
        self.assertEqual(self.control()["release_state"], "idle-drained")
        self.assertEqual(host_release.alerts(self.cfg, self.db, time.time()), [])

    def test_declared_zero_runs_and_no_hold_drain_the_idle_burst_host(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.assertEqual(self.control()["mode"], "draining")
        self.assertEqual(self.states(), ["draining"])

    def test_unreadable_canon_never_reopens_without_busy(self):
        self.add_agent()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.api.host_lifecycle.expire_returns(open_claims=False)
        with mock.patch("ameesh.canon.configured", return_value=[object()]), \
                mock.patch("ameesh.canon.load_configured",
                           side_effect=RuntimeError("unreadable canon")):
            with self.assertRaises(ValueError):
                host_lifecycle.undrain(self.cfg, self.db, "vm", actor="human:op")
            control = self.control()
            self.assertEqual(control["mode"], "returning")
            self.assertFalse(control["claims_open"])
            self.assertIsNotNone(control["return_requested_ts"])
            alerts = host_release.alerts(self.cfg, self.db, time.time())
            self.assertIn("host_release_canon_unreadable",
                          [alert["type"] for alert in alerts])
            self.once(now=time.time())
            self.assertFalse(self.control()["claims_open"])
            self.assertEqual(self.control()["mode"], "returning")

    def test_hook_added_after_a_drain_closes_claims_before_draining(self):
        self.add_agent()
        no_hook = dataclasses.replace(self.cfg, lifecycle_hooks={})
        host_lifecycle.drain(no_hook, self.db, "vm", duration=3600,
                             actor="human:op")
        self.assertTrue(self.control()["claims_open"])
        self.once(now=time.time())
        control = self.control()
        self.assertFalse(control["claims_open"])
        self.assertEqual(control["hook_state"], "draining")

    def test_released_host_waking_is_not_lost_before_a_post_ack_reading(self):
        worker = self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.reading()
        self.once(now=time.time())
        self.assertEqual(self.control()["release_state"], "idle-drained")
        work.add(self.db, title="wake", assignee=worker, app="ameesh")
        self.once(now=time.time() + 1)
        self.assertEqual(self.control()["release_state"], "busy")
        self.assertFalse(self.control()["claims_open"])
        # The VM is off: its readings go stale while `busy` boots it. This is
        # not a lost host until the boot grace expires.
        self.db.execute("UPDATE host_resources SET sampled_at=now()-interval '1 hour' "
                        "WHERE host='vm'")
        changed = self.api.host_lifecycle.detect_losses(
            actor="runner", older_than=180, released_grace=900)
        self.assertEqual(changed, [])
        self.assertEqual(self.control()["mode"], "draining")
        self.db.execute("UPDATE host_lifecycle SET updated_at=now()-interval '2 hours' "
                        "WHERE host='vm'")
        changed = self.api.host_lifecycle.detect_losses(
            actor="runner", older_than=180, released_grace=60)
        self.assertEqual([row["mode"] for row in changed], ["lost"])

    def test_new_drain_does_not_erase_an_in_flight_release(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        gen1, epoch1 = control["generation"], control["release_epoch"]
        self.assertIsNotNone(self.api.host_lifecycle.begin_transition(
            "vm", gen1, "idle-drained", release_epoch=epoch1, actor="runner",
            stale_after=300, retry_after=0))
        # The external release hook is still running; a planned return then a
        # new drain must keep its marker.
        self.db.execute("UPDATE host_lifecycle SET hook_state='busy' WHERE host='vm'")
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.api.host_lifecycle.expire_returns(open_claims=False)
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        control = self.control()
        self.assertEqual(control["hook_attempt_state"], "idle-drained")
        self.assertEqual(control["hook_attempt_generation"], gen1)
        self.assertEqual(control["hook_attempt_epoch"], epoch1)
        # No reopening while the old hook is in flight.
        self.assertIsNone(self.api.host_lifecycle.reopen_return(
            "vm", generation=control["generation"],
            release_epoch=control["release_epoch"], actor="runner",
            attempt_stale_after=420))
        # The old hook ends: its external release is journalled as stale and
        # the current hook state becomes idle-drained (last effect wins).
        self.assertIsNone(self.api.host_lifecycle.finish_transition(
            "vm", gen1, "idle-drained", release_epoch=epoch1, actor="runner",
            detail={}))
        control = self.control()
        self.assertIsNone(control["hook_attempt_state"])
        self.assertEqual(control["hook_state"], "idle-drained")
        journal = self.api.host_lifecycle.transition_journal("vm")
        stale = [row for row in journal
                 if row["state"] == "idle-drained" and row["generation"] == gen1]
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0]["detail"].get("stale"))
        # The stale release is newer than every busy acknowledgement: still no
        # reopening until a fresh busy hook.
        self.assertIsNone(self.api.host_lifecycle.reopen_return(
            "vm", generation=control["generation"],
            release_epoch=control["release_epoch"], actor="runner",
            attempt_stale_after=420))
        busy = self.api.host_lifecycle.begin_transition(
            "vm", control["generation"], "busy",
            release_epoch=control["release_epoch"], actor="runner",
            stale_after=300, retry_after=0)
        self.assertIsNotNone(busy)
        self.api.host_lifecycle.finish_transition(
            "vm", control["generation"], "busy",
            release_epoch=control["release_epoch"], actor="runner",
            detail={"previous_hook_state": "idle-drained"})
        opened = self.api.host_lifecycle.reopen_return(
            "vm", generation=control["generation"],
            release_epoch=control["release_epoch"], actor="runner",
            attempt_stale_after=420)
        self.assertIsNotNone(opened)
        self.assertTrue(opened["claims_open"])

    def test_release_decision_is_refused_after_a_return(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.assertEqual((control["mode"], control["hook_state"]),
                         ("draining", "draining"))
        epoch, generation = control["release_epoch"], control["generation"]
        # A return slips between the scanner's release decision and its
        # begin_transition: the decision must not survive the epoch bump.
        self.api.host_lifecycle.undrain("vm", actor="human:op", claims_open=True)
        self.assertEqual(self.control()["mode"], "returning")
        self.assertTrue(self.control()["claims_open"])
        attempt = self.api.host_lifecycle.begin_transition(
            "vm", generation, "idle-drained", release_epoch=epoch,
            actor="runner", stale_after=30, retry_after=0)
        self.assertIsNone(attempt)
        states = [row["state"] for row in self.api.host_lifecycle.transition_journal("vm")]
        self.assertEqual(states, ["draining"])

    def test_explicit_undrain_survives_an_inflight_release_without_work(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.reading()
        barrier = os.path.join(self.tmpdir, "barrier2")
        os.environ["HOOK_BARRIER"] = barrier
        self.addCleanup(lambda: os.environ.pop("HOOK_BARRIER", None))
        errors = []

        def scan():
            other = db_mod.connect(self.cfg)
            try:
                host_release.once(self.cfg, other, local_host=None,
                                  actor="runner-thread", now=time.time())
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                other.close()

        thread = threading.Thread(target=scan, daemon=True)
        thread.start()
        marker = barrier + ".started"
        deadline = time.time() + 15
        while not os.path.exists(marker) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(marker), "hook did not start: %r" % (errors,))
        # Explicit undrain, no work at all: the intent must survive the hook.
        host_lifecycle.undrain(self.cfg, self.db, "vm", actor="human:op")
        control = self.control()
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertFalse(control["claims_open"])
        open(barrier + ".release", "w").close()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.control()["release_state"], "idle-drained")
        self.assertIsNotNone(self.control()["return_requested_ts"])
        # The scanner answers `busy` because of the intent, not because of work.
        self.once(now=time.time())
        self.assertIn("busy", self.states())
        self.assertFalse(self.control()["claims_open"])
        self.reading()
        self.once(now=time.time())
        self.assertTrue(self.control()["claims_open"])
        self.assertEqual(self.control()["mode"], "returning")

    def test_advance_host_does_not_open_a_due_planned_return(self):
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        host_lifecycle.advance_host(self.db, "vm", limits_for=lambda host: {"max": 1})
        control = self.control()
        self.assertEqual(control["mode"], "returning")
        self.assertFalse(control["claims_open"])
        self.assertNotEqual(control["release_state"], "busy")

    def test_return_waits_for_an_in_flight_idle_drained_hook(self):
        worker = self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.reading()
        barrier = os.path.join(self.tmpdir, "barrier")
        os.environ["HOOK_BARRIER"] = barrier
        self.addCleanup(lambda: os.environ.pop("HOOK_BARRIER", None))
        errors = []

        def scan():
            other = db_mod.connect(self.cfg)
            try:
                host_release.once(self.cfg, other, local_host=None,
                                  actor="runner-thread", now=time.time())
            except Exception as exc:  # pragma: no cover - surfaced in the test
                errors.append(exc)
            finally:
                other.close()

        thread = threading.Thread(target=scan, daemon=True)
        thread.start()
        marker = barrier + ".started"
        deadline = time.time() + scaled(15)  # #5629 : borne haute
        while not os.path.exists(marker) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(marker),
                        "idle-drained hook did not start: %r" % (errors,))
        # Work arrives and an operator asks for the host back while the
        # release hook is held: no claim may reopen.
        work.add(self.db, title="wake", assignee=worker, app="ameesh")
        host_lifecycle.undrain(self.cfg, self.db, "vm", actor="human:op")
        control = self.control()
        self.assertEqual(control["mode"], "draining")
        self.assertFalse(control["claims_open"])
        self.assertNotIn("busy", self.states())
        open(barrier + ".release", "w").close()
        thread.join(scaled(30))
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.control()["release_state"], "idle-drained")
        self.assertFalse(self.control()["claims_open"])
        # The scanner now answers `busy`; only a post-ack reading reopens.
        self.once(now=time.time())
        self.assertEqual(self.control()["mode"], "draining")
        self.assertFalse(self.control()["claims_open"])
        self.reading()
        self.once(now=time.time())
        self.assertTrue(self.control()["claims_open"])
        self.assertEqual(self.control()["mode"], "returning")
        self.assertLess(self.states().index("idle-drained"),
                        self.states().index("busy"))

    def test_no_adapter_drain_leaves_claims_open_for_old_returns(self):
        self.add_agent()
        no_hook = dataclasses.replace(self.cfg, lifecycle_hooks={})
        host_lifecycle.drain(no_hook, self.db, "vm", duration=3600,
                             actor="human:op")
        control = self.control()
        self.assertEqual(control["mode"], "draining")
        self.assertTrue(control["claims_open"])
        # The old binary's undrain does not touch claims_open; the SQL
        # function must let its agents return from `returning`.
        self.db.execute("UPDATE host_lifecycle SET mode='returning', actor='old', "
                        "return_at=NULL, updated_at=clock_timestamp() WHERE host='vm'")
        opened = self.db.query(
            "SELECT ameesh_host_claims_open('vm') AS open")[0]["open"]
        self.assertTrue(opened)
        self.assertTrue(self.control()["claims_open"])

    def test_closed_scheduled_return_reopens_claims_without_a_hook(self):
        self.add_agent()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=3600,
                                      close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.api.host_lifecycle.expire_returns(open_claims=False)
        self.assertEqual(self.control()["mode"], "returning")
        self.assertFalse(self.control()["claims_open"])
        self.once(now=time.time())
        self.assertTrue(self.control()["claims_open"])

    def test_once_runner_makes_one_release_pass_and_completes_the_return(self):
        self.add_agent()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=3600,
                                      close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.assertEqual(self.control()["mode"], "draining")
        self.assertFalse(self.control()["claims_open"])
        # No long-running runner: the one-shot pass itself must expire the
        # planned return, reopen the claims and close it before handing back.
        Runner(self.cfg, self.db, once=True).start_host_release_poll()
        control = self.control()
        self.assertTrue(control["claims_open"])
        self.assertEqual(control["mode"], "available")

    def test_mediated_server_pass_completes_a_mediated_scheduled_return(self):
        self.add_agent()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=3600,
                                      close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        with mock.patch.object(mediated_server, "mediated_hosts",
                               return_value=["vm"]):
            completed = mediated_server.release_once(self.cfg, self.db)
        control = self.control()
        self.assertTrue(control["claims_open"])
        self.assertEqual(control["mode"], "available")
        self.assertEqual(completed, ["vm"])

    def test_mediated_server_pass_leaves_a_native_host_to_its_runner(self):
        self.add_agent()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=3600,
                                      close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        # Another host is mediated: the pass runs and must still not expire the
        # native host's planned return (its own runner does that).
        with mock.patch.object(mediated_server, "mediated_hosts",
                               return_value=["other"]):
            completed = mediated_server.release_once(self.cfg, self.db)
        self.assertEqual(completed, [])
        control = self.control()
        self.assertFalse(control["claims_open"])
        self.assertEqual(control["mode"], "draining")

    def test_expire_returns_can_be_restricted_to_hosts(self):
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=3600,
                                      close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.assertEqual(self.api.host_lifecycle.expire_returns(
            open_claims=False, hosts=["other"]), [])
        self.assertEqual(self.control()["mode"], "draining")
        rows = self.api.host_lifecycle.expire_returns(
            open_claims=False, hosts=["vm"])
        self.assertEqual([row["host"] for row in rows], ["vm"])
        self.assertEqual(self.control()["mode"], "returning")
        self.assertFalse(self.control()["claims_open"])

    def test_mediated_release_loop_runs_a_pass_before_waiting(self):
        class Pool:
            @contextlib.contextmanager
            def connection(self):
                yield "db"
        app = NS(closing=threading.Event(), pool=Pool())
        seen = []

        def pass_(cfg, db):
            seen.append((cfg, db))
            app.closing.set()

        with mock.patch.object(mediated_server, "release_once", side_effect=pass_):
            mediated_server._release_loop(app, self.cfg, interval=3600)
        self.assertEqual(seen, [(self.cfg, "db")])

    def test_old_binary_return_is_not_closed_forever_after_the_migration(self):
        # Between migration 0507 and the restart, or after a rollback, the old
        # code moves draining -> returning -> available without touching
        # claims_open. The SQL function must not keep such a host closed.
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op")
        self.db.execute("UPDATE host_lifecycle SET mode='returning', actor='human:op', "
                        "return_at=NULL, updated_at=clock_timestamp() WHERE host='vm'")
        self.db.execute("UPDATE host_lifecycle SET mode='available', "
                        "updated_at=clock_timestamp() WHERE host='vm'")
        opened = self.db.query(
            "SELECT ameesh_host_claims_open('vm') AS open")[0]["open"]
        self.assertTrue(opened)

    def test_reopen_return_is_refused_after_a_new_withdrawal(self):
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        snapshot = self.control()
        self.api.host_lifecycle.undrain("vm", actor="human:op", claims_open=True)
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        self.assertEqual(self.control()["mode"], "draining")
        self.assertFalse(self.control()["claims_open"])
        stale = self.api.host_lifecycle.reopen_return(
            "vm", generation=snapshot["generation"],
            release_epoch=snapshot["release_epoch"], actor="runner")
        self.assertIsNone(stale)
        self.assertEqual(self.control()["mode"], "draining")
        self.assertFalse(self.control()["claims_open"])

    def _ag3_state(self):
        """#7913: replay ameesh-agents-3 on 20/11: a drain acknowledged
        `draining`, then a return without any `busy` answer (no adapter at
        the time) left it available, claims open, release and hook states
        still `draining`."""
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.assertEqual(self.states(), ["draining"])
        hooked = self.cfg
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.api.host_lifecycle.expire_returns(open_claims=False)
        self.once(now=time.time())
        self.api.host_lifecycle.complete_return("vm", self.control()["generation"])
        self.cfg = hooked
        # The binary of 19/11 did not move the release state with the gate.
        self.db.execute("UPDATE host_lifecycle SET release_state='draining' "
                        "WHERE host='vm'")
        control = self.control()
        self.assertEqual((control["mode"], control["claims_open"],
                          control["release_state"], control["hook_state"]),
                         ("available", True, "draining", "draining"))
        self.clear_calls()
        return control

    def test_ag3_busy_release_resyncs_before_a_new_drain(self):
        self._ag3_state()
        self.db.execute("UPDATE host_lifecycle SET generation=6, release_state='busy' "
                        "WHERE host='vm'")
        control = self.control()
        self.assertEqual((control["mode"], control["generation"],
                          control["claims_open"], control["hook_state"],
                          control["release_state"]),
                         ("available", 6, True, "draining", "busy"))
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        for _ in range(2):
            self.once(now=time.time())
            control = self.control()
            self.assertFalse(control["claims_open"])
            self.assertIsNone(registry.claim(self.db, "worker", "other", ttl_seconds=60))
        self.assertEqual(self.states(), ["busy", "draining"])
        self.assertTrue(all(call[2] == str(control["generation"])
                            for call in self.calls() if call[0] != "runs"))

    def test_stale_draining_ack_resyncs_busy_before_a_new_drain(self):
        old = self._ag3_state()
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        control = self.control()
        self.assertEqual(control["generation"], old["generation"] + 1)
        self.assertEqual(control["hook_state"], "draining")
        self.reading()
        for _ in range(5):
            self.once(now=time.time())
            control = self.control()
            # A resync `busy` is not a return: the withdrawal goes on.
            self.assertEqual(control["mode"], "draining")
            self.assertFalse(control["claims_open"])
            self.assertIsNone(registry.claim(self.db, "worker", "other",
                                             ttl_seconds=60))
        self.assertEqual(self.states(), ["busy", "draining", "idle-drained"])
        self.assertTrue(all(call[2] == str(control["generation"])
                            for call in self.calls() if call[0] != "runs"))
        self.assertEqual((control["release_state"], control["hook_state"]),
                         ("idle-drained", "idle-drained"))

    def test_stale_draining_ack_resyncs_busy_before_an_automatic_drain(self):
        old = self._ag3_state()
        self.quiet_history()
        for _ in range(5):
            self.once(local_host="vm", now=time.time())
            self.reading()
            control = self.control()
            self.assertEqual(control["mode"], "draining")
            self.assertFalse(control["claims_open"])
            self.assertIsNone(registry.claim(self.db, "worker", "other",
                                             ttl_seconds=60))
        self.assertTrue(control["automatic"])
        self.assertEqual(control["generation"], old["generation"] + 1)
        self.assertEqual(self.states(), ["busy", "draining", "idle-drained"])
        self.assertEqual((control["release_state"], control["hook_state"]),
                         ("idle-drained", "idle-drained"))

    def _return_after_resync(self, *, released, automatic=False):
        self._ag3_state()
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        self.reading()
        self.once(now=time.time())
        self.once(now=time.time())
        expected = ["busy", "draining"]
        if released:
            self.once(now=time.time())
            expected.append("idle-drained")
        self.assertEqual(self.states(), expected)
        self.assertEqual(self.control()["hook_state"], expected[-1])
        # #7913 (avis mty-amh-qa-01): the resync `busy` must not refuse the
        # `busy` of a return later in the same withdrawal, explicit (undrain)
        # or automatic (an agent that must come back, `return_targets`).
        if automatic:
            self.db.execute("UPDATE agent_registry SET restart_requested_at=now() "
                            "WHERE name='worker'")
            self.once(now=time.time())
            control = self.control()
        else:
            control = host_release.request_return(self.cfg, self.db, "vm",
                                                  actor="human:op")
        self.assertEqual(self.states(), expected + ["busy"])
        self.assertEqual(control["hook_state"], "busy")
        self.assertFalse(control["claims_open"])
        self.reading()
        self.once(now=time.time())
        control = self.control()
        self.assertEqual((control["mode"], control["claims_open"]),
                         ("returning", True))
        self.assertEqual(self.states(), expected + ["busy"])

    def test_return_after_the_resync_while_draining(self):
        self._return_after_resync(released=False)

    def test_return_after_the_resync_once_released(self):
        self._return_after_resync(released=True)

    def test_automatic_return_after_the_resync_while_draining(self):
        self._return_after_resync(released=False, automatic=True)

    def test_automatic_return_after_the_resync_once_released(self):
        self._return_after_resync(released=True, automatic=True)

    def test_stale_draining_ack_with_a_return_request_still_returns(self):
        self._ag3_state()
        self.api.host_lifecycle.drain("vm", actor="human:op", close_claims=True)
        self.api.host_lifecycle.note_return_request("vm", actor="human:op")
        self.once(now=time.time())
        self.assertEqual(self.states(), ["busy"])
        self.assertEqual(self.control()["release_state"], "busy")
        self.reading()
        self.once(now=time.time())
        self.assertEqual(self.control()["mode"], "returning")
        self.assertTrue(self.control()["claims_open"])
        self.assertEqual(self.states(), ["busy"])

    def test_return_without_adapter_moves_the_release_state_with_the_gate(self):
        self.add_agent()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=3600,
                                      close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.api.host_lifecycle.expire_returns(open_claims=False)
        self.assertEqual(self.control()["release_state"], "draining")
        self.once(now=time.time())
        self.api.host_lifecycle.complete_return("vm", self.control()["generation"])
        control = self.control()
        self.assertEqual((control["mode"], control["claims_open"],
                          control["release_state"]), ("available", True, "busy"))

    def test_draining_hook_failure_keeps_claims_closed_and_alerts(self):
        self.add_agent()
        self.quiet_history()
        os.environ["HOOK_FAIL"] = "draining"
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.assertEqual(control["mode"], "draining")
        self.assertEqual(control["release_state"], "draining")
        self.assertFalse(control["claims_open"])
        self.assertEqual(control["release_error_state"], "draining")
        self.assertIn("exit 7", control["release_error"])
        alerts = host_release.alerts(self.cfg, self.db, time.time())
        self.assertEqual([alert["type"] for alert in alerts], ["host_release_failed"])

    def test_no_idle_drained_while_a_turn_or_a_lease_remains(self):
        worker = self.add_agent()
        lease = registry.claim(self.db, worker, "runner", ttl_seconds=300)
        self.assertTrue(registry.begin_turn(self.db, worker, "runner",
                                            lease["lease_epoch"], "active"))
        self.api.host_lifecycle.drain("vm", actor="human:op")
        self.reading(turns=1)
        self.once(now=time.time())
        self.assertEqual(self.states(), ["draining"])
        self.assertEqual(self.control()["release_state"], "draining")
        self.assertFalse(self.control()["claims_open"])
        registry.end_turn(self.db, worker, "runner", lease["lease_epoch"],
                          status="idle")
        registry.release(self.db, worker, "runner", lease["lease_epoch"])
        self.reading(turns=0)
        self.once(now=time.time())
        self.assertEqual(self.states(), ["draining", "idle-drained"])
        self.assertEqual(self.control()["release_state"], "idle-drained")

    def test_idle_drained_failure_keeps_the_previous_state(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        os.environ["HOOK_FAIL"] = "idle-drained"
        self.reading()
        self.once(now=time.time())
        control = self.control()
        self.assertEqual(control["release_state"], "draining")
        self.assertEqual(control["hook_state"], "draining")
        self.assertEqual(control["release_error_state"], "idle-drained")
        self.assertFalse(control["claims_open"])

    def test_async_wait_is_not_a_failure_and_stays_closed(self):
        # #5932: the VM adapter queues `idle-drained` and exits 75 while its
        # operator worker owns the completion. That is a normal wait: no
        # release_error, no acknowledgement, no reopen, no hook replay.
        self.cfg = dataclasses.replace(self.cfg, host_release_retry=3600)
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        self.assertEqual(self.control()["hook_state"], "draining")
        self.reading()
        os.environ["HOOK_WAIT"] = "idle-drained"
        self.once(now=time.time())
        control = self.control()
        self.assertEqual(control["release_state"], "draining")
        self.assertEqual(control["hook_state"], "draining")
        self.assertEqual(control["hook_wait_state"], "idle-drained")
        self.assertIsNotNone(control["hook_wait_ts"])
        self.assertIsNone(control["hook_attempt_state"])
        self.assertIsNone(control["release_error"])
        self.assertFalse(control["claims_open"])
        alerts = host_release.alerts(self.cfg, self.db, time.time())
        self.assertNotIn("host_release_failed",
                         [alert["type"] for alert in alerts])
        # The wait paces the scanner: no second adapter call while it is young.
        self.clear_calls()
        self.once(now=time.time())
        self.assertEqual(self.states(), [])
        self.assertFalse(self.control()["claims_open"])
        # The worker journals the real completion under the same epoch.
        control = self.control()
        self.api.host_lifecycle.finish_transition(
            "vm", control["generation"], "idle-drained",
            release_epoch=control["release_epoch"], actor="vm-adapter",
            detail={"adapter": "test"})
        control = self.control()
        self.assertEqual(control["release_state"], "idle-drained")
        self.assertIsNone(control["hook_wait_state"])
        self.assertIsNotNone(control["released_ts"])

    def test_return_calls_busy_before_any_claim_and_waits_for_a_fresh_reading(self):
        worker = self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.reading()
        self.once(now=time.time())
        self.assertEqual(self.control()["release_state"], "idle-drained")
        self.clear_calls()
        # Work arrives for an agent admitted only there. The busy hook is
        # called; claims stay closed until a *new* reading proves the boot.
        work.add(self.db, title="wake", assignee=worker, app="ameesh")
        self.once(now=time.time() + 1)
        self.assertFalse(self.control()["claims_open"])
        self.assertEqual(self.states(), ["busy"])
        self.assertIsNone(registry.claim(self.db, worker, "runner", ttl_seconds=60))
        self.reading()
        self.once(now=time.time() + 10)
        control = self.control()
        self.assertTrue(control["claims_open"])
        self.assertEqual(control["mode"], "returning")
        self.assertEqual(self.states()[0], "busy")
        self.assertIsNotNone(registry.claim(self.db, worker, "runner", ttl_seconds=60))

    def test_busy_failure_never_reopens_claims(self):
        worker = self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.reading()
        self.once(now=time.time())
        work.add(self.db, title="wake", assignee=worker, app="ameesh")
        os.environ["HOOK_FAIL"] = "busy"
        self.once(now=time.time() + 1)
        control = self.control()
        self.assertEqual(control["mode"], "draining")
        self.assertFalse(control["claims_open"])
        self.assertEqual(control["release_error_state"], "busy")
        self.assertIsNone(registry.claim(self.db, worker, "runner", ttl_seconds=60))

    def test_scheduled_return_opens_claims_only_after_busy_and_fresh_reading(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.reading()
        self.once(now=time.time())
        # `expire_returns` is the existing L232e path for a planned drain.
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host='vm'")
        self.api.host_lifecycle.expire_returns(open_claims=False)
        control = self.control()
        self.assertEqual(control["mode"], "returning")
        self.assertFalse(control["claims_open"])
        self.once(now=time.time() + 1)
        self.assertEqual(self.states()[-1], "busy")
        self.assertFalse(self.control()["claims_open"])
        self.reading()
        self.once(now=time.time() + 10)
        self.assertTrue(self.control()["claims_open"])

    def test_manual_undrain_uses_busy_and_reopens_only_with_a_fresh_reading(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.reading()
        self.once(now=time.time())
        host_lifecycle.undrain(self.cfg, self.db, "vm", actor="human:op")
        control = self.control()
        self.assertEqual(control["mode"], "draining")
        self.assertFalse(control["claims_open"])
        self.assertEqual(self.states()[-1], "busy")
        self.reading()
        host_lifecycle.undrain(self.cfg, self.db, "vm", actor="human:op")
        self.assertTrue(self.control()["claims_open"])
        self.assertEqual(self.control()["mode"], "returning")

    def test_intentional_release_is_not_a_lost_host(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host="vm", now=time.time())
        control = self.control()
        self.reading()
        self.once(now=time.time())
        self.db.execute("UPDATE host_resources SET sampled_at=now()-interval '1 hour' "
                        "WHERE host='vm'")
        changed = self.api.host_lifecycle.detect_losses(
            actor="runner", older_than=180)
        self.assertEqual(changed, [])
        self.assertEqual(self.control()["mode"], "draining")

    def test_overdue_withdrawal_alerts_and_stays_closed(self):
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op")
        self.db.execute("UPDATE host_lifecycle SET requested_at=now()-interval '2 hours' "
                        "WHERE host='vm'")
        alerts = host_release.alerts(self.cfg, self.db, time.time())
        self.assertEqual([alert["type"] for alert in alerts], ["host_release_overdue"])
        self.assertIn("undrain vm", alerts[0]["detail"])

    def test_overdue_ci_drain_waits_for_the_ci_rest(self):
        # #10642: a CI VM halts only after its rest (>= 3600 s), counted from
        # its last busy scan; the native 2100 s bound rang on every drain.
        self.api.host_lifecycle.drain("vm", actor="vm-adapter", automatic=True)
        self.db.execute("UPDATE host_lifecycle SET requested_at=now()-interval '50 minutes' "
                        "WHERE host='vm'")
        now = time.time()
        ci = {"state": "ok", "runners": 1, "online": True, "busy": [],
              "last_busy_ts": now - 3000}
        with mock.patch.object(host_release, "ci_runner_activity",
                               return_value=ci):
            self.assertEqual(host_release.alerts(self.cfg, self.db, now), [])
        # A job picked during the drain restarts the rest.
        ci = dict(ci, last_busy_ts=now - 600)
        self.db.execute("UPDATE host_lifecycle SET requested_at=now()-interval '2 hours' "
                        "WHERE host='vm'")
        with mock.patch.object(host_release, "ci_runner_activity",
                               return_value=ci):
            self.assertEqual(host_release.alerts(self.cfg, self.db, now), [])
        ci = dict(ci, last_busy_ts=now - 4600)
        with mock.patch.object(host_release, "ci_runner_activity",
                               return_value=ci):
            alerts = host_release.alerts(self.cfg, self.db, now)
        self.assertEqual([alert["type"] for alert in alerts], ["host_release_overdue"])
        self.assertIn("(bound 4500s)", alerts[0]["detail"])
        # Unreadable runners: doubt keeps the native bound.
        with mock.patch.object(host_release, "ci_runner_activity",
                               return_value={"state": "unknown", "reason": "stale"}):
            alerts = host_release.alerts(self.cfg, self.db, now)
        self.assertIn("(bound %ds)" % self.cfg.host_release_drain_bound,
                      alerts[0]["detail"])

    def test_overdue_manual_window_names_requester_not_undrain(self):
        # #5866: a manual drain inside its --for is an operator window.
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=12 * 3600)
        self.db.execute("UPDATE host_lifecycle SET requested_at=now()-interval '2 hours' "
                        "WHERE host='vm'")
        alerts = host_release.alerts(self.cfg, self.db, time.time())
        self.assertEqual([alert["type"] for alert in alerts], ["host_release_overdue"])
        detail = alerts[0]["detail"]
        self.assertNotIn("undrain vm", detail)
        self.assertIn("manual drain by human:op until ", detail)
        self.assertIn("do not undrain it", detail)

    def test_overdue_expired_manual_window_or_automatic_drain_advises_undrain(self):
        self.add_agent()
        self.api.host_lifecycle.drain("vm", actor="human:op", duration=12 * 3600)
        self.db.execute("UPDATE host_lifecycle SET requested_at=now()-interval '2 hours' "
                        "WHERE host='vm'")
        later = time.time() + 13 * 3600
        alerts = host_release.alerts(self.cfg, self.db, later)
        self.assertEqual([alert["type"] for alert in alerts], ["host_release_overdue"])
        self.assertIn("undrain vm", alerts[0]["detail"])
        self.db.execute("UPDATE host_lifecycle SET automatic=true WHERE host='vm'")
        alerts = host_release.alerts(self.cfg, self.db, time.time())
        self.assertIn("undrain vm", alerts[0]["detail"])
        self.assertNotIn("manual drain by", alerts[0]["detail"])


class FootprintReleaseTest(unittest.TestCase):
    def test_release_overlays_state_claims_and_declared_runs(self):
        fp = dict(state="idle", capacity="burst", runs=0,
                  runs_source="aucune interface de déclaration", unknown=[])
        control = dict(host="vm", mode="draining", generation=3,
                       release_state="idle-drained", hook_state="draining",
                       claims_open=False, automatic=True, requested_ts=10,
                       released_ts=20, runs_declared=None,
                       runs_source="aucune interface de déclaration: exit 2",
                       runs_checked_ts=21, release_error=None,
                       release_error_state=None, release_error_ts=None)
        out = host_idle.apply_release(fp, control)
        self.assertEqual(out["state"], "idle-drained")
        # runs stay A's measurement, never the adapter's
        self.assertEqual((out["runs"], out["runs_source"]),
                         (0, "aucune interface de déclaration"))
        self.assertFalse(out["release"]["claims_open"])
        self.assertNotIn("runs_unknown", out["release"])
        self.assertIn("release idle-drained", host_idle.line(out))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
