# SPDX-License-Identifier: AGPL-3.0-only
"""#10165 — une session de rôle ne réécrit pas la branche, le gel ou l'état
d'un lot qui a sa propre session.

Constat (#10122) : la session du lot gèle 0bc0d14, est mise de côté pour un
courrier de rôle ; la session de rôle (`ameesh work branch`) rattache une autre
branche au lot, d'où `freeze-not-head`, travail refait et risque de publier une
tête non relue.

Correctif : le runner exporte le lot de la session (`AMEESH_SESSION_LOT`,
vide = session de rôle) ; les écritures `branch`/`frozen`/`move` sont refusées
depuis une session de rôle sur un lot dont l'agent a une session dédiée (active
ou mise de côté). Un lot `validated` dont le gel a été relu ne change plus de
branche, même depuis sa propre session.
"""
from __future__ import annotations

import os
import shlex
import sys
import time
import unittest
from unittest import mock

from ameesh import mail, registry, storage, watch, work
from ameesh.runner import AgentWorker

from .support import FAKEBIN, SRC
from .test_l165c_sessions_par_lot import _Base, _FORCE


class _Dedicated(_Base):
    """Un agent, un lot en build et sa session mise de côté."""

    def dedicated(self, name="dev1") -> int:
        runner, lease = self.bail(name)
        ident = work.add(self.db, title="lot de " + name, assignee=name,
                         force=_FORCE)["id"]
        work.move(self.db, ident, "build", actor=name)
        epoch = lease["lease_epoch"]
        session = "sess-%d" % ident
        storage.of(self.db).operations.set_session_work_item(
            name, runner.runner_id, epoch, str(ident))
        registry.set_session(self.db, name, session, None, harness="claude", cwd="/w")
        out = storage.of(self.db).lot_sessions.switch(
            name, runner.runner_id, epoch, to_lot=None, harness="claude",
            account=None, cwd="/w", current=session)
        self.assertEqual(out, {"resumed": None, "parked": session,
                               "discarded": None, "discard_reason": None})
        self.assertIsNone(registry.get(self.db, name)["session_work_item"])
        return ident

    def role_env(self, name: str):
        return mock.patch.dict(os.environ, {"AGENT_MAIL_NAME": name,
                                            work.SESSION_LOT_ENV: ""})


class RoleSessionWriteTest(_Dedicated):
    def test_session_de_role_refuse_branche_gel_et_move(self):
        ident = self.dedicated("dev1")
        # une branche existe déjà : le détachement doit être refusé par la
        # garde de session, pas par « lot sans branche ».
        with mock.patch.dict(os.environ, {
                "AGENT_MAIL_NAME": "dev1",
                work.SESSION_LOT_ENV: str(ident)}):
            work.set_branch(self.db, ident, "lot/10165-origine")
        with self.role_env("dev1"):
            with self.assertRaisesRegex(work.WorkError, "role session of dev1"):
                work.set_branch(self.db, ident, "lot/10165-role")
            with self.assertRaisesRegex(work.WorkError, "role session of dev1"):
                work.move(self.db, ident, "qa", actor="dev1")
            with self.assertRaisesRegex(work.WorkError, "role session of dev1"):
                work.milestone(self.db, ident, "frozen", sha="a" * 40,
                               actor="dev1")
            with self.assertRaisesRegex(work.WorkError, "role session of dev1"):
                work.detach_branch(self.db, ident, reason="test")
        self.assertEqual(work.get(self.db, ident)["branch"], "lot/10165-origine")
        self.assertEqual(work.get(self.db, ident)["state"], "build")
        self.assertFalse([m for m in work.milestones(self.db, ident)
                          if m["kind"] == "frozen"])

    def test_session_du_lot_ecrit_branche_et_etat(self):
        ident = self.dedicated("dev2")
        with mock.patch.dict(os.environ, {"AGENT_MAIL_NAME": "dev2",
                                          work.SESSION_LOT_ENV: str(ident)}):
            row = work.set_branch(self.db, ident, "lot/10165-lot")
            self.assertEqual(row["branch"], "lot/10165-lot")
            row = work.move(self.db, ident, "qa", actor="dev2")
            self.assertEqual(row["state"], "qa")
            self.assertEqual(work.role_session_write_refusal(
                self.db, work.get(self.db, ident), "freeze"), "")

    def test_assign_avec_branche_refuse_avant_l_attribution(self):
        """La branche d'une attribution est refusée AVANT l'écriture du
        titulaire : jamais un lot assigné dont la branche a été refusée."""
        ident = self.dedicated("dev8")
        self.bail("dev9")
        with self.role_env("dev8"):
            with self.assertRaisesRegex(work.WorkError, "role session of dev8"):
                work.assign(self.db, ident, "dev9", branch="lot/10165-x",
                            actor="dev8")
        self.assertEqual(work.get(self.db, ident)["assignee"], "dev8")
        self.assertIsNone(work.get(self.db, ident)["branch"])

    def test_session_de_role_sans_session_propre_ne_bloque_rien(self):
        """Un devoir de rôle écrit un lot que l'agent ne porte pas : permis."""
        self.bail("dev3")
        ident = work.add(self.db, title="lot libre", assignee="dev3",
                         force=_FORCE)["id"]
        with self.role_env("dev3"):
            row = work.set_branch(self.db, ident, "lot/10165-libre")
        self.assertEqual(row["branch"], "lot/10165-libre")

    def test_session_d_un_autre_agent_ne_bloque_pas(self):
        """La session dédiée d'un AUTRE agent ne fait pas de moi son auteur."""
        ident = self.dedicated("dev4")
        with self.role_env("dev5"):
            row = work.set_branch(self.db, ident, "lot/10165-autre")
        self.assertEqual(row["branch"], "lot/10165-autre")

    def test_branche_d_un_lot_validated_refusee(self):
        self.bail("dev6")
        ident = work.add(self.db, title="lot validé", assignee="dev6",
                         force=_FORCE)["id"]
        work.move(self.db, ident, "build", actor="dev6")
        work.set_branch(self.db, ident, "lot/10165-gel", actor="dev6")
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (ident,))
        with self.assertRaisesRegex(work.WorkError, "validated"):
            work.set_branch(self.db, ident, "lot/10165-autre")
        with self.assertRaisesRegex(work.WorkError, "validated"):
            work.detach_branch(self.db, ident, reason="test")
        # le remède annoncé : repasser en qa lève le gel de l'association
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s", (ident,))
        self.assertEqual(work.set_branch(self.db, ident, "lot/10165-autre")["branch"],
                         "lot/10165-autre")

    def test_branche_d_un_lot_validated_sans_branche_reste_associable(self):
        """Associer une branche à un lot validé qui n'en a pas n'est pas un
        changement : le gel est déjà relu, la composition a besoin du nom."""
        self.bail("dev7")
        ident = work.add(self.db, title="lot validé sans branche", assignee="dev7",
                         force=_FORCE)["id"]
        work.move(self.db, ident, "build", actor="dev7")
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (ident,))
        self.assertEqual(work.set_branch(self.db, ident, "lot/10165-neuve")["branch"],
                         "lot/10165-neuve")


class RunnerSessionLotEnvTest(_Dedicated):
    """Le vrai runner exporte le lot de la session ; la CLI le relit."""

    def _worker(self, name):
        runner, lease = self.bail(name)
        return AgentWorker(runner, registry.get(self.db, name), lease)

    def _env(self, session, command):
        return mock.patch.dict(os.environ, {
            "AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
            "AMEESH_SESSION_STORE_CHECK": "0", "AMEESH_TEST_NEW_SESSION": session,
            "AMEESH_TEST_RUN": command})

    def _cmd(self, *args) -> str:
        # la commande tourne dans le dossier de l'agent : le paquet source
        # doit être trouvé par un chemin ABSOLU, pas par le `src` relatif du
        # lanceur de la suite.
        return "PYTHONPATH=%s %s -m ameesh %s" % (
            shlex.quote(SRC), shlex.quote(sys.executable),
            " ".join(shlex.quote(str(arg)) for arg in args))

    def _turn(self, worker, *, lot, text, session, command):
        if lot is None:
            mail.send(self.db, "orch", worker.name, text)
        else:
            mail.send(self.db, "orch", worker.name, text,
                      work_item_id=str(lot))
        before = len(self.turns())
        with self._env(session, command):
            spec = worker.rotate_for_lot(worker.pick())
            self.assertFalse(spec.get("lot_switch_failed"), spec)
            self.assertTrue(worker.run_turn(spec))
        entries = self.turns()[before:]
        envs = [entry for entry in entries if "env" in entry]
        runs = [entry for entry in entries if "run" in entry]
        self.assertEqual(len(envs), 1, entries)
        self.assertEqual(len(runs), 1, entries)
        return envs[0]["env"], runs[0]["run"]

    def test_refus_indique_un_reveil_qui_reprend_la_session_du_lot(self):
        worker = self._worker("w10860")
        try:
            ident = work.add(self.db, title="lot de w10860", assignee="w10860",
                             force=_FORCE)["id"]
            work.move(self.db, ident, "build", actor="w10860")
            self._turn(worker, lot=ident, text="commence", session="sess-lot",
                       command=self._cmd("work", "branch", ident, "lot/10860-test"))
            env, run = self._turn(worker, lot=None, text="passage de rôle",
                                  session="sess-role",
                                  command=self._cmd("work", "milestone", ident,
                                                    "frozen", "--sha", "a" * 40))
            self.assertEqual(env["AMEESH_SESSION_LOT"], "")
            suggested = "ameesh work wake %d --in %ds" % (ident, watch.MIN_WAKE_S)
            self.assertIn(suggested, run["stderr"])
            _, wake_run = self._turn(
                worker, lot=None, text="reprendre le lot", session="sess-role",
                command=self._cmd("work", "wake", ident, "--in",
                                  "%ds" % watch.MIN_WAKE_S, "--why", "resume lot session"))
            self.assertEqual(wake_run["code"], 0, wake_run)
            work.schedule_wake(self.db, ident, time.time() - 1,
                               text="resume lot session", actor="w10860")
            worker._scheduled_wake_checked = float("-inf")
            spec = worker.rotate_for_lot(worker._scheduled_wake_spec())
            self.assertEqual(spec["lot"], str(ident))
            self.assertFalse(spec.get("lot_switch_failed"), spec)
            self.assertEqual(worker.agent["session_work_item"], str(ident))
            with mock.patch.dict(os.environ, {"AGENT_MAIL_NAME": "w10860",
                                              work.SESSION_LOT_ENV: str(ident)}):
                self.assertEqual(work.role_session_write_refusal(
                    self.db, work.get(self.db, ident), "freeze"), "")
        finally:
            worker.watchdog_stop.set()

    def test_tour_sans_lot_refuse_la_branche_et_le_tour_du_lot_l_accepte(self):
        worker = self._worker("w10165")
        try:
            ident = work.add(self.db, title="lot de w10165", assignee="w10165",
                             force=_FORCE)["id"]
            work.move(self.db, ident, "build", actor="w10165")

            env, run = self._turn(
                worker, lot=ident, text="commence",
                session="sess-A",
                command=self._cmd("work", "branch", ident, "lot/10165-lot"))
            self.assertEqual(env["AMEESH_SESSION_LOT"], str(ident))
            self.assertEqual(run["code"], 0, run)
            self.assertEqual(work.get(self.db, ident)["branch"], "lot/10165-lot")

            # courrier de rôle : la session du lot est mise de côté, la CLI
            # tourne dans la session de rôle et ne réécrit pas la branche.
            env, run = self._turn(
                worker, lot=None, text="Passage court : rien de neuf.",
                session="sess-role",
                command=self._cmd("work", "branch", ident, "lot/10165-role"))
            self.assertEqual(env["AMEESH_SESSION_LOT"], "")
            self.assertNotEqual(run["code"], 0, run)
            self.assertIn("role session of w10165", run["stderr"])
            self.assertEqual(work.get(self.db, ident)["branch"], "lot/10165-lot")
            self.assertEqual(registry.get(self.db, "w10165")["session_id"],
                             "sess-role")

            # retour au lot : la session du lot reprend son geste.
            env, run = self._turn(
                worker, lot=ident, text="retour sur le lot",
                session="sess-A2",
                command=self._cmd("work", "branch", ident, "lot/10165-lot-2"))
            self.assertEqual(env["AMEESH_SESSION_LOT"], str(ident))
            self.assertEqual(run["code"], 0, run)
            self.assertEqual(work.get(self.db, ident)["branch"],
                             "lot/10165-lot-2")
        finally:
            worker.watchdog_stop.set()


if __name__ == "__main__":
    unittest.main()
