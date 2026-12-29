# SPDX-License-Identifier: AGPL-3.0-only
"""#11298 (décision owner #269949 a) : un agent non critique payé au jeton
(DeepSeek) emprunte un forfait sous-utilisé pour une session de lot, jamais
en overage, jamais pour une relecture ; il revient à son harnais pour tout
autre tour."""
from __future__ import annotations

import os
from unittest import mock

from ameesh import account_turn, accounts

from .test_l30_accounts import _Base

CODEX_SOUS_UTILISE = {("codex", "primaire")}


class _Forfait(_Base):
    def setUp(self) -> None:
        super().setUp()
        # les harnais à forfait doivent être installés (`adapters.adapter_for`) :
        # le banc ne dépend pas de l'hôte (codex/claude absents des runners, #11341)
        bindir = os.path.join(self.tmp, "bin-forfait")
        os.makedirs(bindir, exist_ok=True)
        for nom in ("codex", "claude"):
            chemin = os.path.join(bindir, nom)
            with open(chemin, "w") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(chemin, 0o755)
        patch = mock.patch.dict(os.environ, {
            "PATH": bindir + os.pathsep + os.environ.get("PATH", "")})
        patch.start()
        self.addCleanup(patch.stop)
        account_turn._underused_seen.clear()
        self.addCleanup(account_turn._underused_seen.clear)
        # les places réservées d'un test ne retiennent pas l'emprunt du suivant
        self.db.execute("DELETE FROM account_turn_slots")

    def worker(self, name="dev1", critical=False, **cfg):
        self.codex = self._codex_comptes()
        cfg.setdefault("forfait_first_harnesses", ("codex", "claude"))
        _runner, worker = self._worker(name, "deepseek", {"codex": self.codex},
                                       critical_agents=(name,) if critical else (), **cfg)
        self.addCleanup(worker.watchdog_stop.set)
        return worker

    def collegue(self, name="dev2"):
        """Un autre agent DeepSeek sous bail : la famille reste désignable."""
        _runner, other = self._worker(name, "deepseek", {"codex": self.codex})
        self.addCleanup(other.watchdog_stop.set)
        return other

    def sous_utilise(self, comptes=CODEX_SOUS_UTILISE):
        return mock.patch.object(account_turn, "underused_accounts",
                                 return_value=set(comptes))

    def lot(self, assignee: str) -> int:
        return self.db.query("INSERT INTO work_items (title, state, assignee)"
                             " VALUES ('lot', 'build', %s) RETURNING id",
                             (assignee,))[0]["id"]


class EmpruntTest(_Forfait):
    def test_le_forfait_sous_utilise_passe_avant_deepseek(self):
        worker = self.worker()
        self.collegue()
        reel = accounts.choose
        vus = []

        def choose(db, host, harness, items, book, **kw):
            vus.append((harness, kw.get("critical"), kw.get("margin")))
            return reel(db, host, harness, items, book, **kw)
        with self.sous_utilise(), \
                mock.patch.object(accounts, "choose", side_effect=choose):
            self.assertTrue(account_turn.borrow_forfait(worker))
        self.assertEqual(worker._borrowed[0], "codex")
        self.assertEqual(worker._account.name, "primaire")
        self.assertEqual(account_turn._harness(worker), "codex")
        self.assertTrue(account_turn.forfait_borrowing(worker))
        # le choix d'un non-critique : réserve des critiques gardée
        self.assertEqual(vus, [("codex", False, True)])
        self.assertIn("runs under the forfait codex/primaire", self._fil())

    def test_aucun_overage_n_est_retenu(self):
        worker = self.worker()
        self.collegue()
        refus = accounts.Choice(None, None, reason="account primaire in overage")
        with self.sous_utilise(), \
                mock.patch.object(accounts, "choose", return_value=refus):
            self.assertFalse(account_turn.borrow_forfait(worker))
        self.assertIsNone(worker._borrowed)
        self.assertEqual(account_turn._harness(worker), "deepseek")

    def test_un_forfait_qui_n_est_pas_sous_utilise_n_est_pas_emprunte(self):
        worker = self.worker()
        self.collegue()
        with self.sous_utilise(set()):
            self.assertFalse(account_turn.borrow_forfait(worker))
        self.assertIsNone(worker._borrowed)

    def test_la_session_ouverte_garde_son_forfait_sans_sous_utilisation(self):
        worker = self.worker()
        self.collegue()
        with self.sous_utilise(set()):
            self.assertTrue(account_turn.borrow_forfait(
                worker, harness="codex", account="primaire", underused=False))
        self.assertEqual(worker._borrowed[0], "codex")

    def test_un_critique_n_emprunte_pas(self):
        worker = self.worker(critical=True)
        self.collegue()
        with self.sous_utilise():
            self.assertFalse(account_turn.borrow_forfait(worker))

    def test_le_dernier_agent_de_sa_famille_n_emprunte_pas(self):
        worker = self.worker()
        with self.sous_utilise():
            self.assertFalse(account_turn.borrow_forfait(worker))
        self.assertIsNone(worker._borrowed)

    def test_deux_derniers_ne_vident_pas_la_famille(self):
        """Avis de mty-amh-impl-11 : les deux derniers agents DeepSeek qui
        empruntent l'un après l'autre (chacun voyant l'autre sur DeepSeek au
        départ) : la place réservée par le premier retient le second."""
        worker = self.worker()
        autre = self.collegue()
        with self.sous_utilise():
            self.assertTrue(account_turn.borrow_forfait(worker))
            self.assertFalse(account_turn.borrow_forfait(autre))
        self.assertIsNone(autre._borrowed)
        place = self.db.query("SELECT harness, account FROM account_turn_slots"
                              " WHERE agent = 'dev1'")
        self.assertEqual(place, [{"harness": "codex", "account": "primaire"}])

    def test_la_reprise_d_une_session_garde_la_famille(self):
        """Avis de mty-amh-impl-11 : reprendre une session mise de côté sous
        un forfait (`underused=False`) laisse aussi un agent de la famille."""
        worker = self.worker()
        with self.sous_utilise(set()):
            self.assertFalse(account_turn.borrow_forfait(
                worker, harness="codex", account="primaire", underused=False))
        self.assertIsNone(worker._borrowed)

    def test_un_collegue_deja_emprunteur_ne_garde_pas_la_famille(self):
        worker = self.worker()
        self.collegue()
        self.db.execute("INSERT INTO account_turn_slots (agent, harness, account)"
                        " VALUES ('dev2', 'codex', 'primaire')")
        with self.sous_utilise():
            self.assertFalse(account_turn.borrow_forfait(worker))

    def test_liste_vide_aucun_emprunt(self):
        worker = self.worker(forfait_first_harnesses=())
        self.collegue()
        with self.sous_utilise():
            self.assertFalse(account_turn.borrow_forfait(worker))


class RoutageDuTourTest(_Forfait):
    """`AgentWorker._forfait_route` : travail de lot de l'agent ou non."""

    def prepare(self):
        worker = self.worker()
        self.collegue()
        self.assertTrue(worker.budget_ok())
        self.assertEqual(worker._own_budget_reason, "")
        return worker

    def test_son_lot_emprunte(self):
        worker = self.prepare()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
        self.assertEqual(worker.turn_harness(), "codex")

    def test_une_relecture_n_emprunte_jamais(self):
        worker = self.prepare()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("autre"))))
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")

    def test_retour_au_harnais_propre_hors_travail_de_lot(self):
        worker = self.prepare()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
            self.assertTrue(worker._forfait_route(None))      # tour sans lot
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")
        self.assertIn("back on its own harness deepseek", self._fil())

    def test_harnais_propre_en_pause_le_tour_hors_lot_ne_part_pas(self):
        worker = self.prepare()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
        worker._own_budget_reason = "hourly budget: $10.00 reached"
        self.assertFalse(worker._forfait_route(str(self.lot("autre"))))
        self.assertIsNone(worker._borrowed)

    def test_garde_de_budget_non_calculee_rien_ne_change(self):
        worker = self.worker()
        self.collegue()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
        self.assertIsNone(worker._borrowed)

    def test_sans_emprunt_la_decision_de_la_garde_tient(self):
        """#10172 : un tour de relecture d'exception (allure seule) part avec
        la pause propre posée ; sans emprunt à quitter, rien ne le retient."""
        worker = self.prepare()
        worker._own_budget_reason = "pause (pace)"
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("autre"))))
        self.assertIsNone(worker._borrowed)


class HarnaisPropreEnPauseTest(_Forfait):
    """#11298 r1 (avis de mty-amh-docs-01) : DeepSeek en pause budget, un
    forfait sous-utilisé passe quand même pour le travail de lot."""

    PAUSE = "hourly budget: $7.50 reached (non-critical share)"

    def en_pause(self):
        worker = self.worker()
        self.collegue()
        with mock.patch("ameesh.cost.CostBook.over", return_value=self.PAUSE):
            self.assertFalse(worker.budget_ok())
        self.assertEqual(worker._own_budget_reason, self.PAUSE)
        return worker

    def test_le_forfait_passe_avant_la_pause_propre(self):
        worker = self.en_pause()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_when_paused())
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
        self.assertEqual(worker.turn_harness(), "codex")

    def test_une_relecture_reste_en_pause_puis_attend_avant_un_nouvel_essai(self):
        worker = self.en_pause()
        with self.sous_utilise():
            self.assertTrue(worker._forfait_when_paused())
            self.assertFalse(worker._forfait_route(str(self.lot("autre"))))
            self.assertIsNone(worker._borrowed)
            self.assertFalse(worker._forfait_when_paused())     # délai de réessai
        self.assertIsNone(worker._borrowed)

    def test_l_essai_ne_touche_ni_session_ni_place(self):
        """Avis r2 de mty-amh-docs-01 : avant le choix du tour, rien n'est
        emprunté ni réservé ; `continuity` voit le harnais propre."""
        worker = self.en_pause()
        places = "SELECT agent, harness FROM account_turn_slots ORDER BY agent"
        avant = self.db.query(places)
        with self.sous_utilise():
            self.assertTrue(worker._forfait_when_paused())
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")
        self.assertEqual(self.db.query(places), avant)

    def test_sans_bascule_une_relecture_ne_part_pas(self):
        """Sortie de `rotate_for_lot` sans bascule (politique hors `par-lot`) :
        l'essai pendant la pause n'emprunte rien pour une relecture."""
        worker = self.en_pause()
        with self.sous_utilise(), \
                mock.patch.object(worker, "session_policy", return_value="taille"):
            self.assertTrue(worker._forfait_when_paused())
            spec = worker.rotate_for_lot({"lot": str(self.lot("autre"))})
        self.assertTrue(spec.get("lot_switch_failed"))
        self.assertIsNone(worker._borrowed)
        self.assertTrue(worker._budget_paused)

    def test_hors_par_lot_son_lot_emprunte_et_la_session_tourne(self):
        """Avis r3 de mty-amh-impl-11 : politique `taille`, le lot de l'agent
        passe au forfait une fois le tour choisi ; la session DeepSeek tourne
        avec résumé à ce moment, pas avant."""
        worker = self.en_pause()
        worker.write_session_file("session-deepseek")
        with self.sous_utilise(), \
                mock.patch.object(worker, "session_policy", return_value="taille"), \
                mock.patch.object(account_turn, "rotate_harness",
                                  return_value=True) as rotation:
            self.assertTrue(worker._forfait_when_paused())
            rotation.assert_not_called()
            spec = worker.rotate_for_lot({"lot": str(self.lot("dev1"))})
        self.assertFalse(spec.get("lot_switch_failed"))
        self.assertEqual(worker.turn_harness(), "codex")
        rotation.assert_called_once_with(worker, "deepseek", "codex", "session-deepseek",
                                         summary=False)

    def test_hors_par_lot_rotation_ratee_le_tour_ne_part_pas(self):
        worker = self.en_pause()
        worker.write_session_file("session-deepseek")
        with self.sous_utilise(), \
                mock.patch.object(worker, "session_policy", return_value="taille"), \
                mock.patch.object(account_turn, "rotate_harness", return_value=False):
            self.assertTrue(worker._forfait_when_paused())
            spec = worker.rotate_for_lot({"lot": str(self.lot("dev1"))})
        self.assertTrue(spec.get("lot_switch_failed"))
        self.assertIsNone(worker._borrowed)
        self.assertEqual(self.db.query("SELECT agent FROM account_turn_slots"
                                       " WHERE agent = 'dev1' AND harness = 'codex'"), [])

    def test_sans_forfait_sous_utilise_la_pause_tient(self):
        worker = self.en_pause()
        with self.sous_utilise(set()):
            self.assertFalse(worker._forfait_when_paused())
        self.assertIsNone(worker._borrowed)

    def test_comptabilite_en_echec_aucun_emprunt(self):
        worker = self.worker()
        self.collegue()
        worker._own_budget_reason = None
        with self.sous_utilise():
            self.assertFalse(worker._forfait_when_paused())


class SessionEmprunteeTest(_Forfait):
    """`AgentWorker._forfait_keep` : la session du lot garde son forfait tant
    que son compte est sous le seuil non critique, puis revient au harnais
    propre (rotation avec résumé par `continuity`)."""

    def session_sous_codex(self, collegue=True):
        worker = self.worker()
        if collegue:
            self.collegue()
        worker.write_session_file("session-codex")
        worker._state_note("session_harness", "codex")
        return worker

    def test_la_session_garde_son_forfait(self):
        worker = self.session_sous_codex()
        with self.sous_utilise(set()):              # plus sous-utilisé : gardé quand même
            self.assertTrue(worker.budget_ok())
        self.assertEqual(worker.turn_harness(), "codex")
        self.assertTrue(account_turn.forfait_borrowing(worker))

    def test_seul_de_sa_famille_la_session_revient(self):
        """Les collègues partis, le dernier agent ne garde pas son emprunt."""
        worker = self.session_sous_codex(collegue=False)
        with self.sous_utilise(set()):
            self.assertTrue(worker.budget_ok())
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")

    def test_au_seuil_retour_au_harnais_propre(self):
        worker = self.session_sous_codex()
        refus = accounts.Choice(None, None, reason="account primaire at threshold")
        reel = accounts.choose

        def choose(db, host, harness, items, book, **kw):
            if harness == "codex":
                return refus
            return reel(db, host, harness, items, book, **kw)
        with mock.patch.object(accounts, "choose", side_effect=choose):
            self.assertTrue(worker.budget_ok())
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")

    def test_au_seuil_la_place_est_retiree(self):
        """Avis r3 de mty-amh-docs-01 : l'emprunt refusé dans `_forfait_keep`
        (`_borrowed` déjà remis à zéro) retire quand même la place réservée."""
        worker = self.session_sous_codex()
        self.db.execute("INSERT INTO account_turn_slots (agent, harness, account)"
                        " VALUES ('dev1', 'codex', 'primaire')")
        with mock.patch.object(account_turn, "borrow_forfait", return_value=False):
            self.assertTrue(worker.budget_ok())
        self.assertEqual(self.db.query(
            "SELECT agent FROM account_turn_slots WHERE agent = 'dev1'"), [])


class SortieSansBasculeTest(_Forfait):
    """#11298 r2 (avis de mty-amh-docs-01) : `_forfait_early`, les chemins de
    `rotate_for_lot` qui ne passent pas par `_forfait_route`, et la place
    réservée retirée au retour."""

    def emprunteur(self):
        worker = self.worker()
        self.collegue()
        self.assertTrue(worker.budget_ok())
        with self.sous_utilise():
            self.assertTrue(worker._forfait_route(str(self.lot("dev1"))))
        self.assertTrue(account_turn.forfait_borrowing(worker))
        return worker

    def places(self):
        return self.db.query("SELECT harness FROM account_turn_slots WHERE agent = 'dev1'")

    def test_son_lot_garde_l_emprunt(self):
        worker = self.emprunteur()
        self.assertTrue(worker._forfait_early(str(self.lot("dev1"))))
        self.assertTrue(account_turn.forfait_borrowing(worker))

    def test_une_relecture_pendant_un_processus_vivant_ne_part_pas(self):
        worker = self.emprunteur()
        worker.proc = mock.Mock()
        self.addCleanup(setattr, worker, "proc", None)
        spec = worker.rotate_for_lot({"lot": str(self.lot("autre"))})
        self.assertTrue(spec.get("lot_switch_failed"))
        self.assertIsNone(worker._borrowed)
        self.assertEqual(self.places(), [])

    def test_hors_par_lot_une_relecture_revient_au_harnais_propre(self):
        """Harnais propre hors pause : la session du forfait tourne vers lui,
        la relecture part sous DeepSeek (pas de refus répété)."""
        worker = self.emprunteur()
        worker.write_session_file("session-codex")
        worker._state_note("session_harness", "codex")
        with mock.patch.object(worker, "session_policy", return_value="taille"), \
                mock.patch.object(account_turn, "rotate_harness",
                                  return_value=True) as rotation:
            spec = worker.rotate_for_lot({"lot": str(self.lot("autre"))})
        self.assertFalse(spec.get("lot_switch_failed"))
        self.assertIsNone(worker._borrowed)
        self.assertEqual(worker.turn_harness(), "deepseek")
        rotation.assert_called_once_with(worker, "codex", "deepseek", "session-codex",
                                         summary=False)

    def test_harnais_propre_en_pause_pas_de_reemprunt_en_boucle(self):
        """Avis r3 de mty-amh-docs-01 : session notée sous codex, DeepSeek en
        pause, une relecture refusée sans bascule ; la passe suivante ne
        réemprunte pas le forfait (pas de refus ni de notes à chaque passe)."""
        worker = self.emprunteur()
        worker.write_session_file("session-codex")
        worker._state_note("session_harness", "codex")
        pause = HarnaisPropreEnPauseTest.PAUSE
        worker._own_budget_reason = pause
        with mock.patch.object(worker, "session_policy", return_value="taille"):
            spec = worker.rotate_for_lot({"lot": str(self.lot("autre"))})
        self.assertTrue(spec.get("lot_switch_failed"))
        with mock.patch("ameesh.cost.CostBook.over", return_value=pause), \
                mock.patch.object(account_turn, "borrow_forfait") as emprunt:
            self.assertFalse(worker.budget_ok())
        emprunt.assert_not_called()
        self.assertIsNone(worker._borrowed)
        self.assertEqual(self.places(), [])

    def test_un_tour_sans_lot_pendant_un_deplacement_ne_part_pas(self):
        worker = self.emprunteur()
        with mock.patch.object(worker, "_conversation_move_open", return_value=True):
            spec = worker.rotate_for_lot({"lot": None})
        self.assertTrue(spec.get("lot_switch_failed"))
        self.assertIsNone(worker._borrowed)

    def test_deplacement_la_session_du_forfait_n_est_pas_servie_par_le_propre(self):
        """Avis r4 de mty-amh-docs-01 : harnais propre hors pause, une relecture
        refusée pendant un déplacement ; à la passe suivante, le refus récent
        rend la garde au harnais propre, mais la session encore notée sous
        codex n'est pas servie sans rotation : le tour attend."""
        worker = self.emprunteur()
        worker.write_session_file("session-codex")
        worker._state_note("session_harness", "codex")
        with mock.patch.object(worker, "_conversation_move_open", return_value=True):
            spec = worker.rotate_for_lot({"lot": str(self.lot("autre"))})
            self.assertTrue(spec.get("lot_switch_failed"))
            self.assertTrue(worker.budget_ok())
            self.assertIsNone(worker._borrowed)
            spec = worker.rotate_for_lot({"lot": str(self.lot("autre"))})
        self.assertTrue(spec.get("lot_switch_failed"))
        self.assertEqual(worker.current_session(), "session-codex")

    def test_la_rotation_du_tour_choisi_ne_lance_aucun_tour(self):
        """Avis r4 de mty-amh-docs-01 : la consigne du tour est déjà prise ;
        la rotation se fait sur le brief déterministe, sans tour de résumé
        (qui effacerait `current_prompt` ou la remettrait en attente)."""
        worker = self.emprunteur()
        worker.write_session_file("session-codex")
        worker._state_note("session_harness", "codex")
        account_turn.release_forfait(worker, "test", harness="codex")
        worker._account = worker._own_account
        with mock.patch.object(worker, "run_turn") as tour:
            self.assertTrue(worker._forfait_rotate())
        tour.assert_not_called()
        self.assertFalse(worker.current_session())

    def test_sans_emprunt_rien_ne_change(self):
        worker = self.worker()
        self.assertTrue(worker._forfait_early(None))

    def test_le_retour_retire_la_place(self):
        worker = self.emprunteur()
        self.assertEqual(self.places(), [{"harness": "codex"}])
        self.assertTrue(worker._forfait_route(None))         # tour sans lot
        self.assertEqual(self.places(), [])
        autre = self.collegue("dev3")
        with self.sous_utilise():
            self.assertTrue(account_turn.borrow_forfait(autre))
