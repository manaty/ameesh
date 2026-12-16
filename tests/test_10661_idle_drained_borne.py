# SPDX-License-Identifier: AGPL-3.0-only
"""#10661: an idle-drained request is processed, superseded or bounded.

AG1 (generation 26, epoch 32), 15/12 23:53Z -> 16/12 05:25Z: the idle-drained
request stayed pending 5 h 30. The worker alternated between `on hysteresis`
(the previous agent wake had stored a 10 876 s delay, inflated by staging
waits before `healthy`; `2 x delay` = 6 h 02) and a staging refusal
(`host no longer idle: staging in progress (...)`) that escaped the tick on
rollback. A later busy of the same generation (04:59Z, done 05:24Z,
`healthy and reconciled`) never settled the stop row.
"""
from __future__ import annotations

import contextlib
import io
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from tests import test_6074_vm_adapter_halt as halt
from tests.test_5925_vm_adapter import policy
from ameesh import config, host_cli, host_release, staging_watch, vm_adapter as vm

SHA = "a" * 40


def staging_snapshot(state, hosts, *, run="release-hourly", sha=SHA):
    return {"run": run, "sha": sha, "state": state,
            "started": time.time() - 60, "deadline": time.time() + 600,
            "hosts": hosts}


class IdleDrainedBoundTest(halt.HaltTest):
    def tick_with(self, evidence):
        with mock.patch('ameesh.vm_adapter.storage.of', return_value=self.store):
            return vm.tick_host(self.cfg, self.db, policy(), 'burst', self.provider,
                                probe=self.probe, evidence=evidence)

    def test_newer_busy_of_the_same_generation_supersedes_the_pending_stop(self):
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '10 minutes'")
        control = self.q.control('burst')
        self.assertEqual(self.q.request('burst', control['generation'],
                                        control['release_epoch'], 'busy'), 'pending')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertIn('newer busy supersedes stop', row['result'])

    def test_a_halt_intent_in_flight_keeps_its_marker_until_the_return_settles_it(self):
        from ameesh import staging_watch
        self.q.finish(self.stop(), 'pending', vm.HALT_INTENT)
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '10 minutes'")
        control = self.q.control('burst')
        self.q.request('burst', control['generation'], control['release_epoch'], 'busy')
        self.assertEqual(self.stop()['result'], vm.HALT_INTENT)
        # Once the gate reopens, the superseded halt keeps its reservation.
        self.db.execute("UPDATE host_lifecycle SET mode='available',claims_open=true "
                        "WHERE host='burst'")
        vm.settle_obsolete(self.db, 'burst')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertEqual(row['result'], staging_watch.HALT_SUPERSEDED)

    def test_a_pending_stop_past_its_bound_is_obsolete_and_returns_the_host(self):
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '6 hours'")
        self.assertEqual(self.tick(), 'idle drain bound exceeded; return requested')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertEqual(row['result'], 'idle drain bound exceeded')
        control = self.q.control('burst')
        self.assertIsNotNone(control['return_requested_ts'])
        busy = [r for r in self.q.pending_all('burst') if r['state'] == 'busy']
        self.assertEqual(len(busy), 1)

    def test_a_repeated_staging_refusal_is_journaled_with_its_cause(self):
        refusal = 'host no longer idle: staging in progress (run-1, aaaaaaaaaaaa)'
        evidence = mock.Mock(side_effect=vm.Refused(refusal))
        for _ in range(2):
            self.assertEqual(self.tick_with(evidence), refusal)
            row = self.stop()
            self.assertEqual(row['status'], 'pending')
            self.assertEqual(row['result'], refusal)
        # Recovery clears the marker and lets the stop proceed.
        self.assertEqual(self.tick(), 'stop prepared')
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)

    def test_staging_refusal_does_not_overwrite_a_durable_stop_intent(self):
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        refusal = 'host no longer idle: staging in progress (run-1, aaaaaaaaaaaa)'
        evidence = mock.Mock(side_effect=vm.Refused(refusal))
        self.assertEqual(self.tick_with(evidence), refusal)
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)

    def test_a_prepared_stop_expires_after_repeated_staging_refusals(self):
        # B de revue #10661 : STOP_PREPARED n'a pas encore d'effet cloud (« poweroff
        # intent » seul) ; la borne doit aussi l'expirer, pas seulement les
        # requêtes sans marqueur, sinon des refus staging répétés le laissent
        # pending pour toujours. Les marqueurs de halt déjà lancé restent, eux,
        # couverts par leurs échéances propres (HALT_MAY_RUN).
        self.q.finish(self.stop(), 'pending', vm.STOP_PREPARED)
        refusal = 'host no longer idle: staging in progress (run-1, aaaaaaaaaaaa)'
        evidence = mock.Mock(side_effect=vm.Refused(refusal))
        self.assertEqual(self.tick_with(evidence), refusal)
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '6 hours'")
        self.assertEqual(self.tick_with(evidence), 'idle drain bound exceeded; return requested')
        row = self.stop()
        self.assertEqual(row['status'], 'obsolete')
        self.assertEqual(row['result'], 'idle drain bound exceeded')
        self.assertIsNotNone(self.q.control('burst')['return_requested_ts'])

    def test_an_unmarked_inflated_agent_wake_delay_no_longer_blocks_the_stop(self):
        # #10475/#10522 applied to agent targets: the old value was measured up
        # to `healthy`; without `wake_measured_for` it falls back to the
        # enrolled delay (900 s) and the 1 h rest hysteresis passes.
        self.db.execute("UPDATE vm_adapter_observations SET wake_delay_s=10876.97, "
                        "wake_measured_for=NULL WHERE host='burst'")
        self.assertEqual(self.tick(), 'stop prepared')

    def test_a_rest_reset_after_the_request_does_not_rearm_hysteresis(self):
        # Direction (1) of mesh-design #258465: a staging sequence (or status
        # probe) resets the host reading without new agent work; the
        # hysteresis of an already requested idle-drained host runs from the
        # request creation, not from the staging end. 3700 s: past quiet_s
        # (3600 s) since the request, inside idle_drain_bound (4500 s).
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '3700 seconds'")
        evidence = lambda *a, **k: {'idle_since': k['now'] - 60}
        self.assertEqual(self.tick_with(evidence), 'stop prepared')
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)

    def test_hourly_release_stagings_do_not_block_a_deferred_drained_host(self):
        # Directions (1)+(2): the active staging sequence reports the drained
        # host absent/reporté (its stop request is pending and deferred),
        # while the rest reading was re-armed by the previous release. The
        # stop still happens within the hysteresis bound.
        run = "release-hourly"
        hosts = {'burst': {'stage': 'absent', 'verdict': 'reporte'}}
        staging_watch.record(self.db, staging_snapshot('running', hosts, run=run),
                             exclusive=True)
        self.addCleanup(staging_watch.record, self.db,
                        staging_snapshot('completed', hosts, run=run))
        self.db.execute("UPDATE vm_adapter_requests SET created_at="
                        "clock_timestamp()-interval '3700 seconds'")
        evidence = lambda *a, **k: {'idle_since': k['now'] - 60}
        self.assertEqual(self.tick_with(evidence), 'stop prepared')
        self.assertEqual(self.stop()['result'], vm.STOP_PREPARED)

    def test_a_host_the_staging_still_updates_still_holds_the_stop(self):
        # Direction (2) only defers a host the sequence reported absent. A
        # host the sequence is updating (or did not list yet) keeps the
        # #9921 hold.
        for hosts, run in (({'burst': {'stage': 'installer', 'verdict': 'en-cours'}},
                            "release-updating"),
                           ({}, "release-unlisted")):
            staging_watch.record(self.db, staging_snapshot('running', hosts, run=run),
                                 exclusive=True)
            self.addCleanup(staging_watch.record, self.db,
                            staging_snapshot('completed', hosts, run=run))
            with self.subTest(hosts=hosts):
                self.assertIn('staging in progress',
                              self.tick_with(lambda *a, **k: {'idle_since': k['now'] - 7200}))
            staging_watch.record(self.db, staging_snapshot('completed', hosts, run=run))


class StagingDeferralTest(unittest.TestCase):
    """#10661: a deferred host is no longer held by the #9921 staging guard."""

    ACTIVE = {"state": "active", "run": "run-1", "sha": SHA,
              "hosts": {"burst": {"stage": "absent", "verdict": "reporte"}}}

    def test_deferred_hosts_reads_only_absent_reportes_from_an_active_run(self):
        self.assertEqual(staging_watch.deferred_hosts(self.ACTIVE), {"burst"})
        self.assertEqual(staging_watch.deferred_hosts(
            {"state": "unknown", "reason": "db down",
             "hosts": self.ACTIVE["hosts"]}), frozenset())
        self.assertEqual(staging_watch.deferred_hosts(
            {"state": "active", "run": "r", "sha": SHA,
             "hosts": {"burst": {"stage": "installer", "verdict": "en-cours"}}}),
            frozenset())
        self.assertEqual(staging_watch.deferred_hosts(
            {"state": "active", "run": "r", "sha": SHA}), frozenset())

    def test_refusal_text_exempts_only_the_named_deferred_host(self):
        self.assertIn("staging in progress", staging_watch.refusal_text(self.ACTIVE))
        self.assertIn("staging in progress",
                      staging_watch.refusal_text(self.ACTIVE, host="other"))
        self.assertIsNone(staging_watch.refusal_text(self.ACTIVE, host="burst"))
        unknown = {"state": "unknown", "reason": "db down"}
        self.assertIn("staging state unreadable",
                      staging_watch.refusal_text(unknown, host="burst"))

    def test_hold_guard_forwards_the_host_under_the_lock(self):
        with mock.patch.object(staging_watch, "hold_lock") as lock, \
                mock.patch.object(staging_watch, "active_run",
                                  return_value=self.ACTIVE) as active:
            self.assertIsNone(staging_watch.hold_guard(object(), host="burst"))
        lock.assert_called_once()
        active.assert_called_once()
        with mock.patch.object(staging_watch, "hold_lock"), \
                mock.patch.object(staging_watch, "active_run",
                                  return_value=self.ACTIVE):
            self.assertIn("staging in progress",
                          staging_watch.hold_guard(object(), host="other"))

    def test_release_blocker_exempts_a_deferred_host_only(self):
        cfg = config.Config(resource_interval=60, host_release_settle=1,
                            host_release_drain_bound=3600)
        control = {"host": "burst", "requested_ts": 1000}
        reading = {"sampled_ts": 1010, "turns_in_progress": 0}
        footprint = dict(state="idle", capacity="burst", baseline_guard=False,
                         unknown=[], runs=0, runs_source="host measure")

        def blocker(staging):
            return host_release.release_blocker(
                control, [], reading, footprint=footprint, cfg=cfg,
                now=1030, staging=staging)

        self.assertIsNone(blocker(self.ACTIVE))
        self.assertIn("staging in progress", blocker(
            {"state": "active", "run": "run-1", "sha": SHA,
             "hosts": {"burst": {"stage": "installer", "verdict": "en-cours"}}}))
        self.assertIn("staging state unreadable", blocker(
            {"state": "unknown", "reason": "db down",
             "hosts": self.ACTIVE["hosts"]}))


class StagingOffPendingTest(unittest.TestCase):
    """#10661: the staging CLI accepts a pending stop request, alerts don't."""

    @staticmethod
    def canon(capacity="burst"):
        return NS(hosts=[NS(title="ag2", fiche=NS(data={"capacity": capacity}))])

    @staticmethod
    def control(**extra):
        row = dict(host="ag2", mode="draining", release_state="idle-drained",
                   claims_open=False, generation=4, release_epoch=2)
        row.update(extra)
        return row

    def reason(self, *, status="pending", include_pending=False, **extra):
        store = NS(host_lifecycle=NS(get=lambda host: self.control(**extra)))
        queue = mock.Mock()
        queue.status.return_value = status
        queue.powering.return_value = extra.get("powering", False)
        queue.stopped_since_done.return_value = None
        with mock.patch.object(host_release.storage, "of", return_value=store), \
                mock.patch("ameesh.storage.postgres.vm_adapter.Queue",
                           return_value=queue):
            return host_release.staging_off_reason(
                None, object(), "ag2", canons=[self.canon()],
                include_pending=include_pending)

    def test_pending_is_accepted_only_by_the_staging_path(self):
        self.assertIsNone(self.reason(status="pending"))
        reason = self.reason(status="pending", include_pending=True)
        self.assertIsNotNone(reason)
        self.assertTrue(reason.startswith(host_release.STAGING_OFF_MARKER))
        self.assertIn("stop request pending", reason)
        self.assertIn("generation 4", reason)
        self.assertIn("release epoch 2", reason)
        self.assertIn("claims closed", reason)

    def test_doubt_stays_refused_with_include_pending(self):
        for status in ("obsolete", None):
            self.assertIsNone(self.reason(status=status, include_pending=True))
        for extra in (dict(powering=True), dict(return_requested_ts=1.0),
                      dict(claims_open=True), dict(mode="lost"),
                      dict(release_state="draining")):
            with self.subTest(extra=extra):
                self.assertIsNone(self.reason(status="pending",
                                              include_pending=True, **extra))

    def test_cmd_staging_off_only_asks_for_pending_with_the_flag(self):
        marker = host_release.STAGING_OFF_MARKER + ": stop request pending"
        for flag, expected in ((None, False), (False, False), (True, True)):
            args = NS(host="ag2")
            if flag is not None:
                args.include_pending = flag
            with mock.patch("ameesh.host_cli.canon_mod.load_configured", return_value=[]), \
                    mock.patch("ameesh.host_release.staging_off_reason",
                               return_value=marker) as predicate, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                code = host_cli.cmd_staging_off(config.Config(), object(), args)
            with self.subTest(flag=flag):
                self.assertEqual(code, 0)
                self.assertIn(marker, out.getvalue())
                self.assertIs(predicate.call_args.kwargs.get("include_pending"), expected)

    def test_the_cli_parser_accepts_the_pending_flag_for_the_initial_report(self):
        parser = host_cli._parser()
        self.assertTrue(parser.parse_args(
            ["host", "staging-off", "ag2", "--pending"]).include_pending)
        self.assertTrue(parser.parse_args(
            ["host", "staging-off", "--pending", "ag2"]).include_pending)
        self.assertFalse(parser.parse_args(
            ["host", "staging-off", "ag2"]).include_pending)


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (IdleDrainedBoundTest, StagingDeferralTest, StagingOffPendingTest):
        names = sorted(n for n in vars(case) if n.startswith('test_'))
        suite.addTests(case(n) for n in names)
    return suite


if __name__ == '__main__':
    unittest.main()
