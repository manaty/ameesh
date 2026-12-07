# SPDX-License-Identifier: AGPL-3.0-only
"""#9677 : un hold de maintenance arrête toute écriture de schéma.

Contoso (contoso/contoso-agent#1804) gelait ses écritures en arrêtant
`ameesh notify` (SIGINT) puis en le relançant : le bail et le battement
étaient perdus à chaque fenêtre de maintenance. Le hold est un fichier lu
avant chaque passage, la console locale comprise : tant qu'il est posé, aucune
connexion ni écriture de schéma, le processus reste vivant et le service de
longue durée réécrit sa preuve de vie dédiée ; une ligne de journal à la pose,
une à la levée.

Témoins :
* fichier absent = pas de hold ; vide, texte ou `frozen: true` = tenu ;
  `frozen: false` (format Contoso) = levé ; illisible, invalide ou trop gros =
  tenu (échec fermé) ;
* pendant le hold, aucune source du passage local (console du pool, bases
  secondaires, santé) n'est lue et aucune connexion n'est ouverte ;
* pendant le hold, un compteur sur la base de banc ne voit aucune écriture ;
  après la levée, la livraison reprend ;
* une seule ligne de journal par transition, pas une par passage ;
* la sonde lit la preuve de vie du SERVICE (`liveness.json`) : `running` sur
  une preuve fraîche, `held` sous hold, `dead` sur une preuve périmée ou un
  PID mort ; un état de livraison `--once` récent ne fait pas un service.
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import db_sante, migration_alerts, notify, pgbouncer_local

from .support import PgTestCase


def ncfg():
    return notify.parse_config({
        "routes": {"human:owner": ["ntfy"]},
        "channels": {"ntfy": {"url": "https://ntfy.example", "topic": "t"}},
    })


#: an interval no internal wait uses, so the scripted sleep sees only the loop.
LOOP_INTERVAL = 0.137


def parser_args(*extra):
    return notify.build_parser().parse_args(list(extra))


class HoldFileTest(unittest.TestCase):
    """Le fichier de hold : présent, vide, JSON de Contoso, invalide."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="9677-hold-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "freeze")

    def test_missing_file_is_not_a_hold(self):
        self.assertEqual(notify.read_hold(self.path), (False, ""))

    def test_an_empty_marker_holds(self):
        with open(self.path, "w"):
            pass
        self.assertEqual(notify.read_hold(self.path), (True, ""))

    def test_contoso_json_flag_holds_and_lifts(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"frozen": True, "reason": "cut-over", "actor": "seb"}, fh)
        held, detail = notify.read_hold(self.path)
        self.assertTrue(held)
        self.assertIn("reason: cut-over", detail)
        self.assertIn("actor: seb", detail)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"frozen": False}, fh)
        self.assertEqual(notify.read_hold(self.path), (False, ""))

    def test_an_invalid_file_holds_closed(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        held, detail = notify.read_hold(self.path)
        self.assertTrue(held)
        self.assertIn("invalid", detail)

    def test_an_unreadable_path_holds_closed(self):
        os.mkdir(self.path)
        held, detail = notify.read_hold(self.path)
        self.assertTrue(held)
        self.assertIn("not a regular file", detail)

    def test_text_content_is_a_reason_not_a_secret_dump(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("schema cut-over\nsecond line")
        self.assertEqual(notify.read_hold(self.path), (True, "schema cut-over"))

    def test_option_precedes_environment_and_empty_option_disables(self):
        with mock.patch.dict(os.environ, {notify.HOLD_ENV: "/env/freeze"}):
            self.assertEqual(notify.hold_path(parser_args()), "/env/freeze")
            self.assertEqual(notify.hold_path(parser_args("--hold-file", self.path)),
                             self.path)
            self.assertIsNone(notify.hold_path(parser_args("--hold-file", "")))


class ProbeTest(unittest.TestCase):
    """La sonde locale : vivant, tenu ou mort, sans base.

    Elle lit la preuve de vie du service, pas l'état de livraison : un
    `--once` récent (qui écrit `state.json`) ne doit pas faire croire qu'un
    service tourne, et un service vivant qui saute `alerts` doit rester
    `running`.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="9677-probe-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = SimpleNamespace(state_dir=self.dir, host="agents-probe")
        self.hold = os.path.join(self.dir, "freeze")
        self.liveness = notify.liveness_path(self.cfg)

    def publish(self, state="running", *, hold_file=None, hold_reason="",
                age=0.0):
        notify.write_liveness(self.cfg, state, hold_file=hold_file,
                              hold_reason=hold_reason)
        if age:
            old = time.time() - age
            os.utime(self.liveness, (old, old))

    def test_no_liveness_proof_is_dead(self):
        result = notify.probe(self.cfg)
        self.assertEqual((result["schema"], result["state"]),
                         (notify.PROBE_SCHEMA, "dead"))
        self.assertIsNone(result["age_s"])

    def test_a_fresh_service_proof_is_running(self):
        self.publish()
        result = notify.probe(self.cfg)
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["pid"], os.getpid())

    def test_a_fresh_held_proof_is_held_with_its_reason(self):
        open(self.hold, "w").close()
        self.publish("held", hold_file=self.hold, hold_reason="reason: cut-over")
        result = notify.probe(self.cfg)
        self.assertEqual(result["state"], "held")
        self.assertEqual(result["hold"], self.hold)
        self.assertEqual(result["hold_reason"], "reason: cut-over")

    def test_a_stale_proof_is_dead_even_under_hold(self):
        open(self.hold, "w").close()
        self.publish("held", hold_file=self.hold, age=notify.PROBE_STALE_S + 60)
        self.assertEqual(notify.probe(self.cfg)["state"], "dead")

    def test_a_dead_pid_on_this_host_is_dead(self):
        self.publish()
        with mock.patch.object(notify, "_pid_alive", return_value=False):
            self.assertEqual(notify.probe(self.cfg)["state"], "dead")

    def test_a_foreign_host_is_judged_by_freshness_only(self):
        # Le PID n'est jugeable que sur son hôte : une preuve fraîche d'un
        # autre hôte garde la fraîcheur seule.
        os.makedirs(os.path.dirname(self.liveness), exist_ok=True)
        with open(self.liveness, "w", encoding="utf-8") as fh:
            json.dump({"schema": notify.PROBE_SCHEMA, "state": "running",
                       "pid": 2 ** 22 + 11, "host": "another-host",
                       "run": "x", "since": 0, "updated_at": 0,
                       "hold": None, "hold_reason": ""}, fh)
        self.assertEqual(notify.probe(self.cfg)["state"], "running")

    def test_a_once_delivery_state_alone_is_not_liveness(self):
        notify.save_state(notify.state_path(self.cfg), notify.empty_state())
        self.assertEqual(notify.probe(self.cfg)["state"], "dead")

    def test_a_pass_skipping_alerts_is_still_a_live_service(self):
        # B1 : `--skip alerts` n'écrit pas l'état de livraison ; la preuve de
        # vie du service, elle, existe et le dit vivant.
        notify.save_state(notify.state_path(self.cfg), notify.empty_state())
        self.publish()
        self.assertEqual(notify.probe(self.cfg)["state"], "running")

    def test_cmd_probe_is_read_only_and_answers_json(self):
        self.publish()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = notify.cmd_probe(self.cfg, SimpleNamespace(json=True, interval=None))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["state"], "running")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = notify.cmd_probe(self.cfg, SimpleNamespace(json=False, interval=None))
        self.assertIn("running", out.getvalue())
        self.assertEqual(rc, 0)
        os.remove(self.liveness)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(notify.cmd_probe(
                self.cfg, SimpleNamespace(json=True, interval=None)), 1)

    def test_a_slow_configured_interval_widens_the_probe_bound(self):
        # Un service réglé à 15 min n'est pas « mort » au bout de 10 min.
        self.publish(age=notify.PROBE_STALE_S + 120)
        cfg = SimpleNamespace(state_dir=self.dir, host="agents-probe",
                              notify={"interval": 900})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = notify.cmd_probe(cfg, SimpleNamespace(json=True, interval=None))
        self.assertEqual(rc, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["state"], "running")
        self.assertGreaterEqual(result["stale_s"], 3600)


class CmdNotifyHoldTest(PgTestCase):
    """Le hold dans la boucle : zéro écriture de schéma, journal, reprise."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE notify_state")
        self.dir = tempfile.mkdtemp(prefix="9677-cmd-", dir=self.tmp)
        self.cfg = dataclasses.replace(self.cfg, host="agents-hold",
                                       state_dir=self.dir)
        self.hold = os.path.join(self.tmp, "writer-freeze")
        self.path = notify.state_path(self.cfg)
        self.liveness = notify.liveness_path(self.cfg)

    def liveness_doc(self):
        try:
            with open(self.liveness, encoding="utf-8") as fh:
                return json.load(fh)
        except OSError:
            return None

    @contextlib.contextmanager
    def patched(self, *, connect=True, real_local=False):
        self.run_pass = mock.Mock(return_value=[])
        self.run_local = mock.Mock(return_value=[])
        self.pool_probe = mock.Mock(return_value=[])
        self.migration_local = mock.Mock(return_value=([], []))
        self.health_local = mock.Mock(return_value=([], []))
        patches = [
            mock.patch.object(notify.Notifier, "run_pass", self.run_pass),
            mock.patch.object(notify.db_mod, "require_schema"),
            mock.patch.object(notify.migrations, "require_compatible_writer"),
        ]
        if real_local:
            # Le VRAI `run_local_pass` : ses trois sources sont espionnées,
            # pour prouver qu'un hold les coupe avant toute connexion.
            patches += [
                mock.patch.object(pgbouncer_local, "probe", self.pool_probe),
                mock.patch.object(migration_alerts, "local", self.migration_local),
                mock.patch.object(db_sante, "local", self.health_local),
            ]
        else:
            patches.append(mock.patch.object(
                notify.Notifier, "run_local_pass", self.run_local))
        if connect:
            patches.append(mock.patch.object(notify.db_mod, "connect",
                                             return_value=self.db))
        else:
            patches.append(mock.patch.object(
                notify.db_mod, "connect",
                side_effect=AssertionError("schema access during hold")))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def test_a_held_once_writes_nothing_to_the_schema(self):
        open(self.hold, "w").close()
        with self.patched(connect=False):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.run_pass.assert_not_called()
        # Un `--once` n'est pas un service : il ne publie pas de preuve de vie.
        self.assertIsNone(self.liveness_doc())

    def test_a_held_mechanical_pass_does_not_touch_the_schema(self):
        # `--only ci` n'a ni passage local ni verrou d'état : le hold coupe
        # aussi les passes mécaniques, pas seulement les alertes.
        open(self.hold, "w").close()
        with self.patched(connect=False):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--only", "ci", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.run_pass.assert_not_called()

    def test_a_held_skip_alerts_pass_does_not_touch_the_schema(self):
        # B2 : le hold précède aussi le mode sans alertes, qui n'écrit pas
        # l'état de livraison.
        open(self.hold, "w").close()
        with self.patched(connect=False):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--skip", "alerts", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.run_pass.assert_not_called()
        self.run_local.assert_not_called()

    def test_a_skip_alerts_pass_never_runs_the_local_pass(self):
        # Hors hold, le mode sans alertes ne lit pas la console locale ; il
        # garde ses passes mécaniques.
        with self.patched():
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--skip", "alerts"))
        self.assertEqual(rc, 0)
        self.run_local.assert_not_called()
        self.run_pass.assert_called_once()

    def test_a_held_pass_never_reads_the_local_sources(self):
        # B2 : la vraie passe locale ouvre trois sources de l'hôte ; le hold
        # doit la couper avant elles, pas seulement avant la base du mesh.
        open(self.hold, "w").close()
        with self.patched(connect=False, real_local=True):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.pool_probe.assert_not_called()
        self.migration_local.assert_not_called()
        self.health_local.assert_not_called()
        self.run_pass.assert_not_called()

    def test_the_local_pass_runs_once_lifted_or_without_a_hold(self):
        # Contrôle du témoin précédent : sans hold, la vraie passe locale lit
        # bien ses trois sources, une fois.
        with self.patched(real_local=True):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.pool_probe.assert_called_once()
        self.migration_local.assert_called_once()
        self.health_local.assert_called_once()
        self.run_pass.assert_called_once()

    def test_the_counter_stays_at_zero_while_held_and_moves_after_the_lift(self):
        open(self.hold, "w").close()
        counts = {"execute": 0, "transaction": 0}
        real_execute = self.db.execute
        real_transaction = self.db.transaction

        def execute(*args, **kwargs):
            counts["execute"] += 1
            return real_execute(*args, **kwargs)

        def transaction(*args, **kwargs):
            counts["transaction"] += 1
            return real_transaction(*args, **kwargs)

        self.db.execute = execute
        self.db.transaction = transaction
        self.addCleanup(lambda: setattr(self.db, "execute", real_execute))
        self.addCleanup(lambda: setattr(self.db, "transaction", real_transaction))
        snapshots = []
        real_sleep = time.sleep

        def sleep(seconds):
            # Only the loop's own wait is scripted: the database driver and
            # the lease renewal thread use `time.sleep` too, with other
            # durations, and must not consume an action.
            if seconds != LOOP_INTERVAL:
                return real_sleep(seconds)
            snapshots.append(dict(counts))
            if len(snapshots) == 2:
                os.remove(self.hold)      # the next pass is not held
            elif len(snapshots) >= 3:
                raise KeyboardInterrupt

        with self.patched(), mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--interval", str(LOOP_INTERVAL), "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.assertEqual(snapshots[0], {"execute": 0, "transaction": 0})
        self.assertEqual(snapshots[1], {"execute": 0, "transaction": 0})
        self.assertGreater(snapshots[2]["execute"] + snapshots[2]["transaction"], 0)
        self.assertEqual(self.run_pass.call_count, 1)

    def test_one_log_line_on_the_set_and_one_on_the_lift(self):
        open(self.hold, "w").close()
        logs = []
        passes = []
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds != LOOP_INTERVAL:
                return real_sleep(seconds)
            passes.append(1)
            if len(passes) == 2:
                os.remove(self.hold)
            elif len(passes) >= 3:
                raise KeyboardInterrupt

        with self.patched(), \
                mock.patch.object(notify, "_stderr_log", logs.append), \
                mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--interval", str(LOOP_INTERVAL), "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        hold_lines = [line for line in logs if "maintenance hold" in line]
        self.assertEqual(len(hold_lines), 2, hold_lines)
        self.assertIn("hold set", hold_lines[0])
        self.assertIn("no schema write", hold_lines[0])
        self.assertIn("hold lifted", hold_lines[1])
        self.assertIn("delivery resumes", hold_lines[1])

    def test_a_held_service_publishes_held_liveness_then_running(self):
        # La preuve de vie est réécrite à chaque passage : `held` tant que le
        # fichier est posé, `running` au passage qui suit la levée.
        open(self.hold, "w").close()
        states = []
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds != LOOP_INTERVAL:
                return real_sleep(seconds)
            doc = self.liveness_doc()
            states.append(None if doc is None else doc["state"])
            if len(states) == 2:
                os.remove(self.hold)
            elif len(states) >= 3:
                raise KeyboardInterrupt

        with self.patched(), mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--interval", str(LOOP_INTERVAL), "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.assertEqual(states, ["held", "held", "running"])
        doc = self.liveness_doc()
        self.assertEqual(doc["schema"], notify.PROBE_SCHEMA)
        self.assertEqual(doc["state"], "running")
        self.assertEqual(doc["hold"], self.hold)
        self.assertEqual(doc["pid"], os.getpid())

    def test_a_dry_run_never_writes_a_liveness_proof(self):
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds != LOOP_INTERVAL:
                return real_sleep(seconds)
            raise KeyboardInterrupt

        with self.patched(), mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--dry-run", "--interval", str(LOOP_INTERVAL)))
        self.assertEqual(rc, 0)
        self.assertIsNone(self.liveness_doc())


if __name__ == "__main__":
    unittest.main()
