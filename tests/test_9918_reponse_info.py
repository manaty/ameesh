# SPDX-License-Identifier: AGPL-3.0-only
"""#9918 — une réponse à une question n'est jamais passive.

Constat (06/12) : codex1 pose deux questions au bureau (#245720, #245730) et
met #6625 en hold. Le bureau répond `--info`, rattaché au lot clos #9877 :
aucun tour ne s'ouvre pendant 4 h, et l'expéditeur n'est averti de rien.
Désormais un `--info` qui cite un message actif du destinataire à
l'expéditeur (moins de 7 j) le réveille, avec un avertissement ; un `--lot`
clos reste une étiquette, signalée à l'expéditeur. Postgres réel.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from ameesh import mail, registry, work
from ameesh.runner import AgentWorker

from .support import FAKEBIN
from .test_l125_courrier_regroupe import _Base
from .test_l165c_sessions_par_lot import _FORCE, _Base as _RunnerBase


class ReponseInfoTest(_Base):
    def setUp(self) -> None:
        super().setUp()
        for name in ("codex1", "bureau", "tiers"):
            registry.upsert(self.db, name, harness="claude")

    def _envoi(self, *args):
        return self.cli("send", *args, env=self.env(AGENT_MAIL_NAME="bureau"))

    def _dernier(self, recipient: str) -> dict:
        return mail.unread(self.db, recipient)[-1]

    def test_reponse_info_a_une_question_reveille(self):
        question = mail.send(self.db, "codex1", "bureau", "peux-tu relever PAGE_ID ?")
        proc = self._envoi("codex1", "#%d relevé : PAGE_ID=4d9e" % question, "--info")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("answers #%d from codex1" % question, proc.stderr)
        self.assertNotIn("without waking", proc.stdout)
        self.assertEqual(mail.passive_reason(self._dernier("codex1")), "")

    def test_citation_hors_tete(self):
        question = mail.send(self.db, "codex1", "bureau", "le heartbeat est-il visible ?")
        proc = self._envoi("codex1", "Réponse à #%d : oui, journaux Cloud Run" % question,
                           "--info")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("answers #%d" % question, proc.stderr)
        self.assertEqual(mail.passive_reason(self._dernier("codex1")), "")

    def test_accuse_reste_passif(self):
        # un accusé qui cite la réponse ne réveille pas son auteur (pas de
        # ping-pong d'accusés)
        reponse = mail.send(self.db, "codex1", "bureau", "voici le SHA demandé")
        proc = self._envoi("codex1", "#%d reçu" % reponse, "--ack")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("answers", proc.stderr)
        self.assertEqual(mail.passive_reason(self._dernier("codex1")), "ack")

    def test_info_ordinaire_reste_passive(self):
        # message d'un tiers, message passif du destinataire, question
        # ancienne : aucune n'attend de réponse de l'expéditeur
        tiers = mail.send(self.db, "tiers", "bureau", "question de tiers ?")
        passif = mail.send(self.db, "codex1", "bureau", "pour info", payload={"info": True})
        ancienne = mail.send(self.db, "codex1", "bureau", "vieille question ?")
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval '8 days'"
                        " WHERE id = %s", (ancienne,))
        for cite in (tiers, passif, ancienne):
            proc = self._envoi("codex1", "#%d état inchangé" % cite, "--info")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("answers", proc.stderr)
            self.assertEqual(mail.passive_reason(self._dernier("codex1")), "info", cite)

    def test_lot_clos_avertit_l_expediteur(self):
        work.add(self.db, title="en cours", assignee="codex1")
        clos = work.add(self.db, title="outillage staging")
        work.close(self.db, clos["id"], done=True, note="setup en place")
        proc = self._envoi("codex1", "Constats banc", "--lot", str(clos["id"]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already closed", proc.stderr)
        self.assertIn("kept as a plain thread label", proc.stderr)
        self.assertIn("delivered on the recipient's next turn", proc.stderr)
        self.assertEqual(self._dernier("codex1")["work_item_id"], str(clos["id"]))


class RemiseLotClosTest(_RunnerBase):
    """Revue #51512 : un courrier ordinaire (sans citation, ni `--info`)
    rattaché à un lot clos est REMIS au prochain tour du destinataire, qui
    travaille sur un autre lot : le runner sert le tour du lot fini dans la
    session sans lot (#1898, #2055), la session du lot ouvert est mise de
    côté, jamais perdue. Vrai runner, faux harnais du banc."""

    def _worker(self, name):
        runner, lease = self.bail(name)
        return AgentWorker(runner, registry.get(self.db, name), lease)

    def _env(self, session):
        return mock.patch.dict(os.environ, {
            "AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
            "AMEESH_SESSION_STORE_CHECK": "0", "AMEESH_TEST_NEW_SESSION": session})

    def _tour(self, worker, session):
        with self._env(session):
            spec = worker.rotate_for_lot(worker.pick())
            self.assertFalse(spec.get("lot_switch_failed"), spec)
            self.assertTrue(worker.run_turn(spec))
        return spec, " ".join(self.turns()[-1]["argv"])

    def _remis(self, ident):
        return self.db.query("SELECT delivered_at FROM agent_mailbox WHERE id = %s",
                             (ident,))[0]["delivered_at"]

    def _cas(self, name, clos_assignee):
        worker = self._worker(name)
        try:
            ouvert = work.add(self.db, title="en cours", assignee=name, force=_FORCE)["id"]
            work.move(self.db, ouvert, "build")
            mail.send(self.db, "orch", name, "commence", work_item_id=str(ouvert))
            spec, _ = self._tour(worker, "sess-ouvert")
            self.assertEqual(spec["lot"], str(ouvert))
            if clos_assignee and clos_assignee != name:
                self.register(clos_assignee, "claude", cwd=self._cwd(clos_assignee))
            clos = work.add(self.db, title="outillage", assignee=clos_assignee,
                            force=_FORCE)["id"]
            work.close(self.db, clos, abandoned=True, actor="test")
            ident = mail.send(self.db, "bureau", name, "PAGE_ID relevé : 4d9e",
                              work_item_id=str(clos))
            self.assertEqual(mail.passive_reason(mail.unread(self.db, name)[-1]), "")
            spec, argv = self._tour(worker, "sess-role")
            self.assertIsNotNone(self._remis(ident), "le courrier est remis")
            self.assertIn("PAGE_ID relevé : 4d9e", argv)
            self.assertNotIn("dedicated to lot #%d" % clos, argv)
            # la session du lot ouvert est mise de côté, puis reprise
            self.assertEqual({r["work_item_id"]: r["session_id"]
                              for r in self.st.listing(name)}, {ouvert: "sess-ouvert"})
            mail.send(self.db, "orch", name, "suite", work_item_id=str(ouvert))
            _, argv = self._tour(worker, "sess-jamais")
            self.assertIn("--resume sess-ouvert", argv)
        finally:
            worker.watchdog_stop.set()

    def test_lot_clos_du_destinataire(self):
        self._cas("w9918a", "w9918a")

    def test_lot_clos_d_un_autre_agent(self):
        self._cas("w9918b", "autre9918")

    def test_lot_clos_sans_assigne(self):
        self._cas("w9918c", None)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
