# SPDX-License-Identifier: AGPL-3.0-only
"""#8533 — un contrat ne prend plus toute la borne de la passe.

Constat (auditeur, 29/11) : les contrats de h-03, h-05 et h-06 n'ont pas
conclu. Sur h-06, test_l161c_failures_realtime a tenu sa lane 879 s sans rendre
de code et 32 modules ne sont jamais partis ; sur h-05, test_6298_vm_probe a
fait de même 317 s. Isolés sur un hôte au repos, ces modules durent 90 s et
40 s. Hors de la fin de passe, le premier module recevait toute la borne : il
n'en reçoit plus qu'un tiers tant que d'autres attendent. La preuve dit aussi
où la série a tourné (déport #8437 ou composeur), ce que celles du 29/11 ne
pouvaient pas dire.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import packet_contract_proof as proof
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_8437_contrats_deportes import TOOLING, flow, reset_offload

_spec = importlib.util.spec_from_file_location(
    "parts_8533", Path(__file__).resolve().parents[1] / "scripts" / "test-parts.py")
parts = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = parts
_spec.loader.exec_module(parts)

HEAD, TREE, BASE = "a" * 40, "b" * 40, "c" * 40


class ModuleShareTest(unittest.TestCase):
    def test_a_module_gets_a_third_of_the_budget_while_others_wait(self):
        # h-06 : 879 s de borne, 48 modules après le premier, deux lanes.
        self.assertEqual(auto.contract_module_share(879, 48, 879, 2), 293)
        self.assertEqual(auto.contract_module_share(1200, 10, 1200, 1), 400)

    def test_the_last_module_to_start_keeps_the_remaining_time(self):
        self.assertEqual(auto.contract_module_share(600, 0, 879, 2), 600)

    def test_the_cap_never_goes_below_its_floor(self):
        self.assertEqual(auto.contract_module_share(300, 5, 300, 2),
                         auto.CONTRACT_MODULE_MIN_S)

    def test_the_tail_share_wins_when_it_is_shorter(self):
        tail = auto.contract_tail_share(150, 6, 1200, 2)
        self.assertLess(tail, 400)
        self.assertEqual(auto.contract_module_share(150, 6, 1200, 2), tail)


class HungModuleTest(unittest.TestCase):
    def test_a_module_that_never_returns_no_longer_starves_the_others(self):
        clock = [0.0]
        seen: list[tuple[str, int]] = []

        def execute(*args, **kwargs):
            module = args[2][0]
            seen.append((module, kwargs["timeout"]))
            if module == "tests.test_l161c_failures_realtime":
                # ne rend pas la main : coupé à sa borne
                clock[0] += kwargs["timeout"]
                return auto.TestRun("contrats", [module], None, "cut",
                                    kwargs["timeout"], timed_out=True)
            clock[0] += 10
            return auto.TestRun("contrats", [module], 0,
                                "Ran 1 test in 10s\n\nOK\n", 10.0)

        modules = ["tests.test_l161c_failures_realtime", "tests.test_a",
                   "tests.test_b", "tests.test_c"]
        with mock.patch.object(auto.time, "monotonic",
                               side_effect=lambda: clock[0]), \
                mock.patch.object(auto, "contract_order",
                                  side_effect=lambda _, names: names), \
                mock.patch.object(auto, "run_tests", side_effect=execute), \
                mock.patch.object(auto, "save_test_log",
                                  side_effect=lambda run: run):
            run = auto._local_contract_modules(Path("."), modules, end=879,
                                               parallel=1)

        # Avant #8533 : 879 s au premier, les trois autres jamais lancés.
        self.assertEqual(seen[0], ("tests.test_l161c_failures_realtime", 293))
        self.assertEqual([module for module, _ in seen], modules)
        hung = run.children[0]
        self.assertEqual(hung.share_cut, 293)
        self.assertIn("coupé par sa part (293 s)", hung.motive())
        self.assertTrue(all(child.green for child in run.children[1:]))
        self.assertFalse(any(child.not_started for child in run.children))


class ExecutorEvidenceTest(unittest.TestCase):
    def project(self, run):
        return proof.projection(auto.ContractPass(HEAD, TREE, run),
                                base=BASE, target="main")

    def green(self, module):
        return auto.TestRun("contrats", [module], 0, "Ran 1 test\n\nOK\n", 0.1)

    def test_a_local_pass_names_the_composer_host(self):
        run = auto.merge_contract_runs(["tests.test_a"], [self.green("tests.test_a")])
        run.local_host = "ameesh-agents-2"
        projected = self.project(run)
        self.assertEqual(projected["executor"], "local:ameesh-agents-2")
        self.assertNotIn("offload_refused", projected)

    def test_an_offloaded_pass_names_the_guest_host(self):
        run = auto.merge_contract_runs(["tests.test_a"], [self.green("tests.test_a")],
                                       "ameesh-agents-3")
        self.assertEqual(self.project(run)["executor"], "ameesh-agents-3")

    def test_a_refused_offload_says_so_and_stays_readable(self):
        run = auto.merge_contract_runs(["tests.test_a"], [self.green("tests.test_a")])
        run.local_host, run.offload_refused = "ameesh-agents-2", "ameesh-agents-3"
        note = proof.encode(auto.ContractPass(HEAD, TREE, run), base=BASE, target="main")
        value = json.loads(note[len(proof.MARK):])
        self.assertEqual((value["executor"], value["offload_refused"]),
                         ("local:ameesh-agents-2", "ameesh-agents-3"))
        item = {"events": [{"id": 1, "created_ts": 1.0, "note": note}]}
        self.assertEqual(proof.read(item, head=HEAD, tree=TREE, target="main"), value)

    def test_a_plain_series_carries_no_executor(self):
        self.assertNotIn("executor", self.project(self.green("tests.test_a")))



def _module(name, **methods):
    """Un module de test factice `tests.<name>` (une classe `T`)."""
    module = types.ModuleType("tests." + name)
    cls = type("T", (unittest.TestCase,), dict(methods, __module__=module.__name__))
    module.T = cls
    return cls


class LauncherModuleBoundTest(unittest.TestCase):
    """Le lanceur du guest (`test-parts.py run --module-timeout`)."""

    def run_suite(self, *classes, module_timeout=0.3):
        suite = unittest.TestSuite(
            unittest.TestLoader().loadTestsFromTestCase(cls) for cls in classes)
        result_cls = parts._result_class(None, {}, None, None, None, module_timeout)
        runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=result_cls)
        start = time.monotonic()
        return runner.run(suite), time.monotonic() - start

    def test_a_hung_module_is_skipped_and_the_next_module_runs(self):
        ran = []
        hung = _module("test_pendu",
                       test_1_pendu=lambda self: time.sleep(30),
                       test_2_suivant=lambda self: ran.append("pendu.2"))
        next_module = _module("test_suivant",
                              test_ok=lambda self: ran.append("suivant"))
        result, seconds = self.run_suite(hung, next_module)
        self.assertLess(seconds, 10)
        # interrompu puis sauté : non concluant, jamais rouge
        self.assertEqual((len(result.errors), len(result.failures)), (0, 0))
        self.assertEqual(len(result.skipped), 2)
        self.assertTrue(all("au-delà de sa part" in why for _, why in result.skipped))
        self.assertEqual(ran, ["suivant"])
        self.assertEqual(result.comptes["saute"], 2)

    def test_without_the_option_nothing_is_bounded(self):
        quick = _module("test_rapide", test_ok=lambda self: time.sleep(0.05))
        result, _ = self.run_suite(quick, module_timeout=None)
        self.assertEqual((result.testsRun, len(result.skipped)), (1, 0))

    def test_run_offers_the_option(self):
        out = subprocess.run([sys.executable, parts.__file__, "run", "--help"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("--module-timeout", out.stdout)


class OffloadedModuleBoundTest(unittest.TestCase):
    """cx2 (#237724) : le job déporté borne aussi chaque module."""

    def setUp(self):
        reset_offload()
        self.addCleanup(reset_offload)
        for patch in (mock.patch.object(auto, "_TOOLING", TOOLING),
                      mock.patch.object(auto, "save_test_log", side_effect=lambda run: run),
                      mock.patch.object(auto, "_offload_snapshot", return_value="f" * 40),
                      mock.patch.object(auto, "git", return_value=subprocess.CompletedProcess(
                          [], 0, b"a" * 40, b""))):
            patch.start()
            self.addCleanup(patch.stop)

    def call(self, modules, budget):
        proc = subprocess.CompletedProcess(
            [], 0, flow(*[(m.removeprefix("tests."), m + ".T.test_1", "succes")
                          for m in modules]).encode(), b"")
        with mock.patch.object(auto, "_offload_call",
                               return_value=(proc, "green")) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            auto.offload_contract_flow(Path("."), modules,
                                       end=time.monotonic() + budget,
                                       host="ameesh-agents-3", parallel=2)
        return call.call_args.args[2]

    def test_the_guest_job_carries_the_module_share(self):
        script = self.call(["tests.test_a", "tests.test_b"], 880)
        self.assertRegex(script, r" --parallel 2 --module-timeout 29[23] --flow ")

    def test_a_single_module_keeps_the_whole_bound(self):
        self.assertNotIn("--module-timeout", self.call(["tests.test_a"], 880))


class OffloadChoiceTest(unittest.TestCase):
    """mesh-design (#237719) : le choix de déport est toujours écrit."""

    def setUp(self):
        reset_offload()
        self.addCleanup(reset_offload)

    def choose(self, tooling, which="/bin/ameesh"):
        out = io.StringIO()
        with mock.patch.object(auto.shutil, "which", return_value=which), \
                mock.patch.dict(auto.os.environ, {auto.OFFLOAD_ENV: ""}), \
                contextlib.redirect_stdout(out):
            host = auto.offload_host(tooling)
        return host, out.getvalue(), auto._OFFLOAD["why"]

    def test_an_early_return_says_why(self):
        cases = [
            (auto.Tooling(project="ameesh"), "/bin/ameesh",
             "aucun hôte admis dans le bloc prevalidation de ameesh"),
            (auto.Tooling(), "/bin/ameesh", "aucun projet"),
            (TOOLING, None, "ameesh absent du PATH"),
        ]
        for tooling, which, why in cases:
            reset_offload()
            host, printed, recorded = self.choose(tooling, which)
            self.assertEqual(host, "")
            self.assertIn("déport des séries heavy : local (" + why, printed)
            self.assertTrue(recorded.startswith("local (" + why), recorded)

    def test_the_choice_reaches_the_evidence(self):
        run = auto.merge_contract_runs(["tests.test_a"], [
            auto.TestRun("contrats", ["tests.test_a"], 0, "Ran 1 test\n\nOK\n", 0.1)])
        run.local_host = "ameesh-agents-2"
        run.offload_choice = "local (ameesh absent du PATH (/usr/bin:/bin))"
        projected = proof.projection(auto.ContractPass(HEAD, TREE, run),
                                     base=BASE, target="main")
        self.assertEqual(projected["offload"], run.offload_choice)


if __name__ == "__main__":
    unittest.main()
