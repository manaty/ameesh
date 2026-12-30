# SPDX-License-Identifier: AGPL-3.0-only
"""#11527 — une série déportée rend son résultat au lieu d'un bail gardé.

h-20261230-08 : les séries des unités #11503 et #11521, déportées sur
ameesh-agents-3, sont parties avec `--timeout` 1200 s (plafond de la série)
pour une attente du client de 321 s et 226 s (borne murale moins
`OFFLOAD_WALL_GRACE_S`). Le client annulait donc toujours le premier, coupait
la session aussitôt l'annulation acquittée, et le résultat que le guest émet
en s'arrêtant ne revenait jamais : « no result proving the end of job …;
lease kept until it expires », 0 module direct joué jusqu'au bout.

Deux témoins : le job du guest est borné sous l'attente du client
(`offload_series_limit`), et une annulation acquittée attend, bornée, le
résultat du guest avant de fermer la session (`run_remote`).
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from ameesh import offload  # noqa: E402
from ameesh.platform import offload_shell  # noqa: E402

SCRIPT = REPO / "scripts" / "paquet-auto.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("test_11527_paquet_auto", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_11527_paquet_auto"] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script()


class SeriesLimitTest(unittest.TestCase):
    """Le job du guest finit avant l'annulation du client."""

    def test_the_guest_limit_ends_before_the_client_cancels(self):
        # h-20261230-08, unité #11503 : borne murale 336 s, plafond 1200 s
        limit = paquet_auto.offload_series_limit(1200, 336)
        client_wait = 336 - paquet_auto.OFFLOAD_WALL_GRACE_S
        self.assertLess(limit, client_wait)
        self.assertLessEqual(limit, client_wait - paquet_auto.OFFLOAD_SERIES_MARGIN_S)

    def test_the_series_cap_still_applies(self):
        self.assertEqual(paquet_auto.offload_series_limit(300, 900), 300)

    def test_a_tiny_wall_keeps_one_second(self):
        self.assertEqual(paquet_auto.offload_series_limit(1200, 10), 1)

    def test_run_tests_offloaded_passes_the_bounded_limit(self):
        proc = subprocess.CompletedProcess([], 0, b"OK\n", b"")
        with mock.patch.object(paquet_auto, "_offload_snapshot",
                               return_value="f" * 40), \
                mock.patch.object(paquet_auto, "save_test_log",
                                  side_effect=lambda run: run), \
                mock.patch.object(paquet_auto, "_offload_call",
                                  return_value=(proc, "green")) as call:
            paquet_auto.run_tests_offloaded(
                pathlib.Path("."), "unité #11503", ["tests.test_a"],
                host="ameesh-agents-3", timeout=1200, wall=336)
        self.assertEqual(call.call_args.kwargs["timeout"],
                         paquet_auto.offload_series_limit(1200, 336))
        self.assertEqual(call.call_args.kwargs["wall"], 336)


class CancelAwaitsResultTest(unittest.TestCase):
    """Une annulation acquittée laisse au guest le temps de rendre sa preuve."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="t11527-",
                                    dir=os.environ.get("TMPDIR") or None)
        self.flag = os.path.join(self.tmp, "cancel")
        self.nonce = "ef" * 16
        # le shell factice : session, job, puis le résultat une demi-seconde
        # après l'annulation (le guest tue le job, puis émet) ; un SIGTERM
        # le tue sans résultat, comme une session coupée
        self.shell = os.path.join(self.tmp, "fake-shell.py")
        with open(self.shell, "w") as fh:
            fh.write(textwrap.dedent('''\
                import os, sys, time
                prefix, nonce, flag, result = sys.argv[1:5]
                sys.stderr.write("%s%s session\\n" % (prefix, nonce))
                sys.stderr.write("%s%s job j-1\\n" % (prefix, nonce))
                sys.stderr.flush()
                while not os.path.exists(flag):
                    time.sleep(0.05)
                time.sleep(0.5)
                sys.stderr.write("%s%s result %s\\n" % (prefix, nonce, result))
                sys.stderr.flush()
                '''))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def remote(self):
        test = self

        class Remote:
            host = "ameesh-agents-3"

            def argv(self, *_words):
                return [sys.executable, "-I", test.shell, offload_shell.PREFIX,
                        test.nonce, test.flag, json.dumps(test.result())]

            def cancel(self, job, *, timeout=0):
                open(test.flag, "w").close()
                return True

        return Remote()

    def result(self):
        result = {"job": "j-1", "outcome": "cancelled", "exit": None,
                  "reason": "cancel requested"}
        result["mac"] = offload_shell.result_mac(self.nonce, result)
        return result

    def test_an_acknowledged_cancel_waits_for_the_guest_result(self):
        remote = self.remote()
        guard = offload._GuestAdmission("ameesh-agents-3", remote=remote, state={})
        # bail admis, renouvelé : seule l'échéance du client coupe le job
        guard.admitted = True
        guard._last_ok = time.monotonic() + 3600
        started = time.monotonic()
        rc, result, job = offload.run_remote(
            remote, ["run"], deadline=time.monotonic() + 1.0, wait_budget=1,
            guard=guard, job_state=guard.state)
        self.assertEqual(job, "j-1")
        self.assertEqual(result["outcome"], "timeout")
        # la preuve de fin est arrivée : `__exit__` rendra le bail
        self.assertTrue(guard.state.get("result_seen"), guard.state)
        self.assertLess(time.monotonic() - started, 1.0 + 2 * offload.RESULT_GRACE_S)

    def test_an_unacknowledged_cancel_does_not_wait(self):
        remote = self.remote()
        remote.cancel = lambda job, *, timeout=0: False
        started = time.monotonic()
        rc, result, job = offload.run_remote(
            remote, ["run"], deadline=time.monotonic() + 1.0, wait_budget=1)
        self.assertEqual(result["outcome"], "timeout")
        self.assertLess(time.monotonic() - started, 1.0 + offload.RESULT_GRACE_S)


if __name__ == "__main__":
    unittest.main()
