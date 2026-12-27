# SPDX-License-Identifier: AGPL-3.0-only
"""#4885: one staging sequence at a time across paths and hosts.

The elected executor (#4880) holds a shared execution lease; a manual or
synchronous `staging.sh` does not. Both now start through an exclusive write
in the shared `staging.sequence` log. Simulated hosts only.
"""
import time
import tempfile
from pathlib import Path
import types
import unittest
from contextlib import nullcontext
from unittest import mock

from ameesh import staging_watch
from ameesh import storage
from tests import test_1155_staging as fixture
from tests.support import PgTestCase


def row(ident, run, state="running", deadline=None):
    return dict(id=ident, data=dict(run=run, sha="a" * 40, state=state, started=1,
                                    deadline=deadline or time.time() + 600))


class InFlightTest(unittest.TestCase):
    def test_late_run_still_blocks_until_terminal_or_exempt(self):
        now = time.time()
        rows = [row(1, "a"), row(2, "late", deadline=now - 1),
                row(3, "done"), row(4, "done", state="completed")]
        self.assertEqual(list(staging_watch.in_flight(rows)), ["a", "late"])
        self.assertEqual(list(staging_watch.in_flight(rows, exempt={"a", "late"})), [])

    def test_only_later_same_commit_proof_releases_latest_snapshot(self):
        rows = [row(2, "old"), row(4, "live")]
        for proof in ([], [dict(id=1, data=dict(sha="a" * 40))],
                      [dict(id=3, data=dict(sha="b" * 40))]):
            self.assertEqual(list(staging_watch.in_flight(rows, attested=proof)),
                             ["live", "old"])
        proof = [dict(id=3, data=dict(sha="a" * 40))]
        self.assertEqual(list(staging_watch.in_flight(rows, attested=proof)), ["live"])


class BusyReasonTest(unittest.TestCase):
    def test_cli_writes_busy_reason_for_executor(self):
        from ameesh import config, db
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "reason"
            with mock.patch.dict("os.environ", {"STAGING_BUSY_REASON": str(path)}), \
                 mock.patch.object(config, "load"), \
                 mock.patch.object(db, "connect"), \
                 mock.patch.object(staging_watch, "record", side_effect=staging_watch.Busy("host halt in progress: vm")):
                self.assertEqual(staging_watch.main(['{}', '--exclusive']), staging_watch.BUSY)
            self.assertEqual(path.read_text(), "host halt in progress: vm")


class SharedLog:
    """One shared `staging.sequence` log, seen by two launcher hosts.

    The exclusive start reads it with plain SQL in the transaction: the
    storage of a package installed before #4880 has only `events.record`.
    """
    def __init__(self):
        self.rows = []
        self.locks = []
        self.attested = []
        self.halting = []
        self.cfg = object()

    def transaction(self):
        return nullcontext(self)

    def query(self, sql, params=()):
        if "pg_advisory_xact_lock" in sql:
            self.locks.append(params)
            return [{}]
        if "vm_adapter_requests" in sql:
            return [dict(host=host) for host in self.halting
                    if "v.host = any" not in sql or host in params[-1]]
        if params[0] == "staging.attested":
            return self.attested
        self.assertion(sql, params)
        return self.latest_type()

    @staticmethod
    def assertion(sql, params):
        assert "distinct on (object)" in sql and params[0] == staging_watch.EVENT

    def latest_type(self):
        latest = {}
        for r in self.rows:
            latest[r["object"]] = r
        return list(latest.values())

    def record(self, kind, obj, project, data):
        self.rows.append(dict(id=len(self.rows) + 1, object=obj, data=data))
        return len(self.rows)


class ExclusiveRecordTest(unittest.TestCase):
    def setUp(self):
        self.log = SharedLog()
        # pre-#4880 installed storage: no `latest_type` on events
        store = types.SimpleNamespace(events=types.SimpleNamespace(record=self.log.record))
        patch = mock.patch.object(staging_watch.storage, "of", return_value=store)
        patch.start()
        self.addCleanup(patch.stop)
        topo = mock.patch("ameesh.release_cutoff.topology_for", return_value=types.SimpleNamespace(hosts=("ameesh-agents-2",)))
        topo.start()
        self.addCleanup(topo.stop)

    def start(self, run, deadline=None, **kw):
        snapshot = row(0, run, deadline=deadline)["data"]
        return staging_watch.record(self.log, snapshot, exclusive=True, **kw)

    def test_attested_run_without_terminal_snapshot_allows_new_start(self):
        self.start("attested")
        self.log.attested = [dict(id=2, data=dict(sha="a" * 40))]
        self.start("next")
        self.assertEqual([r["data"]["run"] for r in self.log.rows],
                         ["attested", "next"])
        with self.assertRaises(staging_watch.Busy):
            self.start("third")

    def test_live_launcher_past_deadline_refuses_second_host(self):
        # Host A: a manual launcher still alive after its deadline.
        self.start("host-a-run", deadline=time.time() + 1)
        self.log.rows[-1]["data"]["deadline"] = time.time() - 60
        # Host B (manual or elected) is refused before any mutation.
        with self.assertRaises(staging_watch.Busy):
            self.start("host-b-run")
        self.assertEqual(len(self.log.rows), 1)
        self.assertEqual(self.log.locks, [(staging_watch.EVENT,)] * 2)
        # The deadline still alerts the pilot.
        self.assertEqual(len(staging_watch.findings(self.log.rows, now=time.time())), 1)

    def test_proved_stop_supersedes_and_closes_old_run(self):
        self.start("host-a-run")
        self.start("host-b-run", supersede=["host-a-run"])
        states = {r["data"]["run"]: r["data"]["state"] for r in self.log.latest_type()}
        self.assertEqual(states, {"host-a-run": "failed", "host-b-run": "running"})
        # Once B ends, A no longer blocks a third start.
        staging_watch.record(self.log, dict(row(0, "host-b-run", state="completed")["data"]))
        self.start("host-c-run")
        self.assertEqual(staging_watch.findings(self.log.rows, now=time.time()), [])

    def test_shared_run_id_on_two_hosts_is_refused(self):
        # Two manual launchers inherit the same STAGING_RUN_ID (review cx3/qa-01).
        self.start("shared-env-run")
        with self.assertRaises(staging_watch.Busy):
            self.start("shared-env-run")
        # Even naming itself as proved stopped does not reopen the identifier.
        with self.assertRaises(staging_watch.Busy):
            self.start("shared-env-run", supersede=["shared-env-run"])
        self.assertEqual(len(self.log.rows), 1)
        # Its progress updates are not starts.
        staging_watch.record(self.log, dict(row(0, "shared-env-run")["data"]))
        self.assertEqual(len(self.log.rows), 2)

    def test_finished_run_id_is_not_reused(self):
        self.start("old")
        staging_watch.record(self.log, dict(row(0, "old", state="completed")["data"]))
        with self.assertRaises(staging_watch.Busy):
            self.start("old")
        self.start("fresh")

    def test_takeover_with_new_id_after_quiescence(self):
        self.start("stalled")
        self.start("takeover", supersede=["stalled"])
        states = {r["data"]["run"]: r["data"]["state"] for r in self.log.latest_type()}
        self.assertEqual(states, {"stalled": "failed", "takeover": "running"})

    def test_a_sent_halt_refuses_the_start_before_any_write(self):
        # #9921: the OS may already be going down under the release.
        self.log.halting = ["ameesh-agents-2"]
        with self.assertRaisesRegex(staging_watch.Busy, "host halt in progress"):
            self.start("mine")
        self.assertEqual(self.log.rows, [])

    def test_ci_halt_does_not_block_staging(self):
        self.log.halting = ["ameesh-ci-2"]
        self.start("mine")
        self.assertEqual(len(self.log.rows), 1)

    def test_missing_topology_preserves_halt_guard(self):
        self.log.halting = ["ci-host"]
        with mock.patch("ameesh.release_cutoff.topology_for",
                        return_value=types.SimpleNamespace(hosts=())):
            with self.assertRaisesRegex(staging_watch.Busy, "ci-host"):
                self.start("mine")
        self.assertEqual(self.log.rows, [])

    def test_halt_guard_works_when_module_is_run_from_stdin(self):
        import subprocess
        import sys
        source = Path(staging_watch.__file__).read_text()
        source = source.replace('    raise SystemExit(main())', '    pass')
        source += "\nclass Tx:\n    def query(self, *args): return []\nassert _halting_hosts(Tx()) == []\n"
        result = subprocess.run([sys.executable, '-'], input=source, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_durable_halt_does_not_refuse_the_start(self):
        # Up to `poweroff intent` the adapter re-reads the log under the same
        # lock before the effect; staging wins and the halt waits for a later
        # tick.
        self.start("mine")
        self.assertEqual([r["data"]["run"] for r in self.log.rows], ["mine"])

    def test_truncated_history_is_refused_as_busy(self):
        self.log.rows = [dict(id=i, object="staging-run:%d" % i, data=row(0, str(i), state="completed")["data"])
                         for i in range(staging_watch.LIMIT)]
        with self.assertRaises(staging_watch.Busy):
            self.start("mine")

    def test_cli_exits_busy_without_writing(self):
        self.start("manual")
        import json
        with mock.patch("ameesh.config.load"), \
             mock.patch("ameesh.db.connect", return_value=mock.Mock(
                 transaction=self.log.transaction)):
            code = staging_watch.main([json.dumps(row(0, "mine")["data"]), "--exclusive"])
        self.assertEqual(code, staging_watch.BUSY)
        self.assertEqual(len(self.log.rows), 1)


class AttestedStartPgTest(PgTestCase):
    """A terminal attestation releases the exclusive start in real SQL."""
    def test_attestation_releases_only_the_prior_sequence(self):
        def snap(run):
            return dict(row(0, run)["data"])
        staging_watch.record(self.db, snap("first"), exclusive=True)
        storage.of(self.db).events.record(
            "staging.attested", "staging:" + "a" * 40, None, dict(sha="a" * 40))
        staging_watch.record(self.db, snap("second"), exclusive=True)
        with self.assertRaises(staging_watch.Busy):
            staging_watch.record(self.db, snap("third"), exclusive=True)


class ExclusiveStartPgTest(PgTestCase):
    """The plain-SQL exclusive start against a migrated schema."""
    def test_late_run_blocks_then_proved_stop_supersedes(self):
        def snap(run):
            # deadline long past: a late run must still block
            return dict(run=run, sha="a" * 40, state="running", started=1,
                        deadline=2, notify="pilot", hosts={})
        staging_watch.record(self.db, snap("host-a"), exclusive=True)
        with self.assertRaises(staging_watch.Busy):
            staging_watch.record(self.db, snap("host-b"), exclusive=True)
        staging_watch.record(self.db, snap("host-b"), exclusive=True, supersede=["host-a"])
        latest = {r["data"]["run"]: r["data"]["state"] for r in
                  storage.of(self.db).events.latest_type(staging_watch.EVENT, 1, 10)}
        self.assertEqual(latest, {"host-a": "failed", "host-b": "running"})


class HaltingStartPgTest(PgTestCase):
    """#9921: the durable stop journal, not a stale event read."""
    def setUp(self):
        super().setUp()
        topology = mock.patch("ameesh.release_cutoff.topology_for",
                              return_value=types.SimpleNamespace(hosts=("vm",)))
        topology.start()
        self.addCleanup(topology.stop)
        self.db.execute("DELETE FROM vm_adapter_requests")
        self.db.execute("DELETE FROM host_lifecycle")
        # Events are append-only: close any sequence an earlier test left
        # running instead of deleting the shared log.
        for row in storage.of(self.db).events.latest_type(
                staging_watch.EVENT, 1, 100):
            data = row.get("data") or {}
            if data.get("state") == "running":
                staging_watch.record(self.db, dict(data, state="completed"))
        self.db.execute(
            "INSERT INTO host_lifecycle(host,mode,actor,claims_open) "
            "VALUES ('vm','draining','tester',false)")
        self.db.execute(
            "INSERT INTO vm_adapter_requests(host,generation,release_epoch,state,result) "
            "VALUES ('vm',1,1,'idle-drained','halt sent')")

    def start(self, run):
        snapshot = dict(run=run, sha="a" * 40, state="running", started=1,
                        deadline=2, hosts={})
        staging_watch.record(self.db, snapshot, exclusive=True)

    def test_a_sent_halt_refuses_the_start(self):
        with self.assertRaisesRegex(staging_watch.Busy, "host halt in progress: vm"):
            self.start("halt-sent")

    def test_a_halt_intent_refuses_the_start(self):
        # A crash after `halt_argv` and before its `halt sent` commit leaves
        # `halt intent` as the latest durable marker: the command may have run.
        self.db.execute("UPDATE vm_adapter_requests SET result='halt intent'")
        with self.assertRaisesRegex(staging_watch.Busy, "host halt in progress: vm"):
            self.start("halt-intent")

    def test_a_poweroff_intent_still_lets_the_start_win(self):
        # Before `halt intent` the adapter re-reads the log under the same
        # lock before the command: staging wins and the halt waits.
        self.db.execute("UPDATE vm_adapter_requests SET result='poweroff intent'")
        self.start("poweroff-intent")

    def test_a_superseded_halt_request_still_refuses_the_start(self):
        # #9921: a return obsoletes the stop request while the OS halt may
        # still be in flight; the reservation is the durable marker, not the
        # pending status.
        self.db.execute(
            "UPDATE vm_adapter_requests SET status='obsolete',result=%s",
            (staging_watch.HALT_SUPERSEDED,))
        with self.assertRaisesRegex(staging_watch.Busy, "host halt in progress: vm"):
            self.start("halt-superseded")

    def test_an_obsolete_request_without_a_halt_marker_does_not_block(self):
        # The obsolete status alone is not a reservation: only a marker after
        # which the halt command may run keeps the host.
        self.db.execute(
            "UPDATE vm_adapter_requests SET status='obsolete',"
            "result='superseded before the worker read it'")
        self.start("plain-obsolete")

    def test_the_reservation_lifts_when_the_host_is_proved_back(self):
        # The same generation/epoch leaves the closed wave: a completed return
        # proves the host back, so the stale marker no longer blocks a start.
        self.db.execute(
            "UPDATE vm_adapter_requests SET status='obsolete',result=%s",
            (staging_watch.HALT_SUPERSEDED,))
        self.db.execute("UPDATE host_lifecycle SET mode='available' WHERE host='vm'")
        self.start("halt-superseded-resume")


class InheritedRunIdTest(unittest.TestCase):
    def test_synchronous_release_never_reuses_an_inherited_run_id(self):
        from ameesh import release_cutoff
        with mock.patch.dict("os.environ", STAGING_RUN_ID="fixed", STAGING_PREVIOUS_RUN="old"):
            env = release_cutoff._staging_env(60)
        self.assertNotIn("STAGING_RUN_ID", env)
        self.assertEqual(env["STAGING_PREVIOUS_RUN"], "old")
        self.assertEqual(env["STAGING_TIMEOUT_S"], "60")
        # #5450: the release names the fresh run it monitors; the inherited
        # one never survives.
        with mock.patch.dict("os.environ", STAGING_RUN_ID="fixed"):
            env = release_cutoff._staging_env(60, run="fresh-run")
        self.assertEqual(env["STAGING_RUN_ID"], "fresh-run")


class StagingScriptExclusiveTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.StagingTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        (self.fixture.state / 'scenario').write_text('suivi-occupe\n')

    def test_busy_shared_start_exits_75_before_any_host_operation(self):
        proc = self.fixture.run_staging()
        self.assertEqual(proc.returncode, 75, proc.stderr)
        self.assertIn('staging deja en cours', proc.stderr)
        calls = (self.fixture.state / 'calls.log').read_text()
        self.assertNotIn('action=installer', calls)
        self.assertNotIn('action=migrer', calls)

    def test_proved_previous_run_is_superseded(self):
        env = dict(self.fixture.env, STAGING_PREVIOUS_RUN='old-run')
        proc = self.fixture.run_staging(env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = (self.fixture.state / 'suivi-args.log').read_text().splitlines()
        self.assertEqual(args[0], '--exclusive --supersede old-run')


if __name__ == "__main__":
    unittest.main()
