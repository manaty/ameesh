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

import json
import unittest
from pathlib import Path
from unittest import mock

from ameesh import packet_contract_proof as proof
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto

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


if __name__ == "__main__":
    unittest.main()
