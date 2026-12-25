# SPDX-License-Identifier: AGPL-3.0-only
"""L60 — rotation de session DeepSeek et plafond de contexte qui agit.

Constat : les tours DeepSeek étaient inscrits sans session (`sessionId` non
lu), avec le modèle « inconnu » (aucun modèle passé ni annoncé), et l'usage par
étape du flux `dsh` était ignoré (taille de session toujours nulle : jamais de
rotation sur la taille). L'alerte `session_too_big` ne faisait qu'alerter.
#2336 : le plafond de contexte mesure le contexte du dernier appel (la taille
de la session), pas la somme des relectures du tour.
Postgres réel ; faux harnais `dsh` du banc.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from ameesh import (adapters, config as config_mod, cost, db as db_mod,
                    exploitation, registry, storage)
from ameesh.mesh_cli import parse_token_count
from ameesh.runner import AgentWorker, Runner

from .support import FAKEBIN, PgTestCase

#: un tour dont UN appel relit 15,9 M de jetons de contexte, au-dessus du
#: plafond du harnais deepseek (250 k, #6677)
GROS_TOUR = "100000,15900000,500"
#: un tour calme : deux étapes de 200 k de contexte (sous le plafond 250 k),
#: 400 k relus au total
PETIT_TOUR = "50000,150000,100;50000,150000,100"


class LectureDuFluxTest(unittest.TestCase):
    def test_usage_par_etape_du_flux_dsh(self):
        lecteur = adapters.DshStream()
        ligne = json.dumps({"type": "status", "phase": "step_end", "turn": 3, "step": 1,
                            "usage": {"inputTokens": 12, "cacheReadTokens": 30,
                                      "outputTokens": 4}})
        self.assertEqual(lecteur.parse(ligne)["usage"]["inputTokens"], 12)
        self.assertEqual(lecteur.parse(json.dumps(
            {"type": "session", "sessionId": "session-x"}))["session"], "session-x")

    def test_usage_normalise_pour_chaque_harnais(self):
        self.assertEqual(adapters.usage_tokens(
            {"input_tokens": 5, "cache_read_input_tokens": 7, "output_tokens": 2}), (5, 7, 2))
        self.assertEqual(adapters.usage_tokens(
            {"input_tokens": 9, "cached_input_tokens": 6, "output_tokens": 1}), (9, 6, 1))
        self.assertEqual(adapters.usage_tokens(
            {"inputTokens": 3, "cacheReadTokens": 8, "outputTokens": 4}), (3, 8, 4))
        self.assertEqual(adapters.usage_tokens({"inputTokens": "x"}), (0, 0, 0))
        self.assertEqual(adapters.usage_tokens(None), (0, 0, 0))

    def test_session_du_flux_lue_en_camel_case(self):
        evenements = [{"type": "session", "sessionId": "session-a"},
                      {"type": "status", "phase": "step_end"},
                      {"type": "session", "sessionId": "session-b"}]
        self.assertEqual(cost._last_session(evenements), "session-b")

    def test_jetons_relus_par_harnais(self):
        ds = cost.TurnUsage("a", "deepseek", "m", 0.0, input_tokens=10,
                            cached_input_tokens=90, output_tokens=1)
        self.assertEqual(ds.reread_tokens, 100)
        # Codex compte déjà le cache dans l'entrée
        cx = cost.TurnUsage("a", "codex", "m", 0.0, input_tokens=100,
                            cached_input_tokens=90, output_tokens=1)
        self.assertEqual(cx.reread_tokens, 100)

    def test_plafond_en_jetons_lisible(self):
        self.assertEqual(parse_token_count("15M"), 15_000_000)
        self.assertEqual(parse_token_count("1.5m"), 1_500_000)
        self.assertEqual(parse_token_count("500k"), 500_000)
        self.assertEqual(parse_token_count("0"), 0)
        self.assertEqual(parse_token_count("20_000_000"), 20_000_000)
        for mauvais in ("", "-1", "abc", "inf", "nan", "3G"):
            with self.assertRaises(ValueError, msg=mauvais):
                parse_token_count(mauvais)


class _Base(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE turn_costs, spend_pending CASCADE")

    def _worker(self, name: str, harness: str = "deepseek", **cfg_extra):
        cfg = dataclasses.replace(self.cfg, **cfg_extra) if cfg_extra else self.cfg
        runner = Runner(cfg, self.db, once=True)
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, harness, cwd=cwd)
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return runner, worker

    #: barème de TEST : le cache de `pro` coûte dix fois celui de `flash`
    BAREME = {"deepseek-flash": [1.0, 0.01, 2.0], "deepseek-pro": [10.0, 0.1, 20.0]}

    def _env(self, usage: str = ""):
        bareme = os.path.join(self.tmp, "prices.json")
        with open(bareme, "w", encoding="utf-8") as fh:
            json.dump(self.BAREME, fh)
        env = {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
               "AMEESH_TEST_DSH_USAGE": usage, "AMEESH_PRICES": bareme}
        return mock.patch.dict(os.environ, env, clear=False)

    def _env_claude(self, appels: list):
        return mock.patch.dict(os.environ, {
            "AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
            "AMEESH_TEST_CLAUDE_CALLS": json.dumps(appels)}, clear=False)

    def _tour(self, worker, texte: str = "travail") -> bool:
        return worker.run_turn({"kind": "prompt", "prompt": texte, "ids": []})

    def _lignes(self, agent: str) -> list[dict]:
        return self.db.query("SELECT session, model, usd, input_tokens, cached_input_tokens,"
                             " output_tokens FROM turn_costs WHERE agent = %s ORDER BY id",
                             (agent,))


class GrandLivreDeepSeekTest(_Base):
    def test_session_et_modele_du_tour_enregistres(self):
        runner, worker = self._worker("ds-gl")
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        ligne = self._lignes("ds-gl")[-1]
        self.assertEqual(ligne["session"], "dsh-session-1")
        # le défaut du descripteur est passé explicitement : modèle connu
        self.assertEqual(ligne["model"], "deepseek-flash")
        self.assertEqual((int(ligne["input_tokens"]), int(ligne["cached_input_tokens"])),
                         (100_000, 300_000))
        argv = self.turns()[-1]["argv"]
        self.assertIn("--patch", argv)
        with open(argv[argv.index("--patch") + 1], encoding="utf-8") as fh:
            self.assertIn("model: deepseek-flash", fh.read())
        self.assertEqual(worker.last_turn_reread, 400_000)
        self.assertEqual(worker.last_turn_reread_session, "dsh-session-1")

    def test_tarif_du_modele_configure_pas_le_maximum(self):
        """Audit du 2026-10-10 : modèle « inconnu » = barème `pro` (le plus
        cher), estimation 12,7 fois au-dessus du solde réel. Le tour est
        facturé au tarif du modèle passé au harnais."""
        runner, worker = self._worker("ds-tarif")
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        ligne = self._lignes("ds-tarif")[-1]
        flash = (100_000 * 1.0 + 300_000 * 0.01 + 200 * 2.0) / 1e6
        self.assertAlmostEqual(float(ligne["usd"]), flash, places=6)
        self.assertLess(float(ligne["usd"]), (100_000 * 10.0 + 300_000 * 0.1) / 1e6)

    def test_marqueur_rejoue_n_ecrit_pas_de_doublon(self):
        """Constat du 2026-10-10 (deepseek3/4, 06:04 et 06:05) : l'exécuteur
        arrêté entre l'écriture de la ligne et l'effacement du marqueur ; le
        suivant réparait en réécrivant la même ligne."""
        runner, worker = self._worker("ds-dbl")
        vrai_clear = registry.pending_spend_clear
        appels = []

        def clear_en_panne(db, name, *reste):
            appels.append(name)
            if len(appels) == 1:
                raise db_mod.DbError("connexion perdue après l'écriture")
            return vrai_clear(db, name, *reste)  # #1469 : effacement conditionnel

        with self._env(PETIT_TOUR), \
                mock.patch.object(registry, "pending_spend_clear", clear_en_panne):
            self.assertTrue(self._tour(worker))
            self.assertTrue(worker._compta_en_echec)
            self.assertIsNotNone(registry.pending_spend_get(self.db, "ds-dbl"))
            # un exécuteur suivant (ou ce worker) répare le marqueur resté
            suivant = AgentWorker(runner, registry.get(self.db, "ds-dbl"),
                                  {"lease_epoch": worker.epoch})
            self.addCleanup(suivant.watchdog_stop.set)
            suivant._compta_repare()
        self.assertEqual(len(self._lignes("ds-dbl")), 1, "une seule ligne pour le tour")
        self.assertIsNone(registry.pending_spend_get(self.db, "ds-dbl"))
        self.assertFalse(suivant._compta_en_echec)

    def test_modele_regle_par_ameesh_set_prime(self):
        runner, worker = self._worker("ds-pro")
        registry.upsert(self.db, "ds-pro", model="deepseek-pro")
        worker.agent = registry.get(self.db, "ds-pro")
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        self.assertEqual(self._lignes("ds-pro")[-1]["model"], "deepseek-pro")

    def test_alerte_session_trop_grosse_voit_deepseek(self):
        # #4448 : l'alerte mesure la même somme de session que la rotation
        # (entrée non cachée + sortie ; le cache DeepSeek n'entre pas dans
        # cette somme) : 100 000 + 500 pour ce tour. Le seuil et le minimum
        # sont abaissés pour que ce tour unique reste au-dessus.
        runner, worker = self._worker("ds-al", context_max_tokens=0.0,
                                      session_max_tokens=100_000.0,
                                      session_min_turns=1)
        with self._env(GROS_TOUR):
            self.assertTrue(self._tour(worker))
        alertes = [a for a in exploitation.alerts(worker.cfg, self.db)
                   if a["type"] == "session_too_big"]
        self.assertEqual([(a["agent"], a["value"], a["session"]) for a in alertes],
                         [("ds-al", 100_500, "dsh-session-1")])

    def test_taille_de_session_mesuree_pour_deepseek(self):
        runner, worker = self._worker("ds-taille", session_min_turns=1,
                                      session_max_tokens=150_000.0,
                                      session_max_turn_seconds=1e9)
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        # entrée non relue + sortie de chaque étape (mesure L11 de la taille)
        self.assertEqual(worker.session_tokens, 100_200.0)
        self.assertFalse(worker.rotation_due())
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        self.assertTrue(worker.rotation_due(), "la rotation sur la taille s'applique")


class PlafondDeContexteTest(_Base):
    def test_au_dela_du_plafond_la_session_tourne_avec_resume(self):
        runner, worker = self._worker("ds-cap")
        # #6677 : le harnais deepseek a son propre plafond (250 k), lu avant
        # le défaut global de 15 M.
        self.assertEqual(worker.context_max_tokens(), 250_000)
        with self._env(GROS_TOUR):
            self.assertTrue(self._tour(worker, "premier tour"))
            self.assertEqual(registry.get(self.db, "ds-cap")["session_id"], "dsh-session-1")
            self.assertTrue(worker.context_rotation_due())
            self.assertTrue(worker.rotation_forcee,
                            "la clôture au plafond force la rotation qui suit")
            # un seul tour suffit : pas de minimum de tours pour le plafond
            self.assertLess(worker.session_turns, self.cfg.session_min_turns)
            with mock.patch.object(worker, "_fil_note") as note:
                self.assertTrue(worker.maybe_rotate())
        self.assertTrue(any("context cap" in str(appel) for appel in note.call_args_list),
                        "la rotation est tracée dans le fil avec sa raison")
        self.assertIsNone(registry.get(self.db, "ds-cap")["session_id"])
        self.assertTrue(worker.resume_summary)
        self.assertEqual(worker.last_turn_reread, 0)
        self.assertFalse(worker.context_rotation_due())
        historique = os.path.join(worker.state_dir, "session-history.jsonl")
        with open(historique, encoding="utf-8") as fh:
            self.assertEqual(json.loads(fh.readline())["session"], "dsh-session-1")
        # le résumé a été demandé DANS l'ancienne session
        resume_argv = self.turns()[-1]["argv"]
        self.assertIn("dsh-session-1", resume_argv)
        self.assertIn(adapters.SUMMARY_PROMPT, " ".join(resume_argv))
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker, "tour suivant"))
        argv = self.turns()[-1]["argv"]
        self.assertNotIn("--session-id", argv, "session neuve")
        self.assertIn("Session resumed after rotation", " ".join(argv))

    def test_sous_le_plafond_rien_ne_tourne(self):
        runner, worker = self._worker("ds-sous")
        # 200 k de contexte, sous les 250 k du harnais deepseek
        self.assertEqual(worker.context_max_tokens(), 250_000)
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
            self.assertFalse(worker.context_rotation_due())
            self.assertFalse(worker.maybe_rotate())
        self.assertEqual(registry.get(self.db, "ds-sous")["session_id"], "dsh-session-1")

    def test_juste_sous_le_plafond_la_session_tourne(self):
        """#7825 : un tour fini à 245 k (plafond 250 k) n'est pas clos, mais le
        suivant franchirait le plafond dès ses premiers appels : la session
        tourne à partir du plafond moins sa marge (237,5 k)."""
        runner, worker = self._worker("ds-marge")
        self.assertEqual(worker.context_rotation_threshold(), 237_500)
        with self._env("30000,200000,100"):   # contexte 230 k
            self.assertTrue(self._tour(worker))
        self.assertIsNone(worker.last_turn_closed)
        self.assertFalse(worker.context_rotation_due())
        with self._env("45000,200000,100"):   # contexte 245 k
            self.assertTrue(self._tour(worker))
            self.assertIsNone(worker.last_turn_closed, "sous le plafond : tour non clos")
            self.assertTrue(worker.context_rotation_due())
            with mock.patch.object(worker, "_fil_note"):
                self.assertTrue(worker.maybe_rotate())
        self.assertIsNone(registry.get(self.db, "ds-marge")["session_id"])

    def test_la_rotation_ne_tourne_pas_sur_l_avant_d_une_compaction_sans_apres(self):
        """CTX-03 (#9920) : une compaction native sans après laisse le
        contexte d'avant comme mesure ; il n'est pas frais. Le tour suivant
        (sans compaction) rend la mesure au plafond dur ; jamais de rotation
        sur l'ancien."""
        _runner, worker = self._worker("ds-compact-sans-apres")
        worker.last_turn_context = 245_000
        worker.last_turn_context_session = "dsh-session-1"
        worker._context_observation = {
            "session": "dsh-session-1",
            "compaction": {"pre": 245_000, "post": None}}
        with mock.patch.object(worker, "current_session",
                               return_value="dsh-session-1"):
            self.assertFalse(worker.context_rotation_due())
            # Tour suivant : le document observé ne porte plus de compaction.
            worker._context_observation = {
                "session": "dsh-session-1", "compaction": None}
            self.assertTrue(worker.context_rotation_due())

    def test_la_cloture_au_plafond_apres_compaction_sans_apres_differe_la_rotation(self):
        """CTX-03 (#9920) B impl-11 : la comptabilité publie l'observation
        puis l'efface avant la clôture ; le drapeau figé par
        `_keep_last_context` doit tenir la rotation forcée du chemin non
        résident, sinon la garde de `context_rotation_due` ne sert à rien."""
        _runner, worker = self._worker("ds-clos-compact")
        worker.last_turn_context = 300_000
        worker.last_turn_context_session = "dsh-session-1"
        worker._context_observation = {
            "session": "dsh-session-1",
            "compaction": {"pre": 300_000, "post": None}}
        worker._keep_last_context()
        self.assertTrue(worker._last_context_stale)
        # Ce que fait `_publier_contexte`, appelé par `_compta_termine` :
        worker._context_observation = None
        with mock.patch.object(worker, "_sweep_child_reports"), \
                mock.patch.object(worker, "_fil_note"):
            worker._turn_closed("context cap (250000)", 1.0)
        self.assertTrue((worker.last_turn_closed or "").startswith("context cap"))
        self.assertIsNone(worker.rotation_forcee)
        # La mesure fraîche du tour suivant rend la main au plafond dur.
        worker._context_observation = {
            "session": "dsh-session-1", "compaction": None}
        worker._keep_last_context()
        self.assertFalse(worker._last_context_stale)

    def test_la_mesure_restauree_d_un_avant_de_compaction_ne_tourne_pas(self):
        """CTX-03 (#9920) : la mesure gardée par l'exécuteur précédent peut
        être l'avant d'une compaction sans après ; le marqueur `stale` empêche
        la rotation du passage, le premier tour frais la remplace."""
        from ameesh.runner import LAST_CONTEXT_STATE
        _runner, worker = self._worker("ds-relance-compact")
        os.makedirs(worker.state_dir, exist_ok=True)
        with open(os.path.join(worker.state_dir, LAST_CONTEXT_STATE), "w",
                  encoding="utf-8") as fh:
            fh.write("245000 dsh-session-1 stale")
        worker._last_context_restore = True
        with mock.patch.object(worker, "current_session",
                               return_value="dsh-session-1"):
            self.assertFalse(worker.context_rotation_due())
            worker.last_turn_context = 245_000
            worker.last_turn_context_session = "dsh-session-1"
            worker._context_observation = {
                "session": "dsh-session-1", "compaction": None}
            worker._keep_last_context()
            self.assertFalse(worker._last_context_stale)
            self.assertTrue(worker.context_rotation_due())

    def test_la_mesure_survit_au_redemarrage_de_l_executeur(self):
        """#7825 : un exécuteur relancé entre une clôture au plafond et le tour
        suivant ne garde ni `rotation_forcee` ni la mesure en mémoire ; il la
        relit dans l'état local et tourne avant de reprendre la session."""
        runner, worker = self._worker("ds-relance")
        with self._env(GROS_TOUR):
            self.assertTrue(self._tour(worker))
        with open(os.path.join(worker.state_dir, "last_turn_context"),
                  encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "16000000 dsh-session-1")
        # worker neuf : rien en mémoire
        worker.rotation_forcee = None
        worker.last_turn_context = worker.last_turn_context_session = None
        worker.last_turn_reread, worker.last_turn_reread_session = 0, None
        worker._last_context_restore = True
        self.assertTrue(worker.context_rotation_due())
        self.assertEqual(worker.last_turn_context_reread(),
                         (16_000_000, "dsh-session-1"))
        # la mesure d'une autre session (remplaçant, rotation faite) est ignorée
        worker.last_turn_context = worker.last_turn_context_session = None
        worker._last_context_restore = True
        registry.set_session(self.db, "ds-relance", "session-du-remplacant")
        worker.agent = registry.get(self.db, "ds-relance")
        self.assertFalse(worker.context_rotation_due())
        # la relecture n'a lieu qu'une fois, avant le premier tour du worker
        with open(os.path.join(worker.state_dir, "last_turn_context"), "w",
                  encoding="utf-8") as fh:
            fh.write("16000000 session-du-remplacant")
        worker.last_turn_context = worker.last_turn_context_session = None
        self.assertFalse(worker.context_rotation_due())

    def test_tour_deepseek_clos_a_250k_et_tour_claude_laisse(self):
        """#6677 : pendant un tour, le plafond lu est celui du harnais
        effectivement lancé — deepseek ferme à 250 k, claude reste au défaut
        global (15 M) pour le même contexte."""
        _runner, deepseek = self._worker("ds-250")
        with self._env("100000,200000,500"):   # contexte 300 k
            self.assertTrue(self._tour(deepseek))
        self.assertTrue((deepseek.last_turn_closed or "").startswith("context cap"))
        self.assertTrue(deepseek.rotation_forcee)
        _runner, claude = self._worker("cl-250", harness="claude")
        with self._env_claude([{"reread": 300000, "tool": True}]):
            self.assertTrue(self._tour(claude))
        self.assertIsNone(claude.last_turn_closed)
        self.assertFalse(claude.rotation_forcee)

    def test_la_somme_des_appels_ne_tourne_pas(self):
        """#2336 : 400 k relus en deux étapes de 200 k dans une session de
        200 k ne dépassent pas le plafond du harnais (250 k) — la somme du
        tour n'est pas une taille de contexte."""
        runner, worker = self._worker("ds-somme")
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        self.assertEqual(worker.last_turn_reread, 400_000)
        self.assertEqual(worker.last_turn_context_reread(),
                         (200_000, "dsh-session-1"))
        self.assertFalse(worker.context_rotation_due())

    def test_reglage_par_agent(self):
        runner, worker = self._worker("ds-reg")
        with self._env(PETIT_TOUR):
            self.assertTrue(self._tour(worker))
        # 200 k de contexte : sous le plafond du harnais (250 k)
        self.assertFalse(worker.context_rotation_due())
        # plafond propre à l'agent, sous le contexte du dernier appel
        proc = self.mesh("set", "ds-reg", "context_max_tokens=150k")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("context=150000", proc.stdout)
        worker.agent = registry.get(self.db, "ds-reg")
        self.assertEqual(worker.context_max_tokens(), 150_000)
        self.assertTrue(worker.context_rotation_due())
        # 0 = désactivé
        self.assertEqual(self.mesh("set", "ds-reg", "context_max_tokens=0").returncode, 0)
        worker.agent = registry.get(self.db, "ds-reg")
        self.assertFalse(worker.context_rotation_due())
        # vide = défaut du harnais (250 k), pas le défaut global ; valeur
        # illisible refusée
        self.assertEqual(self.mesh("set", "ds-reg", "context_max_tokens=").returncode, 0)
        self.assertIsNone(registry.get(self.db, "ds-reg")["context_max_tokens"])
        worker.agent = registry.get(self.db, "ds-reg")
        self.assertEqual(worker.context_max_tokens(), 250_000)
        self.assertFalse(worker.context_rotation_due())
        self.assertEqual(self.mesh("set", "ds-reg", "context_max_tokens=beaucoup").returncode, 2)
        self.assertEqual(self.mesh("set", "ds-reg", "context_max_tokens=-3").returncode, 2)

    def test_plafond_du_harnais_laisse_l_autre_harnais_et_cede_a_l_agent(self):
        """#6677 : le plafond suit le harnais du tour ; un réglage par agent
        garde la priorité ; un exécuteur N-1 sans valeur par harnais garde le
        défaut global."""
        _runner, deepseek = self._worker("ds-harnais")
        _runner, claude = self._worker("cl-harnais", harness="claude")
        _runner, codex = self._worker("cx-harnais", harness="codex")
        now = time.time()
        # deepseek 250 k, codex 100 k (#11123), le tour claude reste au
        # défaut global (15 M)
        self.assertEqual(deepseek.context_max_tokens(), 250_000)
        self.assertEqual(codex.context_max_tokens(), 100_000)
        self.assertEqual(claude.context_max_tokens(), 15_000_000)
        self.assertIsNone(deepseek.turn_close_due(now, 249_999, now=now))
        self.assertIn("context cap", deepseek.turn_close_due(now, 250_000, now=now))
        self.assertIsNone(codex.turn_close_due(now, 99_999, now=now))
        self.assertIn("context cap", codex.turn_close_due(now, 100_000, now=now))
        self.assertIsNone(claude.turn_close_due(now, 250_000, now=now))
        self.assertIn("context cap", claude.turn_close_due(now, 15_000_000, now=now))
        # un réglage par agent l'emporte sur le défaut du harnais
        storage.of(self.db).operations.set_settings(
            "ds-harnais", {"context_max_tokens": "400000"})
        deepseek.agent = registry.get(self.db, "ds-harnais")
        self.assertEqual(deepseek.context_max_tokens(), 400_000)
        self.assertIsNone(deepseek.turn_close_due(now, 300_000, now=now))
        self.assertIn("context cap", deepseek.turn_close_due(now, 400_000, now=now))
        # un exécuteur N-1, sans table par harnais, garde le défaut global
        _runner, ancien = self._worker("ds-n1", context_max_tokens_by_harness={})
        self.assertEqual(ancien.context_max_tokens(), 15_000_000)

    def test_list_json_rend_le_plafond(self):
        runner, worker = self._worker("ds-list")
        self.assertEqual(self.mesh("set", "ds-list", "context_max_tokens=20M").returncode, 0)
        proc = self.mesh("list", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        row = next(r for r in json.loads(proc.stdout) if r["name"] == "ds-list")
        self.assertEqual((row["context_max_tokens"], row["context_max_tokens_set"]),
                         (20_000_000, 20_000_000))

    def test_politique_jamais_s_en_dispense(self):
        runner, worker = self._worker("ds-jamais")
        storage.of(self.db).operations.set_settings("ds-jamais", {"session_policy": "jamais"})
        worker.agent = registry.get(self.db, "ds-jamais")
        with self._env(GROS_TOUR):
            self.assertTrue(self._tour(worker))
            self.assertFalse(worker.context_rotation_due())
            self.assertFalse(worker.maybe_rotate())

    def test_releve_d_une_autre_session_ignore(self):
        runner, worker = self._worker("ds-autre")
        with self._env(GROS_TOUR):
            self.assertTrue(self._tour(worker))
        registry.set_session(self.db, "ds-autre", "session-du-remplacant")
        worker.agent = registry.get(self.db, "ds-autre")
        self.assertFalse(worker.context_rotation_due())

    def test_resume_en_echec_garde_la_session(self):
        runner, worker = self._worker("ds-echec")
        with self._env(GROS_TOUR):
            self.assertTrue(self._tour(worker))
        with mock.patch.object(worker, "run_turn", return_value=False):
            self.assertFalse(worker.maybe_rotate())
        self.assertEqual(registry.get(self.db, "ds-echec")["session_id"], "dsh-session-1")


class PlafondParHarnaisConfigTest(unittest.TestCase):
    """#6677 : le défaut par harnais est une valeur d'exécuteur compilée,
    lue au chargement et prioritaire sur le défaut global."""

    def _load(self, payload: dict):
        tmp = tempfile.mkdtemp(prefix="ameesh-6677-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return config_mod.load(env={"AMEESH_CONFIG": path},
                               register_credentials=False)

    def test_defaut_compile_du_harnais(self):
        cfg = config_mod.load(register_credentials=False)
        self.assertEqual(cfg.context_max_tokens_by_harness,
                         {"deepseek": 250_000.0, "codex": 100_000.0})
        self.assertEqual(exploitation.effective_context_max(
            cfg, {"harness": "deepseek"}), 250_000)
        self.assertEqual(exploitation.effective_context_max(
            cfg, {"harness": "claude"}), 15_000_000)
        self.assertEqual(exploitation.context_max_tokens_source(
            cfg, {"harness": "codex"}), (100_000, "harness:codex"))
        self.assertEqual(exploitation.effective_context_max(
            cfg, {"harness": "codex"}), 100_000)

    def test_le_fichier_change_ou_retire_la_valeur(self):
        cfg = self._load({"context_max_tokens_by_harness": {"deepseek": 300000}})
        self.assertEqual(exploitation.effective_context_max(
            cfg, {"harness": "deepseek"}), 300_000)
        # une table vide rend le défaut global au harnais (exécuteur N-1)
        cfg = self._load({"context_max_tokens_by_harness": {}})
        self.assertEqual(exploitation.effective_context_max(
            cfg, {"harness": "deepseek"}), 15_000_000)

    def test_valeur_illisible_refusee(self):
        for bad in ({"deepseek": -1}, {"deepseek": "beaucoup"},
                    {"deepseek": True}, ["deepseek"]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as caught:
                self._load({"context_max_tokens_by_harness": bad})
            self.assertIn("context_max_tokens_by_harness", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
