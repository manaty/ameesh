# SPDX-License-Identifier: AGPL-3.0-only
"""#10330 — un déport de contrats refusé ne consomme pas la borne du rejeu.

Constat (auditeur, 12/12) : au paquet h-05 (#10297, 11/12), le job de contrats
part vers ameesh-agents-3, attend son créneau puis est refusé
(`offload_refused`) ; le rejeu local reçoit alors `end - attente`, soit 766 s
au lieu des 976 s du job déporté. `contract_module_share` calcule la part de
chaque module sur cette borne réduite (255 s au lieu de 325 s) et coupe les
modules longs (`test_503_agent_host`, `test_l161c_failures_realtime`) : les
séries de contrats ne concluent pas.

Le correctif laisse au rejeu local la borne pleine pour calculer les parts de
ses modules, sans prolonger l'échéance de la passe : un refus tardif reste
dans la borne canon (contracts_timeout_seconds / --contracts-budget, #6182).
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_8437_contrats_deportes import TOOLING, reset_offload


class RefusedOffloadReplayBoundTest(unittest.TestCase):
    """Le rejeu local garde les parts du déport sans dépasser l'échéance."""

    MODULES = ["tests.test_a", "tests.test_b"]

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

    def local(self, worktree, modules, *, end, parallel, cap_budget=None):
        return auto.merge_contract_runs(modules, [
            auto.TestRun("contrats " + module, [module], 0,
                         "Ran 1 test\n\nOK\n", 0.1) for module in modules])

    def replay(self, *, budget, wait):
        """Un refus après `wait` s, sous une borne de `budget` s.

        Horloge simulée : le rejeu part à `wait` et rend la borne reçue.
        """
        clock = mock.Mock()
        now = [0.0]
        clock.monotonic.side_effect = lambda: now[0]
        # #10657 : l'échéance du déport lit aussi l'horloge murale
        clock.time.side_effect = lambda: 1_800_000_000.0 + now[0]

        def refuse(*args, **kwargs):
            now[0] += wait
            return (subprocess.CompletedProcess(
                [], 75, b"",
                b"ameesh offload: VM unreachable or refused; no fallback\n"),
                "no-vm")

        with mock.patch.object(auto, "time", clock), \
                mock.patch.object(auto, "_offload_call", side_effect=refuse), \
                mock.patch.object(auto, "_local_contract_modules",
                                  side_effect=self.local) as local:
            auto.run_offloaded_contracts(
                Path("."), self.MODULES, end=budget, parallel=1,
                host="ameesh-agents-3", tooling=TOOLING)
        return (now[0], local.call_args.kwargs["end"],
                local.call_args.kwargs["cap_budget"])

    def test_an_early_refusal_keeps_the_full_module_share_budget(self):
        # h-05 : 210 s d'attente sur une borne de 976 s ; le rejeu garde les
        # 976 s pour calculer les parts, sans prolonger l'échéance.
        waited, replay_end, cap_budget = self.replay(budget=976.0, wait=210.0)
        self.assertEqual(waited, 210.0)
        self.assertEqual(replay_end, 976.0)
        self.assertEqual(cap_budget, 976.0)

    def test_a_late_refusal_does_not_extend_the_global_bound(self):
        # Refus juste avant la fin : le rejeu ne rend pas les 970 s, il reste
        # sous l'échéance globale de 976 s (la passe ne double pas, #6182).
        waited, replay_end, cap_budget = self.replay(budget=976.0, wait=970.0)
        self.assertEqual(waited, 970.0)
        self.assertEqual(replay_end, 976.0)
        self.assertEqual(cap_budget, 976.0)
        self.assertLessEqual(replay_end, 976.0)

    def test_the_guest_job_gets_only_the_remaining_bound(self):
        # Le plan et l'instantané partagent la borne : dix secondes consommées
        # avant l'appel laissent 966 s au job déporté, pas 976.
        clock = mock.Mock()
        now = [0.0]
        clock.monotonic.side_effect = lambda: now[0]
        # #10657 : l'échéance du déport lit aussi l'horloge murale
        clock.time.side_effect = lambda: 1_800_000_000.0 + now[0]
        calls = []

        def snapshot(*args, **kwargs):
            now[0] += 10.0
            return "f" * 40

        def call(*args, **kwargs):
            calls.append(kwargs)
            return (subprocess.CompletedProcess(
                [], 75, b"",
                b"ameesh offload: VM unreachable or refused; no fallback\n"),
                "no-vm")

        with mock.patch.object(auto, "time", clock), \
                mock.patch.object(auto, "_offload_snapshot", side_effect=snapshot), \
                mock.patch.object(auto, "_offload_call", side_effect=call), \
                mock.patch.object(auto, "_local_contract_modules",
                                  side_effect=self.local):
            auto.run_offloaded_contracts(
                Path("."), self.MODULES, end=976.0, parallel=1,
                host="ameesh-agents-3", tooling=TOOLING)
        self.assertEqual(calls[0]["wall"], 966)
        self.assertLessEqual(calls[0]["wall"], 976.0)

    def test_the_replay_module_share_uses_the_full_budget_under_end(self):
        # L'attente ne rétrécit pas la part du module (325 s = 976 / 3), mais
        # le mur reste borné par l'échéance (766 s) : la passe ne prolonge
        # rien.
        clock = mock.Mock()
        now = [210.0]
        clock.monotonic.side_effect = lambda: now[0]
        # #10657 : l'échéance du déport lit aussi l'horloge murale
        clock.time.side_effect = lambda: 1_800_000_000.0 + now[0]
        calls = []

        def fake_run_tests(worktree, label, modules, *, timeout, heavy, wall,
                           failfast, offload, deadline=None):
            calls.append((timeout, wall))
            return auto.TestRun(label, modules, 0, "Ran 1 test\n\nOK\n", 0.0)

        with mock.patch.object(auto, "time", clock), \
                mock.patch.object(auto, "contract_order",
                                  side_effect=lambda worktree, modules: list(modules)), \
                mock.patch.object(auto, "run_tests", side_effect=fake_run_tests):
            auto._local_contract_modules(
                Path("."), list(self.MODULES), end=976.0, parallel=1,
                cap_budget=976.0)
        self.assertEqual(calls[0], (325, 766))
        self.assertTrue(all(wall <= 766 for _timeout, wall in calls))


if __name__ == "__main__":
    unittest.main()
