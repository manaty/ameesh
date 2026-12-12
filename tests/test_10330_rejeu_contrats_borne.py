# SPDX-License-Identifier: AGPL-3.0-only
"""#10330 — un déport de contrats refusé ne consomme pas la borne du rejeu.

Constat (auditeur, 12/12) : au paquet h-05 (#10297, 11/12), le job de contrats
part vers ameesh-agents-3, attend son créneau puis est refusé
(`offload_refused`) ; le rejeu local reçoit alors `end - attente`, soit 766 s
au lieu des 976 s du job déporté. `contract_module_share` calcule la part de
chaque module sur cette borne réduite (255 s au lieu de 325 s) et coupe les
modules longs (`test_503_agent_host`, `test_l161c_failures_realtime`) : les
séries de contrats ne concluent pas.

Le correctif rend l'attente au rejeu local, plafonnée à un quart de la borne :
un refus tardif ne double pas la passe de contrats (borne partagée, #6182).
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_8437_contrats_deportes import TOOLING, reset_offload


class RefusedOffloadReplayBoundTest(unittest.TestCase):
    """Le rejeu local récupère l'attente du refus, dans une limite bornée."""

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

    def local(self, worktree, modules, *, end, parallel):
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
        return now[0], local.call_args.kwargs["end"]

    def test_a_refusal_after_n_seconds_gives_the_full_offload_bound(self):
        # h-05 : 210 s d'attente sur une borne de 976 s ; l'attente est sous
        # le plafond, le rejeu garde donc les 976 s entières.
        waited, replay_end = self.replay(budget=976.0, wait=210.0)
        self.assertEqual(waited, 210.0)
        self.assertEqual(replay_end, 1186.0)
        self.assertEqual(replay_end - waited, 976.0)

    def test_a_late_refusal_is_given_back_up_to_the_declared_cap(self):
        # Refus juste avant la fin : rendre les 970 s doublerait la passe
        # (1946 s). Le plafond est le quart de la borne, soit 244 s.
        waited, replay_end = self.replay(budget=976.0, wait=970.0)
        cap = 976.0 / auto.CONTRACT_REFUSAL_GIVEBACK_DIVISOR
        self.assertEqual(cap, 244.0)
        self.assertEqual(waited, 970.0)
        self.assertEqual(replay_end, 976.0 + cap)
        self.assertLessEqual(replay_end, 976.0 + cap)
        self.assertEqual(replay_end - waited, 250.0)


if __name__ == "__main__":
    unittest.main()
