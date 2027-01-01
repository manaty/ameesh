# SPDX-License-Identifier: AGPL-3.0-only
"""#11555 — la construction du cache de dépendances du guest ne consomme plus
la borne de la série.

h-20261230-13 : l'unique série directe de l'unité #11542 finit « NON
CONCLUANT, délai dépassé (401 s de série) » sans jouer un test, le temps
passant dans la construction du cache de dépendances du profil et dans la
préparation du hook before (job-postgres). La préparation a désormais sa
propre borne, hors borne murale de la série, et son temps est consigné à part.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from ameesh import offload, platform, prevalidation
from ameesh.platform import offload_shell

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from tests.test_4304_paquet_poussee_precoce import paquet_auto  # noqa: E402
from tests.test_l159b_offload import AMEESH, OffloadBase  # noqa: E402


@unittest.skipUnless(platform.is_linux(),
                     "offload : le côté VM est Linux seulement (L68)")
class CacheHorsBorneTest(OffloadBase):
    """Un cache absent (construction plus longue que `--timeout` de la série)
    ne rend pas non conclusifs des tests qui tiennent dans la borne."""

    def test_cache_absent_ne_rend_pas_la_serie_non_concluante(self) -> None:
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        os.makedirs(os.path.join(self.repo, "tests"), exist_ok=True)
        with open(os.path.join(self.repo, "src", "__init__.py"), "w") as fh:
            fh.write("")
        with open(os.path.join(self.repo, "tests", "__init__.py"), "w") as fh:
            fh.write("")
        with open(os.path.join(self.repo, "deps.lock"), "w") as fh:
            fh.write("dep==1\n")
        with open(os.path.join(self.repo, "tests", "test_ok.py"), "w") as fh:
            fh.write(
                "import time, unittest\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        time.sleep(0.2)\n"
                "        self.assertTrue(True)\n")
        subprocess.run(["git", "-C", self.repo, "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=t", "-c",
             "user.email=t@t", "commit", "-qm", "fixture"], check=True)
        # la construction du cache dure 4 s, plus que le --timeout de 3 s
        # que la série donne à la commande ; les tests tiennent en 0,2 s.
        self.write_profile("ameesh", {
            "lockfiles": ["deps.lock"],
            "setup": 'sleep 4; echo built > "$OFFLOAD_CACHE/built"',
        })
        tooling = paquet_auto.Tooling(project="ameesh", hosts=("vm",))
        deadline = time.monotonic() + 40
        real_which = shutil.which
        with mock.patch.dict(os.environ, self.env()), \
                mock.patch.object(paquet_auto, "_TOOLING", tooling), \
                mock.patch.object(paquet_auto, "save_test_log",
                                  side_effect=lambda run: run), \
                mock.patch.object(
                    paquet_auto.shutil, "which",
                    side_effect=lambda name, *a, **kw: (
                        AMEESH if name == "ameesh"
                        else real_which(name, *a, **kw))):
            run = paquet_auto.run_tests_offloaded(
                pathlib.Path(self.repo), "unité #11542", ["tests.test_ok"],
                host="vm", timeout=3, wall=40, deadline=deadline)
        self.assertIsNotNone(run)
        self.assertTrue(run.green, run.output)
        self.assertTrue(run.finished, run.motive())
        self.assertGreaterEqual(run.prepare_seconds, 3.0)
        self.assertIn("préparation", run.output)
        self.assertIn("hors borne", run.output)
        (entry,) = self.journal()
        self.assertEqual((entry["outcome"], entry["exit"]), ("done", 0))
        self.assertGreaterEqual(entry["prepare_s"], 3.0)
        self.assertGreaterEqual(entry["setup_s"], 3.0)
        self.assertTrue(os.path.exists(os.path.join(
            self.vm, "cache", "ameesh")))


class ClientPrepareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(
            prefix="t11555-", dir=os.environ.get("TMPDIR") or None))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def test_offload_argv_et_parse_portent_prepare_file(self) -> None:
        argv = prevalidation.offload_argv(
            "vm", "echo ok", timeout=30, wait_timeout=20,
            snapshot="a" * 40, ready_file="/x/pret",
            prepare_file="/x/prep", prepare_timeout=1800)
        self.assertEqual(argv[argv.index("--prepare-file") + 1], "/x/prep")
        self.assertEqual(argv[argv.index("--prepare-timeout") + 1], "1800")
        self.assertLess(argv.index("--ready-file"),
                        argv.index("--prepare-file"))
        self.assertLess(argv.index("--prepare-file"), argv.index("--"))
        opts, rest = offload.parse(
            ["--prepare-file", "/x/prep", "--prepare-timeout", "42",
             "--", "echo", "ok"])
        self.assertEqual(opts["prepare_file"], "/x/prep")
        self.assertEqual(opts["prepare_timeout"], 42)
        self.assertEqual(rest, ["echo", "ok"])

    def test_le_prepare_du_guest_repousse_l_echeance_hors_borne(self) -> None:
        nonce = "ab" * 16
        result = {"job": "j-1", "outcome": "done", "exit": 0}
        result["mac"] = offload_shell.result_mac(nonce, result)
        shell = self.tmp / "shell.py"
        shell.write_text(
            "import json, sys, time\n"
            "prefix, nonce, payload = sys.argv[1:4]\n"
            "sys.stderr.write('%s%s session\\n' % (prefix, nonce))\n"
            "sys.stderr.write('%s%s job j-1\\n' % (prefix, nonce))\n"
            "sys.stderr.flush()\n"
            "sys.stderr.write('%s%s prepare {\"job\": \"j-1\"}\\n'"
            " % (prefix, nonce))\n"
            "sys.stderr.flush()\n"
            "time.sleep(2.5)\n"
            "sys.stderr.write('%s%s start %s\\n' % (prefix, nonce,"
            " json.dumps({\"job\": \"j-1\", \"prepare_s\": 4.2,"
            " \"setup_s\": 4.0})))\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.2)\n"
            "sys.stderr.write('%s%s result %s\\n' % (prefix, nonce, payload))\n"
            "sys.stderr.flush()\n",
            encoding="utf-8")
        prepare_file = self.tmp / "prep"
        ready_file = self.tmp / "pret"

        class Remote:
            host = "vm"

            def argv(self, *_words):
                return [sys.executable, str(shell), offload_shell.PREFIX,
                        nonce, json.dumps(result)]

            def cancel(self, *_args, **_kwargs):
                return True

        # marge CI (#11559) : l'échéance de 2 s couvre le démarrage de
        # l'interpréteur sur un runner chargé ; la préparation (2,5 s) la
        # dépasse, seul le `prepare` la repousse.
        start = time.monotonic()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, got, job = offload.run_remote(
                Remote(), ["run"], deadline=start + 2.0,
                wait_budget=0.5, ready_file=str(ready_file),
                prepare_file=str(prepare_file), prepare_timeout=5.0)
        self.assertEqual(job, "j-1")
        self.assertEqual((got or {}).get("outcome"), "done")
        self.assertTrue(prepare_file.is_file())
        self.assertTrue(ready_file.is_file())
        self.assertIn("preparation on vm: 4.2 s (dependency cache 4.0 s)",
                      err.getvalue())
        self.assertIn("excluded from the series bound", err.getvalue())

    def test_sans_ready_file_l_echeance_absolue_tient_apres_start(self) -> None:
        # relecture : sans `--ready-file` ni `--prepare-timeout` (prévalidation),
        # le `start` du guest ne repousse pas `--wait-timeout` (#2665)
        nonce = "cd" * 16
        shell = self.tmp / "shell-lent.py"
        shell.write_text(
            "import json, sys, time\n"
            "prefix, nonce = sys.argv[1:3]\n"
            "sys.stderr.write('%s%s session\\n' % (prefix, nonce))\n"
            "sys.stderr.write('%s%s job j-2\\n' % (prefix, nonce))\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.6)\n"
            "sys.stderr.write('%s%s start {}\\n' % (prefix, nonce))\n"
            "sys.stderr.flush()\n"
            "time.sleep(5)\n",
            encoding="utf-8")

        class Remote:
            host = "vm"

            def argv(self, *_words):
                return [sys.executable, str(shell), offload_shell.PREFIX, nonce]

            def cancel(self, *_args, **_kwargs):
                return True

        start = time.monotonic()
        with contextlib.redirect_stderr(io.StringIO()):
            _rc, got, _job = offload.run_remote(
                Remote(), ["run"], deadline=start + 1.0, wait_budget=30.0)
        self.assertEqual((got or {}).get("outcome"), "timeout")
        self.assertLess(time.monotonic() - start, 1.5 + offload.RESULT_GRACE_S)

    def test_le_client_garde_sa_borne_et_run_walled_a_la_grace(self) -> None:
        captured: dict = {}

        def fake_run_walled(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, b"ok", b"")

        with mock.patch.object(
                paquet_auto, "_TOOLING",
                paquet_auto.Tooling(project="ameesh", hosts=("vm",))), \
                mock.patch.object(paquet_auto, "run_walled",
                                  side_effect=fake_run_walled):
            proc, _outcome = paquet_auto._offload_call(
                self.tmp, "vm", "echo ok", timeout=30, wall=40,
                snapshot="a" * 40, ready_file="/x/pret",
                prepare_file="/x/prep", deadline=time.monotonic() + 60)
        self.assertIsNotNone(proc)
        cmd = captured["cmd"]
        self.assertEqual(
            int(cmd[cmd.index("--prepare-timeout") + 1]),
            paquet_auto.OFFLOAD_PREPARE_WAIT_S)
        self.assertEqual(
            captured["kwargs"]["prepare_timeout"],
            paquet_auto.OFFLOAD_PREPARE_WAIT_S
            + paquet_auto.OFFLOAD_WALL_GRACE_S)

    def test_offload_call_transmet_l_horloge_de_preparation(self) -> None:
        captured: dict = {}

        def fake_run_walled(cmd, **kwargs):
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, b"ok", b"")

        clock = paquet_auto.PassDeadline(time.monotonic() + 60)
        with mock.patch.object(
                paquet_auto, "_TOOLING",
                paquet_auto.Tooling(project="ameesh", hosts=("vm",))), \
                mock.patch.object(paquet_auto, "run_walled",
                                  side_effect=fake_run_walled), \
                paquet_auto._prepare_clock(clock):
            paquet_auto._offload_call(
                self.tmp, "vm", "echo ok", timeout=30, wall=40,
                snapshot="a" * 40, ready_file="/x/pret",
                prepare_file="/x/prep", deadline=time.monotonic() + 60)
        self.assertIs(captured["kwargs"].get("prepare_clock"), clock)

    def test_run_walled_signale_la_preparation_a_l_horloge_partagee(self) -> None:
        ready = self.tmp / "pret"
        prepare = self.tmp / "prep"
        clock = paquet_auto.PassDeadline(time.monotonic() + 30)
        script = ": > \"$1\"; sleep 0.5; : > \"$2\"; sleep 0.05; echo OK"
        proc = paquet_auto.run_walled(
            ["sh", "-c", script, "sh", str(prepare), str(ready)],
            cwd=self.tmp, env=dict(os.environ), wall=5, ready_file=ready,
            deadline=time.monotonic() + 30, prepare_file=prepare,
            prepare_timeout=5, prepare_clock=clock)
        self.assertIsNotNone(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(clock.excluded(), 0.35)
        self.assertLess(clock.excluded(), 2.0)

    def test_run_walled_donne_sa_propre_borne_a_la_preparation(self) -> None:
        ready = self.tmp / "pret"
        prepare = self.tmp / "prep"
        script = (": > \"$1\"; sleep 0.7; : > \"$2\"; sleep 0.3; echo OK")
        start = time.monotonic()
        proc = paquet_auto.run_walled(
            ["sh", "-c", script, "sh", str(prepare), str(ready)],
            cwd=self.tmp, env=dict(os.environ), wall=1, ready_file=ready,
            deadline=start + 0.3, prepare_file=prepare, prepare_timeout=5)
        took = time.monotonic() - start
        self.assertIsNotNone(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"OK", proc.stdout)
        self.assertGreaterEqual(took, 0.7)
        self.assertLess(took, 5)

    def test_run_walled_borne_la_preparation_a_son_echeance(self) -> None:
        ready = self.tmp / "jamais"
        prepare = self.tmp / "prep"
        start = time.monotonic()
        with mock.patch.object(paquet_auto, "WALL_GRACE_S", 1):
            proc = paquet_auto.run_walled(
                ["sh", "-c", ": > \"$1\"; trap '' TERM; sleep 30",
                 "sh", str(prepare)],
                cwd=self.tmp, env=dict(os.environ), wall=30,
                ready_file=ready, deadline=start + 30,
                prepare_file=prepare, prepare_timeout=0.4)
        took = time.monotonic() - start
        self.assertIsNone(proc)
        self.assertFalse(ready.exists())
        self.assertTrue(prepare.exists())
        self.assertLess(took, 5)

    def test_testrun_consigne_la_preparation_dans_le_journal(self) -> None:
        run = paquet_auto.TestRun("unité #1", ["tests.test_x"], 0, "OK\n", 1.0,
                                  prepare_seconds=4.25)
        with mock.patch.object(paquet_auto, "_state_dir",
                               return_value=str(self.tmp / "state")):
            saved = paquet_auto._save_test_log(run)
        text = pathlib.Path(saved.log_path).read_text(encoding="utf-8")
        self.assertIn("preparation_seconds: 4.250", text)


class PassDeadlineTest(unittest.TestCase):
    def test_preparations_concurrentes_ne_pesent_qu_une_fois(self) -> None:
        now = [1000.0]
        with mock.patch.object(paquet_auto.time, "monotonic",
                               side_effect=lambda: now[0]):
            clock = paquet_auto.PassDeadline(1060.0)
            clock.prepare_started()          # série A à 1000
            now[0] = 1020.0
            clock.prepare_started()          # série B à 1020, chevauchement
            self.assertEqual(clock.current(), 1080.0)
            self.assertEqual(clock.current() - now[0], 60.0)
            now[0] = 1120.0
            self.assertEqual(clock.current(), 1180.0)
            clock.prepare_ended()            # A finit, B prépare encore
            self.assertEqual(clock.current(), 1180.0)
            self.assertEqual(clock.excluded(), 120.0)
            clock.prepare_ended()            # B finit
            self.assertEqual(clock.excluded(), 120.0)
            self.assertEqual(clock.current(), 1180.0)
            now[0] = 1200.0
            self.assertEqual(clock.current(), 1180.0)


class PasseLocalePrepareTest(unittest.TestCase):
    """#11555 : la préparation de la première série ne coupe ni les séries
    suivantes ni les contrats de la passe locale."""

    def test_preparation_hors_borne_laisse_partir_la_suite_et_les_contrats(self) -> None:
        now = [1000.0]
        deadline = 1000.0 + 60
        prep_done = threading.Event()
        calls: list[tuple[str, int | None]] = []
        lock = threading.Lock()

        def green(label, modules):
            return paquet_auto.TestRun(label, list(modules), 0,
                                       "Ran 1 test in 0.1s\n\nOK\n", 0.1)

        def fake_run(_tree, label, modules, *, timeout, heavy=False,
                     wall=None, deadline=None, **_kwargs):
            with lock:
                calls.append((label, wall))
            if label == "unité #1":
                shared = paquet_auto._PREPARE_CLOCK.get()
                self.assertIsNotNone(shared)
                shared.prepare_started()
                now[0] += 90.0       # la préparation dépasse la borne de 60 s
                shared.prepare_ended()
                prep_done.set()
                return paquet_auto.TestRun(
                    label, list(modules), 0,
                    "Ran 1 test in 0.1s\n\nOK\n", 0.1, prepare_seconds=90.0)
            if label == "unité #2":
                self.assertTrue(prep_done.wait(timeout=5))
            return green(label, modules)

        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(lot, "%040x" % lot, "%040x" % (lot + 10))
                   for lot in (1, 2, 3)],
            discarded=[], head="e" * 40)
        real_which = shutil.which
        with mock.patch.object(
                paquet_auto, "unit_test_modules",
                side_effect=lambda _w, unit: ["tests.test_u%d" % unit.lot]), \
                mock.patch.object(paquet_auto, "local_commits",
                                  return_value=set()), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=["tests.test_contrat"]), \
                mock.patch.object(paquet_auto, "contention_witness",
                                  return_value="banc"), \
                mock.patch.object(paquet_auto, "run_tests",
                                  side_effect=fake_run), \
                mock.patch.object(
                    paquet_auto.shutil, "which",
                    side_effect=lambda name, *a, **kw: (
                        "/bin/ameesh" if name == "ameesh"
                        else real_which(name, *a, **kw))), \
                mock.patch.object(paquet_auto.time, "monotonic",
                                  side_effect=lambda: now[0]):
            runs, faulty, removals = paquet_auto.check_local_tests(
                pathlib.Path("."), composition, timeout=900, parallel=2,
                deadline=deadline, select=lambda *_: ({}, ""),
                log=lambda _line: None)
        self.assertEqual((faulty, removals), ([], []))
        self.assertEqual([run.label for run in runs],
                         ["unité #1", "unité #2", "unité #3", "contrats"])
        self.assertTrue(all(run.green for run in runs),
                        [(run.label, run.output) for run in runs])
        walls = dict(calls)
        self.assertIn("unité #3", walls)
        self.assertIn("contrats", walls)
        self.assertIsNotNone(walls["unité #3"])
        self.assertGreater(walls["unité #3"], 0)
        self.assertIsNotNone(walls["contrats"])
        self.assertGreater(walls["contrats"], 0)


if __name__ == "__main__":
    unittest.main()
