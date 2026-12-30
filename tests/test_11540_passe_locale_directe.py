# SPDX-License-Identifier: AGPL-3.0-only
"""#11540 — la passe locale ne joue que les modules directs des unités et
l'attente d'un créneau lourd ne consomme pas sa borne murale.

h-20261230-10 : 162 modules listés (6 directs, 129 voisins/témoins, 44
contrats), 1 seul direct joué jusqu'au bout, 6 non concluants, poussée 13,6
min après la composition. La passe locale n'a trouvé aucun rouge utile sur
les 30 derniers paquets ; elle doit conclure ce qu'elle joue dans sa borne.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from ameesh import heavy, offload, prevalidation
from ameesh.platform import offload_shell

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from tests.test_4304_paquet_poussee_precoce import green, paquet_auto  # noqa: E402


def _composition(lots=(1, 2)):
    return paquet_auto.Composition(
        units=[paquet_auto.Unit(lot, "%040x" % lot, "%040x" % (lot + 10))
               for lot in lots],
        discarded=[], head="e" * 40)


class PasseDirecteTest(unittest.TestCase):
    def test_sans_select_seuls_les_modules_directs_sont_joues(self) -> None:
        calls = []

        def fake_run(_worktree, label, modules, *, timeout, heavy=False,
                     wall=None):
            calls.append((label, list(modules)))
            return green(label)

        with mock.patch.object(
                paquet_auto, "unit_test_modules",
                side_effect=lambda _w, unit: ["tests.test_direct_%d" % unit.lot]), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=["tests.test_contrat"]), \
                mock.patch.object(paquet_auto, "neighbor_modules",
                                  side_effect=AssertionError("voisins inutiles")), \
                mock.patch.object(paquet_auto.shutil, "which", return_value=None), \
                mock.patch.object(paquet_auto, "run_tests", side_effect=fake_run):
            runs, faulty, removals = paquet_auto.check_local_tests(
                pathlib.Path("."), _composition(), timeout=900, parallel=1,
                log=lambda _line: None)
        self.assertEqual((faulty, removals), ([], []))
        self.assertEqual(calls, [
            ("unité #1", ["tests.test_direct_1"]),
            ("unité #2", ["tests.test_direct_2"]),
            ("contrats", ["tests.test_contrat"])])
        self.assertTrue(all(run.green for run in runs))

    def test_select_explicite_ajoute_encore_les_voisins(self) -> None:
        calls = []
        neighbors = {1: [{"module": "tests.test_voisin", "reason": "carte",
                          "files": ["src/x.py"]}]}

        def fake_run(_worktree, label, modules, *, timeout, heavy=False,
                     wall=None):
            calls.append((label, list(modules)))
            return green(label)

        with mock.patch.object(
                paquet_auto, "unit_test_modules",
                side_effect=lambda _w, unit: ["tests.test_direct_%d" % unit.lot]), \
                mock.patch.object(paquet_auto, "contract_modules",
                                  return_value=[]), \
                mock.patch.object(paquet_auto.shutil, "which", return_value=None), \
                mock.patch.object(paquet_auto, "run_tests", side_effect=fake_run):
            paquet_auto.check_local_tests(
                pathlib.Path("."), _composition((1,)), timeout=900, parallel=1,
                select=lambda *_a: (neighbors, "carte simulée"),
                log=lambda _line: None)
        self.assertIn(("unité #1", ["tests.test_direct_1", "tests.test_voisin"]),
                      calls)


class AttenteCreneauTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="paquet-11540-",
                               dir=os.environ.get("TMPDIR"))
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        self.tmp = pathlib.Path(tmp)

    def test_run_tests_passe_ready_file_au_creneau_heavy(self) -> None:
        seen = {}

        def fake(cmd, *, cwd=None, wall=None, env=None, ready_file=None):
            seen.update(cmd=cmd, wall=wall, ready_file=ready_file)
            return subprocess.CompletedProcess(cmd, 0, b"OK\n", b"")

        with mock.patch.object(paquet_auto.shutil, "which",
                               return_value="/bin/ameesh"), \
                mock.patch.object(paquet_auto, "project_python",
                                  return_value="py"), \
                mock.patch.object(paquet_auto, "save_test_log",
                                  side_effect=lambda run: run), \
                mock.patch.object(paquet_auto, "run_walled",
                                  side_effect=fake):
            run = paquet_auto.run_tests(self.tmp, "unité #1", ["tests.test_x"],
                                        timeout=900, heavy=True, wall=120)
        self.assertTrue(run.green)
        self.assertEqual(seen["wall"], 120)
        self.assertIsNotNone(seen["ready_file"])
        cut = seen["cmd"].index("--")
        self.assertEqual(seen["cmd"][cut - 2:cut],
                         ["--ready-file", str(seen["ready_file"])])
        self.assertEqual(seen["cmd"][:4],
                         ["/bin/ameesh", "heavy", "--max-duration", "900s"])

    def test_run_walled_ne_compte_pas_l_attente_avant_le_fichier(self) -> None:
        ready = self.tmp / "pret"
        script = "sleep 1.2; : > \"$1\"; echo READY; exit 0"
        start = time.monotonic()
        proc = paquet_auto.run_walled(
            ["sh", "-c", script, "sh", str(ready)], cwd=self.tmp,
            env=dict(os.environ), wall=1, ready_file=ready)
        took = time.monotonic() - start
        self.assertIsNotNone(proc)
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"READY", proc.stdout)
        self.assertGreaterEqual(took, 1.2)
        self.assertLess(took, 5)

    def test_run_walled_borne_encore_apres_le_fichier(self) -> None:
        ready = self.tmp / "pret"
        script = ": > \"$1\"; sleep 30"
        start = time.monotonic()
        with mock.patch.object(paquet_auto, "WALL_GRACE_S", 1):
            proc = paquet_auto.run_walled(
                ["sh", "-c", script, "sh", str(ready)], cwd=self.tmp,
                env=dict(os.environ), wall=1, ready_file=ready)
        self.assertIsNone(proc)
        self.assertLess(time.monotonic() - start, 10)

    def test_heavy_ecrit_le_fichier_du_creneau(self) -> None:
        ready = self.tmp / "pret"
        cfg = types.SimpleNamespace(state_dir=str(self.tmp),
                                    max_heavy_suites=1,
                                    heavy_max_seconds=5)
        code = heavy.run(cfg, [sys.executable, "-c", "pass"], nice=0,
                         max_s=5, ready_file=str(ready))
        self.assertEqual(code, 0)
        self.assertTrue(ready.is_file())
        self.assertEqual(ready.read_text(encoding="utf-8").strip(), "0")

    def test_offload_argv_et_parse_portent_ready_file(self) -> None:
        argv = prevalidation.offload_argv(
            "vm", "echo ok", timeout=30, wait_timeout=20,
            snapshot="a" * 40, ready_file="/x/pret")
        self.assertEqual(argv[argv.index("--ready-file") + 1], "/x/pret")
        self.assertLess(argv.index("--snapshot"), argv.index("--ready-file"))
        self.assertLess(argv.index("--ready-file"), argv.index("--"))
        opts, rest = offload.parse(
            ["--ready-file", "/x/pret", "--", "echo", "ok"])
        self.assertEqual(opts["ready_file"], "/x/pret")
        self.assertEqual(rest, ["echo", "ok"])

    def test_offload_ecrit_ready_file_au_start_et_repousse_l_echeance(self) -> None:
        nonce = "ab" * 16
        result = {"job": "j-1", "outcome": "done", "exit": 0}
        result["mac"] = offload_shell.result_mac(nonce, result)
        shell = self.tmp / "shell.py"
        shell.write_text(
            "import sys, time\n"
            "prefix, nonce, payload = sys.argv[1:4]\n"
            "sys.stderr.write('%s%s session\\n' % (prefix, nonce))\n"
            "sys.stderr.write('%s%s job j-1\\n' % (prefix, nonce))\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.6)\n"
            "sys.stderr.write('%s%s start {\"job\": \"j-1\"}\\n' % (prefix, nonce))\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.4)\n"
            "sys.stderr.write('%s%s result %s\\n' % (prefix, nonce, payload))\n"
            "sys.stderr.flush()\n",
            encoding="utf-8")
        ready = self.tmp / "pret"

        class Remote:
            host = "vm"

            def argv(self, *_words):
                return [sys.executable, str(shell), offload_shell.PREFIX,
                        nonce, json.dumps(result)]

        start = time.monotonic()
        rc, got, job = offload.run_remote(
            Remote(), ["run"], deadline=time.monotonic() + 0.5,
            wait_budget=0.5, ready_file=str(ready))
        self.assertEqual(job, "j-1")
        self.assertEqual((got or {}).get("outcome"), "done")
        self.assertTrue(ready.is_file())
        self.assertGreaterEqual(time.monotonic() - start, 1.0)

    def test_run_tests_offloaded_transmet_ready_file(self) -> None:
        seen = {}

        def call(_worktree, _host, _script, **kwargs):
            seen.update(kwargs)
            self.assertTrue(pathlib.Path(kwargs["ready_file"]).parent.is_dir())
            return (subprocess.CompletedProcess([], 0, b"OK\n", b""), "green")

        with mock.patch.object(paquet_auto, "_offload_snapshot",
                               return_value="f" * 40), \
                mock.patch.object(paquet_auto, "save_test_log",
                                  side_effect=lambda run: run), \
                mock.patch.object(paquet_auto, "_offload_call", side_effect=call):
            paquet_auto.run_tests_offloaded(
                pathlib.Path("."), "unité #1", ["tests.test_a"],
                host="vm", timeout=300, wall=120)
        self.assertEqual(seen["wall"], 120)
        self.assertTrue(seen["ready_file"].endswith("creneau-pret"))


if __name__ == "__main__":
    unittest.main()
