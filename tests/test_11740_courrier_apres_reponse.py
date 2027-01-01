# SPDX-License-Identifier: AGPL-3.0-only
"""#11740 — une réponse finie ne retient plus le courrier.

Constat du 01/01/2027 : bureau a rendu son `result` à 19:31Z, un script lancé
en fond tournait encore, et le tour est resté ouvert jusqu'à 20:14Z. Dix-sept
messages attendaient, dont la réponse signée de l'owner pour une prod.
Postgres réel ; faux harnais `claude` du banc.
"""
from __future__ import annotations

import os
import time
from unittest import mock

from ameesh import (alert_briefs, exploitation, mail, registry,
                    runner as runner_mod, storage)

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


class AlerteTourSansCourrierTest(_Base):
    """Un agent en tour qui ne lit plus son courrier est signalé au pilote."""

    def _en_tour(self, name, courrier_min=None):
        self._worker(name)
        self.db.execute("UPDATE agent_registry SET status = 'running' WHERE name = '%s'" % name)
        registry.pending_spend_put(self.db, name, 0, "consigne", "m")
        if courrier_min is not None:
            mail.send(self.db, "human:owner", name, "oui", payload={"human": True})
            self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval"
                            " '%d minutes' WHERE recipient = '%s'" % (courrier_min, name))

    def _alertes(self):
        return [a for a in exploitation.alerts(self.cfg, self.db)
                if a["type"] == "turn_with_mail"]

    def test_porteur_injoignable_signale_une_seule_fois(self):
        self._en_tour("porteur", 31)
        premiere, = self._alertes()
        self.assertEqual(premiere["agent"], "porteur")
        # un second message ne crée pas une seconde alerte : même clé
        mail.send(self.db, "autre", "porteur", "encore")
        seconde, = self._alertes()
        self.assertEqual(exploitation.alert_key(premiere), exploitation.alert_key(seconde))
        self.assertIn("turn_with_mail", alert_briefs.BRIEFED_TYPES)
        # le courrier lu, l'alerte tombe
        self.db.execute("UPDATE agent_mailbox SET delivered_at = now()")
        self.assertEqual(self._alertes(), [])

    def test_le_brief_atteint_le_pilote_du_projet(self):
        # de l'alerte produite au destinataire : posée à la main, la liste
        # des pilotes cacherait une alerte qui ne la porte pas
        self._en_tour("porteur", 31)
        for name in ("pilote", "etranger"):
            self._worker(name)  # un bail vivant : un pilote joignable
        self.db.execute("UPDATE agent_registry SET team = CASE name"
                        " WHEN 'etranger' THEN 'autre' ELSE 'ameesh' END")
        listing = storage.of(self.db).operations.listing()
        alerte, = [a for a in exploitation.alerts(
            self.cfg, self.db, orchestrators_declared=("pilote", "etranger"))
            if a["type"] == "turn_with_mail"]
        out = alert_briefs.briefs(alerte, listing, auditor_names=["aud"])
        self.assertIn("pilote", out)
        self.assertIn("porteur", out["pilote"])
        self.assertNotIn("etranger", out)

    def test_porteur_externe_en_tour_signale(self):
        self._en_tour("bureau", 31)
        self.db.execute("UPDATE agent_registry SET mode = 'externe' WHERE name = 'bureau'")
        alerte, = self._alertes()
        self.assertEqual(alerte["agent"], "bureau")

    def test_attente_sans_courrier_signalee_par_long_turn(self):
        # point (a) : sans courrier en souffrance, `long_turn` porte le signal
        self._en_tour("attend")
        self.db.execute("UPDATE spend_pending SET created_at = now() - interval '31 minutes'")
        types = [a["type"] for a in exploitation.alerts(self.cfg, self.db)
                 if a["agent"] == "attend"]
        self.assertIn("long_turn", types)
        self.assertNotIn("turn_with_mail", types)

    def test_tour_actif_non_signale(self):
        self._en_tour("actif")
        self._en_tour("recent", 5)
        self.assertEqual(self._alertes(), [])
