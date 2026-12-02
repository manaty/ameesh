# SPDX-License-Identifier: AGPL-3.0-only
"""#9677 : un hold de maintenance arrête toute écriture de schéma.

IMA (thepackengers/issue-manager-agent#1804) gelait ses écritures en arrêtant
`ameesh notify` (SIGINT) puis en le relançant : le bail et le battement
étaient perdus à chaque fenêtre de maintenance. Le hold est un fichier lu
avant chaque passage : tant qu'il est posé, aucune connexion ni écriture de
schéma, le processus reste vivant et son état local reste frais ; une ligne de
journal à la pose, une à la levée.

Témoins :
* fichier absent = pas de hold ; vide, texte ou `frozen: true` = tenu ;
  `frozen: false` (format IMA) = levé ; illisible, invalide ou trop gros =
  tenu (échec fermé) ;
* pendant le hold, un compteur sur la base de banc ne voit aucune écriture ;
  après la levée, la livraison reprend ;
* une seule ligne de journal par transition, pas une par passage ;
* la sonde locale dit `held` sur un état frais, `dead` sur un état périmé,
  `delivering` sans hold.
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

from ameesh import notify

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
    """Le fichier de hold : présent, vide, JSON d'IMA, invalide."""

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

    def test_ima_json_flag_holds_and_lifts(self):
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
    """La sonde locale : tenu, vivant ou mort, sans base."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="9677-probe-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = SimpleNamespace(state_dir=self.dir)
        self.hold = os.path.join(self.dir, "freeze")

    def state(self, path):
        notify.save_state(path, notify.empty_state())

    def test_no_state_is_dead(self):
        result = notify.probe(self.cfg, hold_file=self.hold)
        self.assertEqual((result["schema"], result["state"]),
                         (notify.PROBE_SCHEMA, "dead"))
        self.assertIsNone(result["age_s"])

    def test_a_fresh_state_is_delivering(self):
        self.state(notify.state_path(self.cfg))
        self.assertEqual(notify.probe(self.cfg, hold_file=self.hold)["state"],
                         "delivering")

    def test_a_fresh_state_under_hold_is_held(self):
        self.state(notify.state_path(self.cfg))
        open(self.hold, "w").close()
        result = notify.probe(self.cfg, hold_file=self.hold)
        self.assertEqual(result["state"], "held")
        self.assertEqual(result["hold"], self.hold)

    def test_a_stale_state_is_dead_even_under_hold(self):
        path = notify.state_path(self.cfg)
        self.state(path)
        old = time.time() - notify.PROBE_STALE_S - 60
        os.utime(path, (old, old))
        open(self.hold, "w").close()
        self.assertEqual(notify.probe(self.cfg, hold_file=self.hold)["state"],
                         "dead")

    def test_cmd_probe_is_read_only_and_answers_json(self):
        self.state(notify.state_path(self.cfg))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = notify.cmd_probe(self.cfg, SimpleNamespace(json=True, hold_file=None))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["state"], "delivering")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = notify.cmd_probe(self.cfg, SimpleNamespace(json=False, hold_file=None))
        self.assertIn("delivering", out.getvalue())
        self.assertEqual(rc, 0)
        os.remove(notify.state_path(self.cfg))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(notify.cmd_probe(
                self.cfg, SimpleNamespace(json=True, hold_file=None)), 1)

    def test_a_slow_configured_interval_widens_the_probe_bound(self):
        # Un service réglé à 15 min n'est pas « mort » au bout de 10 min.
        path = notify.state_path(self.cfg)
        self.state(path)
        old = time.time() - notify.PROBE_STALE_S - 120
        os.utime(path, (old, old))
        cfg = SimpleNamespace(state_dir=self.dir, notify={"interval": 900})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = notify.cmd_probe(cfg, SimpleNamespace(
                json=True, hold_file=None, interval=None))
        self.assertEqual(rc, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["state"], "delivering")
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

    @contextlib.contextmanager
    def patched(self, *, connect=True):
        self.run_pass = mock.Mock(return_value=[])
        patches = [
            mock.patch.object(notify.Notifier, "run_pass", self.run_pass),
            mock.patch.object(notify.Notifier, "run_local_pass", return_value=[]),
            mock.patch.object(notify.db_mod, "require_schema"),
            mock.patch.object(notify.migrations, "require_compatible_writer"),
        ]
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

    def test_a_held_mechanical_pass_does_not_touch_the_schema(self):
        # `--only ci` n'a ni passage local ni verrou d'état : le hold coupe
        # aussi les passes mécaniques, pas seulement les alertes.
        open(self.hold, "w").close()
        with self.patched(connect=False):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--only", "ci", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.run_pass.assert_not_called()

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

    def test_a_held_pass_keeps_the_probe_fresh_then_it_goes_dead(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        notify.save_state(self.path, notify.empty_state())
        old = time.time() - notify.PROBE_STALE_S - 60
        os.utime(self.path, (old, old))
        open(self.hold, "w").close()
        with self.patched(connect=False):
            self.assertEqual(notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold)), 0)
        self.assertEqual(notify.probe(self.cfg, hold_file=self.hold)["state"],
                         "held")
        os.utime(self.path, (old, old))
        self.assertEqual(notify.probe(self.cfg, hold_file=self.hold)["state"],
                         "dead")
        os.remove(self.hold)
        with self.patched():
            self.assertEqual(notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold)), 0)
        self.assertEqual(notify.probe(self.cfg, hold_file=self.hold)["state"],
                         "delivering")


if __name__ == "__main__":
    unittest.main()
