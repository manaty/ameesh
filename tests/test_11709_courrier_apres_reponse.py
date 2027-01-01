# SPDX-License-Identifier: AGPL-3.0-only
"""#11709 — une réponse finie ne retient plus le courrier.

Constat du 01/01/2027 : bureau a rendu son `result` à 19:31Z, un script lancé
en fond tournait encore, et le tour est resté ouvert jusqu'à 20:14Z. Dix-sept
messages attendaient, dont la réponse signée de l'owner pour une prod.
Postgres réel ; faux harnais `claude` du banc.
"""
from __future__ import annotations

import os
import time
from unittest import mock

from ameesh import mail, registry, runner as runner_mod

from .test_l105_plafonds_du_tour import _Base


class CourrierApresReponseTest(_Base):
    def _tour(self, name, *, hang, human_s, mail_s, avant=None, ids=()):
        _runner, worker = self._worker(name)
        if avant is not None:
            ids = avant(name) or ids
        debut = time.monotonic()
        with self._env(), mock.patch.dict(
                os.environ, {"AMEESH_TEST_HANG_AFTER_RESULT": str(hang)}), \
                mock.patch.multiple(runner_mod, ANSWERED_HUMAN_S=human_s,
                                    ANSWERED_MAIL_S=mail_s, ANSWERED_POLL_S=0.2):
            self.assertTrue(worker.run_turn({"kind": "prompt", "prompt": "x",
                                             "ids": list(ids)}))
        return worker, time.monotonic() - debut

    def _humain(self, name):
        mail.send(self.db, "human:owner", name, "oui", payload={"human": True})

    def _agent(self, name):
        mail.send(self.db, "autre", name, "une note")

    def test_message_humain_livre_sans_attendre_le_travail_de_fond(self):
        worker, duree = self._tour("bureau-h", hang=120, human_s=0.5, mail_s=600,
                                   avant=self._humain)
        self.assertLess(duree, 60)
        self.assertIn("human or urgent", worker._answered_closed)
        # le tour est fini, pas interrompu : ni suite, ni erreur
        self.assertIsNone(worker.last_turn_closed)
        self.assertIsNone(worker.suite)
        self.assertEqual(registry.get(self.db, "bureau-h")["status"], "idle")
        self.assertFalse(registry.get(self.db, "bureau-h").get("last_error"))
        # le message reste à remettre, et ouvre le tour suivant
        self.assertEqual(len(mail.unread_active(self.db, "bureau-h")), 1)
        self.assertTrue(worker.peek())

    def test_courrier_ordinaire_attend_sa_borne(self):
        worker, duree = self._tour("bureau-o", hang=4, human_s=0.3, mail_s=600,
                                   avant=self._agent)
        self.assertIsNone(worker._answered_closed)
        self.assertGreaterEqual(duree, 4)
        worker, duree = self._tour("bureau-p", hang=120, human_s=0.3, mail_s=1,
                                   avant=self._agent)
        self.assertLess(duree, 60)
        self.assertIsNotNone(worker._answered_closed)

    def test_sans_courrier_le_travail_de_fond_garde_le_tour(self):
        worker, duree = self._tour("bureau-v", hang=4, human_s=0.3, mail_s=0.3)
        self.assertIsNone(worker._answered_closed)
        self.assertGreaterEqual(duree, 4)

    def test_message_deja_servi_par_ce_tour(self):
        def avant(name):
            self._humain(name)
            return [row["id"] for row in mail.unread_active(self.db, name)]
        worker, _duree = self._tour("bureau-s", hang=4, human_s=0.3, mail_s=0.3,
                                    avant=avant)
        self.assertIsNone(worker._answered_closed)

    def test_modele_au_travail_jamais_coupe(self):
        _runner, worker = self._worker("bureau-t")
        self._humain("bureau-t")
        with mock.patch.multiple(runner_mod, ANSWERED_HUMAN_S=0.0, ANSWERED_MAIL_S=0.0):
            worker._answer_done = None
            self.assertEqual(worker._answered_mail_due(set()), "")
            worker._answer_done = time.monotonic() - 1
            self.assertIn("human or urgent", worker._answered_mail_due(set()))
