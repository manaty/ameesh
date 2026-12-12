# SPDX-License-Identifier: AGPL-3.0-only
"""#10330 — un déport de contrats refusé ne consomme pas la borne du rejeu.

Constat (auditeur, 12/12) : au paquet h-05 (#10297, 11/12), le job de contrats
part vers ameesh-agents-3, attend son créneau puis est refusé
(`offload_refused`) ; le rejeu local reçoit alors `end - attente`, soit 766 s
au lieu des 976 s du job déporté. `contract_module_share` calcule la part de
chaque module sur cette borne réduite (255 s au lieu de 325 s) et coupe les
modules longs (`test_503_agent_host`, `test_l161c_failures_realtime`) : les
séries de contrats ne concluent pas.

Le correctif : le rejeu local part de la borne pleine du déport ; le temps
passé avant le refus n'en est plus déduit.
"""
from __future__ import annotations

import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_8437_contrats_deportes import TOOLING, reset_offload


class RefusedOffloadReplayBoundTest(unittest.TestCase):
    """Le rejeu local reçoit la borne entière du job déporté refusé."""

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

    def refused(self, wait):
        """Un job refusé après `wait` secondes (aucun fallback local)."""
        def refuse(*args, **kwargs):
            wait()
            return (subprocess.CompletedProcess(
                [], 75, b"",
                b"ameesh offload: VM unreachable or refused; no fallback\n"),
                "no-vm")
        return refuse

    def test_a_refusal_after_n_seconds_gives_the_full_offload_bound(self):
        clock = mock.Mock()
        now = [0.0]
        clock.monotonic.side_effect = lambda: now[0]

        def wait():
            now[0] += 210.0  # l'attente du créneau, puis le refus (h-05)

        with mock.patch.object(auto, "time", clock), \
                mock.patch.object(auto, "_offload_call", side_effect=self.refused(wait)), \
                mock.patch.object(auto, "_local_contract_modules",
                                  side_effect=self.local) as local:
            auto.run_offloaded_contracts(
                Path("."), self.MODULES, end=976.0, parallel=1,
                host="ameesh-agents-3", tooling=TOOLING)

        replay_end = local.call_args.kwargs["end"]
        # le rejeu part à 210 s et garde les 976 s du job déporté : 1186
        self.assertEqual(now[0], 210.0)
        self.assertEqual(replay_end, 1186.0)
        self.assertEqual(replay_end - now[0], 976.0)

    def test_a_real_refusal_is_given_back_before_the_local_replay(self):
        original_end = time.monotonic() + 600
        wait = [0.0]

        def refuse(*args, **kwargs):
            start = time.monotonic()
            time.sleep(0.2)
            wait[0] = time.monotonic() - start
            return (subprocess.CompletedProcess(
                [], 75, b"", b"ameesh offload: VM unreachable; no fallback\n"),
                "no-vm")

        with mock.patch.object(auto, "_offload_call", side_effect=refuse), \
                mock.patch.object(auto, "_local_contract_modules",
                                  side_effect=self.local) as local:
            run = auto.run_offloaded_contracts(
                Path("."), self.MODULES, end=original_end, parallel=1,
                host="ameesh-agents-3", tooling=TOOLING)

        replay_end = local.call_args.kwargs["end"]
        # sans #10330 : replay_end resterait original_end (600 s moins l'attente)
        self.assertGreaterEqual(replay_end - original_end, wait[0] - 0.05)
        self.assertGreaterEqual(replay_end - time.monotonic(), 599.5)
        self.assertEqual(run.offload_refused, "ameesh-agents-3")
        self.assertTrue(run.green)


if __name__ == "__main__":
    unittest.main()
