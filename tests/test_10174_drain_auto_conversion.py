# SPDX-License-Identifier: AGPL-3.0-only
"""#10174: un drain manuel --for reprend une vidange automatique sans réveiller.

AG1, 10/12 02:22:19Z : `ameesh host drain ameesh-agents-1 --for 3h` sur un
hôte burst déjà idle-drained en automatique. Le stockage rendait la ligne
inchangée (idempotence) : `automatic` restait vrai, sans échéance, et le CLI
appelait ensuite `enter_draining`, qui voyait `hook_state=idle-drained` et
émettait `busy` — l'adaptateur a rallumé la VM.

Le comportement attendu :
* la vidange manuelle convertit le contrôle : `automatic=false`, `return_at`
  posée à maintenant + durée, acteur de la commande (pas le runner qui avait
  posé le retrait automatique), même génération et même état acquitté ;
* aucun hook `busy`, donc aucune demande de réveil : l'hôte déjà libéré reste
  libéré ;
* à l'échéance, le chemin `--for` habituel reprend (retour, `busy`, lectures).
* inchangés : un drain sur un hôte disponible/busy, et un drain sur une
  vidange manuelle déjà posée (idempotent).
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import sys
import tempfile
import textwrap
import time
from pathlib import Path

from unittest import mock

from ameesh import db as db_mod, host_lifecycle, host_release, registry, storage, work
from ameesh.storage.postgres.vm_adapter import Queue
from .support import PgTestCase, REPO, scaled


HOST = "vm"


class DrainConversionTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_lifecycle, host_release_locks, "
                        "host_resources, host_holds, vm_adapter_requests CASCADE")
        # The singleton CI lease outlives the truncated control rows.
        self.db.execute(
            "UPDATE ci_vm_transition_lease SET host=NULL, epoch=0, "
            "expires_at=NULL, phase='idle', resume_epoch=NULL, "
            "proof_after=NULL, return_requested=false, "
            "return_requested_ci=false, return_requested_host_at=NULL, "
            "updated_at=clock_timestamp() WHERE singleton")
        self.api = storage.of(self.db)
        self.tmpdir = tempfile.mkdtemp(dir=self.tmp)
        self.log = os.path.join(self.tmpdir, "hook.log")
        self.script = os.path.join(self.tmpdir, "hook.py")
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent("""\
                import os, sys
                state, host = sys.argv[1], sys.argv[2]
                with open(os.environ["HOOK_LOG"], "a", encoding="utf-8") as fh:
                    fh.write("%s %s\\n" % (state, host))
                """))
        self._old = os.environ.get("HOOK_LOG")
        os.environ["HOOK_LOG"] = self.log
        self.addCleanup(self._restore_env)
        self._runs = mock.patch.object(
            host_release, "runs_evidence", return_value=(True, 0, "host measure"))
        self._runs.start()
        self.addCleanup(self._runs.stop)
        self.cfg = dataclasses.replace(
            self.cfg, host=HOST, resource_interval=60, idle_after_s=60,
            host_release_settle=0, host_release_drain_bound=3600,
            host_release_retry=1, host_release_interval=0,
            lifecycle_hook_timeout=scaled(5),
            lifecycle_hooks={HOST: "%s %s" % (sys.executable, self.script)})

    def _restore_env(self):
        if self._old is None:
            os.environ.pop("HOOK_LOG", None)
        else:
            os.environ["HOOK_LOG"] = self._old

    # -- fixtures ---------------------------------------------------------
    def add_agent(self, name="worker"):
        registry.upsert(self.db, name, harness="deepseek", host=HOST,
                        cwd="/work/" + name, mode="execute")
        self.db.execute(
            "UPDATE agent_registry SET status='idle', status_since=now()-interval '1 hour', "
            "admitted_hosts=string_to_array(%s, ',') WHERE name=%s",
            (HOST, name))

    def reading(self, *, ts=None, turns=0):
        row = self.api.hosts.record({
            "host": HOST, "turns_in_progress": turns, "cpu_count": 8,
            "mem_total_bytes": 16 * 1024 ** 3, "mem_available_bytes": 12 * 1024 ** 3,
            "app_cpu": 0.1, "load1": 0.1,
            "cgroup": {"container": False, "limits_readable": True}})
        if ts is not None:
            self.db.execute("UPDATE host_resources SET sampled_at=to_timestamp(%s) "
                            "WHERE id=%s", (float(ts), row["id"]))
            row["sampled_ts"] = float(ts)
        return row

    def quiet_history(self, *, now=None, idle=120):
        now = time.time() if now is None else float(now)
        for offset in (idle, idle / 2.0, 0):
            self.reading(ts=now - offset)

    def states(self):
        try:
            with open(self.log, encoding="utf-8") as fh:
                return [line.split()[0] for line in fh if line.strip()]
        except FileNotFoundError:
            return []

    def clear_calls(self):
        open(self.log, "w", encoding="utf-8").close()

    def once(self, *, local_host=None, now=None):
        return host_release.once(self.cfg, self.db, local_host=local_host,
                                 actor="runner-test", now=now)

    def control(self):
        return self.api.host_lifecycle.get(HOST)

    def event_mark(self):
        return self.db.query(
            "SELECT coalesce(max(id), 0) AS id FROM ameesh_events")[0]["id"]

    def converted_events(self, mark):
        return self.db.query(
            "SELECT data FROM ameesh_events WHERE id > %s "
            "AND type='host.drain_converted' ORDER BY id", (mark,))

    def ci_lease_return_requested(self):
        return self.db.query(
            "SELECT return_requested FROM ci_vm_transition_lease "
            "WHERE singleton")[0]["return_requested"]

    def ci_lease(self):
        return self.db.query(
            "SELECT epoch, return_requested, return_requested_ci, "
            "return_requested_host_at FROM ci_vm_transition_lease "
            "WHERE singleton")[0]

    def hold_transition(self):
        """Another adapter call holds the transition slot: `busy` stays due."""
        self.db.execute(
            "UPDATE host_lifecycle SET hook_attempt_at=clock_timestamp(), "
            "hook_attempt_state='busy', hook_attempt_generation=generation, "
            "hook_attempt_epoch=release_epoch WHERE host=%s", (HOST,))

    def release_transition(self):
        self.db.execute(
            "UPDATE host_lifecycle SET "
            "hook_attempt_at=clock_timestamp()-interval '1 hour' "
            "WHERE host=%s", (HOST,))

    def persist_automatic_intent(self):
        """The scanner persisted a return (CI queue waiting) before conversion.

        The transition slot is still held by another adapter call, so `busy`
        remains pending and the intent is what the next pass would read.
        """
        self.db.execute(
            "UPDATE ci_vm_transition_lease SET host=%s, epoch=1, "
            "expires_at=clock_timestamp()+interval '1 hour', phase='halted', "
            "return_requested=false, updated_at=clock_timestamp() "
            "WHERE singleton", (HOST,))
        self.hold_transition()
        with mock.patch.object(host_release, "ci_wake_evidence",
                               return_value={"state": "waiting"}):
            self.once(now=time.time())
        control = self.control()
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertTrue(control["return_requested_automatic"])
        self.assertTrue(self.ci_lease_return_requested())
        self.assertEqual(self.states(), [])

    def auto_drain_to_released(self):
        """The exact AG1 state: automatic, acknowledged, idle-drained."""
        self.add_agent()
        self.quiet_history()
        self.once(local_host=HOST, now=time.time())
        self.assertEqual(self.control()["mode"], "draining")
        self.assertTrue(self.control()["automatic"])
        self.reading()
        self.once(now=time.time())
        control = self.control()
        self.assertEqual((control["release_state"], control["hook_state"]),
                         ("idle-drained", "idle-drained"))
        self.assertFalse(control["claims_open"])
        self.clear_calls()
        return control

    def run_cli(self, argv):
        real_connect = db_mod.connect

        def connect(_cfg):
            return real_connect(self.cfg)

        with mock.patch.object(host_lifecycle.config, "load", return_value=self.cfg), \
                mock.patch.object(host_lifecycle.db_mod, "connect",
                                  side_effect=connect):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = host_lifecycle.main(argv)
        return code, out.getvalue()

    # -- the regression ---------------------------------------------------
    def test_manual_for_converts_a_released_automatic_drain_without_busy(self):
        old = self.auto_drain_to_released()
        before = time.time()
        mark = self.event_mark()
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        control = self.control()
        self.assertEqual(control["mode"], "draining")
        self.assertFalse(control["automatic"])
        self.assertEqual(control["actor"], "human:bureau")
        # Same withdrawal: same generation, same acknowledged release state.
        self.assertEqual(control["generation"], old["generation"])
        self.assertEqual((control["release_state"], control["hook_state"]),
                         ("idle-drained", "idle-drained"))
        self.assertFalse(control["claims_open"])
        self.assertGreater(control["return_ts"], before + 3 * 3600 - 60)
        self.assertLessEqual(control["return_ts"], before + 3 * 3600 + 60)
        # A released host moves its release epoch: a `busy` a scanner may have
        # decided on the automatic row is fenced.
        self.assertEqual(control["release_epoch"], old["release_epoch"] + 1)
        # No hook at all: in particular no `busy`, so no wake request.
        self.assertEqual(self.states(), [])
        self.assertEqual(
            [item for item in self.api.host_lifecycle.transition_journal(HOST)
             if item["state"] == "busy"], [])
        self.assertEqual(
            self.db.query("SELECT state FROM vm_adapter_requests "
                          "WHERE host=%s AND status='pending'", (HOST,)), [])
        # The decision is journaled with the command's actor.
        event = self.converted_events(mark)[0]["data"]
        self.assertEqual(event["actor"], "human:bureau")
        self.assertEqual(event["previous_actor"], old["actor"])
        self.assertEqual(event["generation"], old["generation"])
        self.assertEqual(event["duration_s"], 3 * 3600)

    def test_the_announced_return_still_takes_the_usual_return_path(self):
        self.auto_drain_to_released()
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.states(), [])
        # The window falls due: the existing L232e planned return applies.
        self.db.execute("UPDATE host_lifecycle SET return_at=now()-interval '1 second' "
                        "WHERE host=%s", (HOST,))
        self.api.host_lifecycle.expire_returns(open_claims=False)
        control = self.control()
        self.assertEqual(control["mode"], "returning")
        self.assertFalse(control["claims_open"])
        self.once(now=time.time() + 1)
        self.assertEqual(self.states(), ["busy"])
        self.assertFalse(self.control()["claims_open"])
        self.reading()
        self.once(now=time.time() + 10)
        self.assertTrue(self.control()["claims_open"])

    def test_manual_drain_on_an_open_host_keeps_the_usual_order(self):
        self.add_agent()
        self.quiet_history()
        before = time.time()
        mark = self.event_mark()
        result = host_lifecycle.drain(
            self.cfg, self.db, HOST, duration=3 * 3600, actor="human:op")
        self.assertEqual(result["mode"], "draining")
        self.assertFalse(result["automatic"])
        self.assertEqual(result["actor"], "human:op")
        self.assertGreater(result["return_ts"], before + 3 * 3600 - 60)
        host_lifecycle.enter_draining(self.cfg, self.db, HOST, actor="human:op")
        self.assertEqual(self.states(), ["draining"])
        self.assertEqual(self.converted_events(mark), [])

    def test_manual_drain_on_a_manual_withdrawal_stays_idempotent(self):
        self.add_agent()
        self.quiet_history()
        mark = self.event_mark()
        first = host_lifecycle.drain(
            self.cfg, self.db, HOST, duration=3600, actor="human:first")
        second = host_lifecycle.drain(
            self.cfg, self.db, HOST, duration=7200, actor="human:second")
        self.assertEqual(second["generation"], first["generation"])
        self.assertEqual(second["actor"], "human:first")
        self.assertEqual(second["return_ts"], first["return_ts"])
        self.assertFalse(second["automatic"])
        self.assertEqual(self.converted_events(mark), [])

    def test_conversion_also_applies_while_the_automatic_drain_is_still_up(self):
        self.add_agent()
        self.quiet_history()
        self.once(local_host=HOST, now=time.time())
        old = self.control()
        self.assertEqual(old["hook_state"], "draining")
        self.assertFalse(old["claims_open"])
        self.clear_calls()
        before = time.time()
        result = host_lifecycle.drain(
            self.cfg, self.db, HOST, duration=3 * 3600, actor="human:op")
        self.assertFalse(result["automatic"])
        self.assertEqual(result["actor"], "human:op")
        self.assertGreater(result["return_ts"], before + 3 * 3600 - 60)
        # Still up: the epoch is not moved, so an in-flight `idle-drained`
        # can still acknowledge and stop the host.
        self.assertEqual(result["release_epoch"], old["release_epoch"])
        host_lifecycle.enter_draining(self.cfg, self.db, HOST, actor="human:op")
        # `draining` was acknowledged for this generation: no replay, no busy.
        self.assertEqual(self.states(), [])

    def test_a_forced_short_conversion_keeps_the_forced_trace(self):
        self.auto_drain_to_released()
        mark = self.event_mark()
        result = host_lifecycle.drain(
            self.cfg, self.db, HOST, duration=1800, actor="human:op",
            force_short_reason="incident")
        self.assertFalse(result["automatic"])
        event = self.db.query(
            "SELECT data FROM ameesh_events WHERE id > %s "
            "AND type='host.drain_short_forced' ORDER BY id", (mark,))[0]["data"]
        self.assertEqual((event["actor"], event["reason"]), ("human:op", "incident"))
        self.assertEqual(event["duration_s"], 1800)

    def test_a_return_intent_read_before_the_conversion_is_refused(self):
        # The scanner read the automatic row; the operator converts before
        # the intent is written. The CAS must refuse the stale decision: a
        # later pass may not turn it into a `busy` that cancels the window.
        old = self.auto_drain_to_released()
        host_lifecycle.drain(self.cfg, self.db, HOST, duration=3 * 3600,
                             actor="human:op")
        mark = self.event_mark()
        self.assertIsNone(self.api.host_lifecycle.note_return_request(
            HOST, actor="runner-test", reason="CI queue waiting", automatic=True,
            expect_generation=old["generation"],
            expect_release_epoch=old["release_epoch"],
            expect_automatic=True))
        control = self.control()
        self.assertIsNone(control["return_requested_ts"])
        self.assertIsNone(control["return_requested_by"])
        self.assertEqual(
            self.db.query("SELECT id FROM ameesh_events WHERE id > %s "
                          "AND type='host.return_requested'", (mark,)), [])
        self.clear_calls()
        self.once(now=time.time())
        self.assertEqual(self.states(), [])
        self.assertEqual(self.control()["mode"], "draining")
        self.assertTrue(self.control()["automatic"] is False)

    def test_a_conversion_between_the_scan_and_its_intent_stands_the_pass_down(self):
        # Awake host: the conversion keeps the release epoch, so the stale
        # `busy` can only be prevented by standing the pass down when the
        # atomic intent is refused.
        self.add_agent()
        self.quiet_history()
        self.once(local_host=HOST, now=time.time())
        old = self.control()
        self.assertEqual((old["hook_state"], old["automatic"]),
                         ("draining", True))
        converted = []
        original = type(self.api.host_lifecycle).note_return_request

        def convert_then_note(api_self, host, **kwargs):
            if not converted:
                converted.append(True)
                host_lifecycle.drain(self.cfg, self.db, HOST,
                                     duration=3 * 3600, actor="human:op")
            return original(api_self, host, **kwargs)

        self.clear_calls()
        with mock.patch.object(type(self.api.host_lifecycle),
                               "note_return_request", convert_then_note), \
                mock.patch.object(host_release, "ci_wake_evidence",
                                  return_value={"state": "waiting"}):
            self.once(now=time.time())
        self.assertTrue(converted)
        control = self.control()
        self.assertFalse(control["automatic"])
        self.assertEqual(control["generation"], old["generation"])
        self.assertEqual(control["release_epoch"], old["release_epoch"])
        self.assertIsNone(control["return_requested_ts"])
        # No `busy`: the scanner's stale decision did not wake the host.
        self.assertEqual(self.states(), [])
        self.assertEqual(control["mode"], "draining")

    def test_a_persisted_automatic_intent_is_dropped_by_the_conversion(self):
        # B de l'auditeur : intent already persisted before `drain --for`.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        mark = self.event_mark()
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        control = self.control()
        self.assertIsNone(control["return_requested_ts"])
        self.assertIsNone(control["return_requested_by"])
        self.assertFalse(control["return_requested_automatic"])
        self.assertFalse(self.ci_lease_return_requested())
        dropped = self.db.query(
            "SELECT data FROM ameesh_events WHERE id > %s "
            "AND type='host.return_request_dropped' ORDER BY id", (mark,))
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["data"]["previous_by"], "runner-test")
        # Next tick: the CI queue is recomputed under the manual window and
        # waits for the announced return instead of waking the host.
        self.release_transition()
        with mock.patch.object(host_release, "ci_wake_evidence",
                               return_value={"state": "waiting"}):
            self.once(now=time.time())
        self.assertEqual(self.states(), [])
        self.assertIsNone(self.control()["return_requested_ts"])
        self.assertEqual(self.control()["mode"], "draining")

    def test_a_persisted_automatic_intent_still_wakes_for_due_work(self):
        # Same order, but the manual window does not cover due work: the next
        # tick recomputes the cause and asks the host back.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        self.release_transition()
        self.clear_calls()
        with mock.patch.object(host_release, "due_map",
                               return_value={"worker": {10174}}), \
                mock.patch.object(host_release, "ci_wake_evidence",
                                  return_value={"state": "idle"}):
            self.once(now=time.time())
        self.assertEqual(self.states(), ["busy"])
        control = self.control()
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertTrue(control["return_requested_automatic"])

    def test_an_operator_intent_upgrades_an_automatic_one_and_survives(self):
        # The explicit note is not recomputable: it must outlive the
        # conversion, even when it was upgraded over an automatic intent.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        upgraded = self.api.host_lifecycle.note_return_request(
            HOST, actor="human:op", reason="operator undrain", automatic=False)
        self.assertIsNotNone(upgraded)
        self.assertFalse(upgraded["return_requested_automatic"])
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        control = self.control()
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertFalse(control["return_requested_automatic"])
        self.assertTrue(self.ci_lease_return_requested())
        # The operator's return still wins over the window.
        self.release_transition()
        self.clear_calls()
        self.once(now=time.time())
        self.assertEqual(self.states(), ["busy"])

    def test_an_n1_writer_leaves_an_explicit_intent(self):
        # N-1: the previous note_return_request names the intent columns but
        # not the new provenance one. The new reader must treat that intent as
        # explicit, and the conversion must keep it.
        self.auto_drain_to_released()
        self.previous_write(
            "UPDATE host_lifecycle SET return_requested_at=clock_timestamp(),"
            " return_requested_by=%s WHERE host=%s",
            ("human:op", HOST), added=("return_requested_automatic",))
        control = self.control()
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertFalse(control["return_requested_automatic"])
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        control = self.control()
        self.assertIsNotNone(control["return_requested_ts"])
        self.assertEqual(control["return_requested_by"], "human:op")
        self.assertFalse(control["return_requested_automatic"])

    def test_a_ci_reservation_between_intent_and_conversion_keeps_its_fence(self):
        # B impl-11 : le drapeau du bail porte aussi une réservation CI
        # indépendante. Elle arrive après l'intention automatique, avant la
        # conversion : celle-ci ne doit effacer que le miroir de l'hôte.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        item = work.add(self.db, title="CI reservation during conversion",
                        app="ameesh", actor="test")
        work.note(self.db, int(item["id"]), "ci-label reserve test", actor="test")
        slot = self.db.query(
            "SELECT epoch, return_requested, return_requested_ci "
            "FROM ci_vm_transition_lease WHERE singleton")[0]
        self.assertTrue(slot["return_requested"])
        self.assertTrue(slot["return_requested_ci"])
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        control = self.control()
        self.assertIsNone(control["return_requested_ts"])
        self.assertFalse(control["return_requested_automatic"])
        slot = self.db.query(
            "SELECT epoch, return_requested, return_requested_ci "
            "FROM ci_vm_transition_lease WHERE singleton")[0]
        # The independent reservation survives: only the host mirror is gone.
        self.assertTrue(slot["return_requested"])
        self.assertTrue(slot["return_requested_ci"])
        # Its halt fence is intact: a halt is still refused for this epoch.
        self.db.execute("UPDATE ci_vm_transition_lease SET phase='draining' "
                        "WHERE singleton")
        self.assertFalse(Queue(self.db).ci_transition_authorize(
            HOST, slot["epoch"], "example/project", [], 7200))

    def test_an_n1_ci_return_writer_between_intent_and_conversion_keeps_its_fence(self):
        # B impl-11 : un écrivain N-1 (ci_transition_request_return d'avant
        # #10174) ne nomme pas return_requested_ci. Son écriture, intercalée
        # après l'intention automatique et avant la conversion, doit rester
        # une cause indépendante : la conversion n'efface que le miroir.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        before = self.ci_lease()
        self.assertIsNotNone(before["return_requested_host_at"])
        self.assertFalse(before["return_requested_ci"])
        self.previous_write(
            "UPDATE ci_vm_transition_lease SET return_requested=true,"
            "updated_at=clock_timestamp() WHERE singleton AND host=%s",
            (HOST,), added=("return_requested_ci", "return_requested_host_at"))
        slot = self.ci_lease()
        self.assertTrue(slot["return_requested"])
        self.assertTrue(slot["return_requested_ci"])
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        control = self.control()
        self.assertIsNone(control["return_requested_ts"])
        self.assertFalse(control["return_requested_automatic"])
        slot = self.ci_lease()
        # The N-1 demand survives as an independent cause: the host mirror is
        # gone, its halt fence is not.
        self.assertTrue(slot["return_requested"])
        self.assertTrue(slot["return_requested_ci"])
        self.assertIsNone(slot["return_requested_host_at"])
        self.db.execute("UPDATE ci_vm_transition_lease SET phase='draining' "
                        "WHERE singleton")
        self.assertFalse(Queue(self.db).ci_transition_authorize(
            HOST, slot["epoch"], "example/project", [], 7200))

    def test_a_repeated_host_note_is_not_taken_for_an_independent_cause(self):
        # Le trigger distingue une note de l'hôte d'un écrivain N-1 par
        # l'avance de return_requested_host_at. Une note répétée garde donc la
        # seule cause de l'hôte et la conversion l'efface sans réveil.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        self.api.host_lifecycle.note_return_request(
            HOST, actor="runner-test", reason="CI queue still waiting",
            automatic=True)
        self.assertFalse(self.ci_lease()["return_requested_ci"])
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.control()["return_requested_ts"])
        self.assertFalse(self.ci_lease_return_requested())

    def test_a_ci_demand_present_before_0655_keeps_its_fence(self):
        # Une demande CI antérieure à la migration ne nomme pas sa cause. La
        # migration la garde dans return_requested_ci au lieu de la remettre à
        # false avec le défaut de la nouvelle colonne.
        self.auto_drain_to_released()
        self.persist_automatic_intent()
        self.db.execute("ALTER TABLE ci_vm_transition_lease "
                        "DISABLE TRIGGER ci_vm_return_request_cause")
        self.addCleanup(self._enable_return_cause_trigger)
        self.db.execute(
            "UPDATE ci_vm_transition_lease SET return_requested=true,"
            "return_requested_ci=false,return_requested_host_at=NULL "
            "WHERE singleton")
        self.db.script(Path(
            REPO, "src/ameesh/migrations/0655_ci_reservation_return_cause.sql"
        ).read_text())
        slot = self.ci_lease()
        self.assertTrue(slot["return_requested"])
        self.assertTrue(slot["return_requested_ci"])
        code, out = self.run_cli(
            ["drain", HOST, "--for", "3h", "--actor", "human:bureau"])
        self.assertEqual(code, 0, out)
        self.assertIsNone(self.control()["return_requested_ts"])
        slot = self.ci_lease()
        self.assertTrue(slot["return_requested"])
        self.assertTrue(slot["return_requested_ci"])
        self.db.execute("UPDATE ci_vm_transition_lease SET phase='draining' "
                        "WHERE singleton")
        self.assertFalse(Queue(self.db).ci_transition_authorize(
            HOST, slot["epoch"], "example/project", [], 7200))

    def _enable_return_cause_trigger(self):
        row = self.db.query(
            "SELECT 1 FROM pg_trigger WHERE tgrelid='ci_vm_transition_lease'::regclass "
            "AND tgname='ci_vm_return_request_cause'")
        if row:
            self.db.execute("ALTER TABLE ci_vm_transition_lease "
                            "ENABLE TRIGGER ci_vm_return_request_cause")
