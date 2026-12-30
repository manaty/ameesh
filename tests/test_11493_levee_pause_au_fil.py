# SPDX-License-Identifier: AGPL-3.0-only
"""#11493 : la levée d'une pause de l'exécuteur se lit là où la pause s'est lue.

Le 29/12, le bureau n'a été bloqué que 34 s (12:22:11 → 12:22:45, compte
invalide pendant un changement de venv), mais tout le monde l'a cru en pause
jusqu'à 16:10 : le fil portait « Account configuration error … No turn until
… » et la levée n'était écrite que dans le journal local de l'hôte. Témoin :
pause puis levée par le même exécuteur ; l'agent repasse `idle` et le fil dit la levée ; une levée par un nouvel
exécuteur (pause posée par le précédent) la dit aussi.
"""
from __future__ import annotations

import dataclasses
import os
from unittest import mock

from ameesh import accounts, registry
from ameesh.runner import AgentWorker, Runner

from .support import PgTestCase
from .test_l30_accounts import _dossier


class LeveePauseAuFilTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        for table in ("account_active", "account_holds", "account_switches",
                      "quota_gauge_readings", "account_identities"):
            self.db.execute("DELETE FROM %s" % table)
        self.comptes = [
            {"name": nom, "path": _dossier(os.path.join(self.tmp, "comptes", nom),
                                           creds="auth.json"),
             "max_concurrent": 0, "min_start_gap_s": 0}
            for nom in ("codex-1", "codex-2")]
        self.cfg = dataclasses.replace(self.cfg, accounts={"codex": self.comptes},
                                       budget_usd_per_hour=10.0,
                                       budget_check_interval=0.0)
        self.register("ouvrier", "codex", cwd=self.tmp)

    def _worker(self) -> AgentWorker:
        runner = Runner(self.cfg, self.db, once=True)
        lease = registry.claim(self.db, "ouvrier", runner.runner_id, 3600)
        worker = AgentWorker(runner, registry.get(self.db, "ouvrier"), lease)
        worker._fil_note = mock.Mock()
        return worker

    def _casse(self, mode: int) -> None:
        for compte in self.comptes:
            os.chmod(compte["path"], mode)

    @staticmethod
    def _notes(worker) -> list[str]:
        return [c.args[0] for c in worker._fil_note.call_args_list]

    def test_pause_puis_levee_par_le_meme_executeur(self):
        worker = self._worker()
        self._casse(0o755)
        self.assertFalse(worker.budget_ok())
        self.assertEqual(registry.get(self.db, "ouvrier")["status"], "blocked")
        self.assertTrue(any(n.startswith("Account configuration error")
                            for n in self._notes(worker)), self._notes(worker))

        self._casse(0o700)
        # comme la sélection du tour, qui relit la ligne avant la garde
        worker.agent = registry.get(self.db, "ouvrier")
        self.assertTrue(worker.budget_ok())
        ligne = registry.get(self.db, "ouvrier")
        self.assertEqual((ligne["status"], ligne["status_text"]), ("idle", ""))
        levees = [n for n in self._notes(worker) if n.startswith("Pause lifted")]
        self.assertEqual(len(levees), 1, self._notes(worker))
        self.assertIn(accounts.CONFIG_BLOCK_PREFIX + "no valid codex account", levees[0])
        # une seule levée : le sondage suivant n'en écrit pas d'autre
        self.assertTrue(worker.budget_ok())
        self.assertEqual(len([n for n in self._notes(worker)
                              if n.startswith("Pause lifted")]), 1)

    def test_levee_par_un_nouvel_executeur(self):
        """Le cas du bureau : l'ancien processus pose la pause et s'arrête,
        le nouveau la lève."""
        self._casse(0o755)
        ancien = self._worker()
        self.assertFalse(ancien.budget_ok())
        registry.release(self.db, "ouvrier", ancien.runner.runner_id, ancien.epoch)

        self._casse(0o700)
        nouveau = self._worker()
        self.assertTrue(nouveau.budget_ok())
        self.assertEqual(registry.get(self.db, "ouvrier")["status"], "idle")
        self.assertTrue(any(n.startswith("Pause lifted") for n in self._notes(nouveau)),
                        self._notes(nouveau))
