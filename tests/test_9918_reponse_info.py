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

import unittest

from ameesh import mail, registry, work

from .test_l125_courrier_regroupe import _Base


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
        self.assertEqual(self._dernier("codex1")["work_item_id"], str(clos["id"]))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
