# SPDX-License-Identifier: AGPL-3.0-only
"""#8465 : un tour de courrier lancé sur un lot solde la dette de son réveil.

Suite de #8458 : `_settle_lot_wake(launched=True)` n'était appelé que pour un
tour choisi par `_lot_wake_spec`. Quand le réveil compté n'avait pas lancé son
harnais (dette `wake_pending`), un courrier qui ouvrait ensuite un tour dans la
session du même lot laissait la dette due, et la passe suivante rejouait un
réveil hors délai de repos. Postgres réel ; faux harnais.
"""
from __future__ import annotations

import os
import time
from unittest import mock

from ameesh import mail, registry, storage, work
from ameesh.runner import AgentWorker, Runner

from .support import FAKEBIN
from .test_l165c_sessions_par_lot import _FORCE, _Base

PRESSION = {"blocked": True, "critical": False,
            "breaches": [{"key": "max_load", "label": "load",
                          "value": 40.0, "limit": 12.0}]}


class DetteReveilCourrierTest(_Base):
    def _worker(self, name):
        runner = Runner(self.cfg, self.db, once=True)
        self.register(name, "claude", cwd=self._cwd(name))
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        worker.last_activity = time.monotonic() - 10_000   # au repos
        worker.nudged = True
        self.addCleanup(worker.watchdog_stop.set)
        self.addCleanup(worker._forget_wake_claim)
        return worker

    def _env(self):
        return mock.patch.dict(os.environ, {
            "AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
            "AMEESH_SESSION_STORE_CHECK": "0",
            "AMEESH_TEST_NEW_SESSION": "sess-8465"})

    def _session_sur(self, worker, lot):
        self.assertTrue(storage.of(self.db).operations.set_session_work_item(
            worker.name, worker.runner.runner_id, worker.epoch, str(lot)))
        worker.agent = registry.get(self.db, worker.name)

    def _lot(self, name):
        return work.add(self.db, title="à faire", assignee=name, force=_FORCE)["id"]

    def choix(self, worker):
        worker._lot_wake_checked = float("-inf")
        worker._scheduled_wake_checked = float("-inf")
        return worker._pick_for_turn()

    def dette(self, name):
        return {str(r["id"]): r for r in self.st.pending_lot_wakes(name)}

    def _refuse_par_pression(self, worker, spec):
        with self._env(), \
                mock.patch.object(worker.runner, "host_pressure", return_value=PRESSION):
            self.assertFalse(worker.run_turn(spec))

    def _courrier(self, worker, lot):
        mail.send(self.db, "orch", worker.name, "reprends le lot",
                  work_item_id=str(lot))
        with mock.patch.object(worker, "mail_batch", return_value=0.0):
            spec = self.choix(worker)
        self.assertIsNotNone(spec, "le courrier dû ouvre un tour")
        self.assertFalse(spec.get("lot_wake"), "le courrier n'est pas un réveil de lot")
        return spec

    def test_tour_de_courrier_lance_sur_le_lot_solde_sa_dette(self):
        name = "t8465a"
        worker = self._worker(name)
        lot = self._lot(name)
        self._session_sur(worker, lot)
        premier = self.choix(worker)
        self.assertEqual((premier["kind"], premier["lot"]), ("idle", str(lot)))
        self.assertTrue(premier.get("lot_wake"))
        self._refuse_par_pression(worker, premier)
        self.assertIn(str(lot), self.dette(name), "réveil compté, dette posée")

        spec = self._courrier(worker, lot)
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertEqual(self.dette(name), {},
                         "le tour de courrier lancé sur le lot solde la dette")
        self.assertEqual(self.st.listing(name)[0]["wakes"], 1,
                         "la dette soldée ne recompte pas le réveil")

    def test_tour_de_courrier_non_lance_ne_solde_pas_la_dette(self):
        name = "t8465b"
        worker = self._worker(name)
        lot = self._lot(name)
        self._session_sur(worker, lot)
        premier = self.choix(worker)
        self._refuse_par_pression(worker, premier)
        self.assertIn(str(lot), self.dette(name))

        spec = self._courrier(worker, lot)
        self._refuse_par_pression(worker, spec)
        self.assertIn(str(lot), self.dette(name),
                      "un tour non lancé ne solde pas la dette")

    def test_le_courrier_ne_solde_pas_la_dette_d_un_autre_lot(self):
        name = "t8465c"
        worker = self._worker(name)
        a = self._lot(name)
        self._session_sur(worker, a)
        b = self._lot(name)
        self.st.note_wake(name, b, None)   # réveil compté sur l'autre lot
        self.assertIn(str(b), self.dette(name))

        spec = self._courrier(worker, a)
        with self._env():
            self.assertTrue(worker.run_turn(spec))
        self.assertEqual(set(self.dette(name)), {str(b)},
                         "seule la dette du lot du tour est soldée")
