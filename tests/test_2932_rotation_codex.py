# SPDX-License-Identifier: AGPL-3.0-only
"""#2932 : la rotation d'un agent Codex juge sur le contexte du dernier appel.

Constat du 2026-10-21 : 161 des 202 rotations des 24 h précédentes étaient
chez les agents Codex (cx2 : 43 rotations pour 109 tours), à des « contextes »
de 445 k à 13,4 M jetons, au-delà de toute fenêtre réelle. `codex exec --json`
ne publie que l'usage cumulé de fin de tour ; sans relevé d'appel dans le
flux, `context_rotation_due` retombait sur le grand livre, la somme des
relectures du tour, que #2336 a écartée comme mesure du plafond. Le contexte
du dernier appel se lit dans le journal de session du fil
(`info.last_token_usage` du dernier `token_count`). Postgres réel ; faux
harnais `codex` du banc ; journaux factices (jamais `~/.codex`).
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from ameesh import adapters, context_corpus, cost, registry, storage
from ameesh.runner import AgentWorker, Runner

from .support import FAKEBIN, PgTestCase

FIL = "codex-thread-1"  # le fil du faux harnais


def _appel(entree: int) -> dict:
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": entree, "cached_input_tokens": entree},
        "last_token_usage": {"input_tokens": entree, "cached_input_tokens": entree - 1000,
                             "output_tokens": 50}}}}


def _journal(sessions: str, fil: str, appels: list, fin: list | None = None) -> str:
    """Un journal de session Codex : un tour, un `token_count` par appel."""
    dossier = os.path.join(sessions, "2026", "10", "21")
    os.makedirs(dossier, exist_ok=True)
    path = os.path.join(dossier, "rollout-2026-10-21T01-00-00-%s.jsonl" % fil)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": "task_started"}}) + "\n")
        for entree in appels:
            fh.write(json.dumps(_appel(entree)) + "\n")
        for event in fin or []:
            fh.write(json.dumps(event) + "\n")
    return path


class JournalDeSessionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ameesh-2932-")
        self.sessions = os.path.join(self.tmp, "sessions")
        self.book = cost.CostBook(state_dir=self.tmp, codex_sessions=self.sessions)

    def test_dernier_appel_pas_le_cumul(self):
        _journal(self.sessions, FIL, [60_000] * 9 + [61_000], fin=[
            # relevé de jauge seul (sans `info`), puis une ligne illisible
            {"type": "event_msg", "payload": {"type": "token_count", "info": None,
                                              "rate_limits": {}}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": [1]}},
        ])
        usage = self.book.codex_last_call_usage(FIL)
        self.assertEqual(usage["input_tokens"], 61_000)

    def test_journal_absent_ou_muet(self):
        self.assertIsNone(self.book.codex_last_call_usage(FIL))
        self.assertIsNone(self.book.codex_last_call_usage(None))
        _journal(self.sessions, FIL, [])
        self.assertIsNone(self.book.codex_last_call_usage(FIL))


class RotationCodexTest(PgTestCase):
    PLAFOND = 400_000

    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE turn_costs, spend_pending CASCADE")
        self.sessions = os.path.join(self.tmp, "codex-sessions")

    def _worker(self, name: str, *, reglage: bool = True):
        runner = Runner(self.cfg, self.db, once=True)
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, "codex", cwd=cwd)
        if reglage:
            storage.of(self.db).operations.set_settings(
                name, {"context_max_tokens": str(self.PLAFOND)})
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return worker

    def _tour(self, worker) -> bool:
        # dix appels de 60 k : 600 k relus au tour, cumul de fin de tour
        env = {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
               "AMEESH_CODEX_SESSIONS": self.sessions,
               "AMEESH_TEST_CODEX_USAGE": json.dumps({
                   "input_tokens": 600_000, "cached_input_tokens": 590_000,
                   "output_tokens": 500})}
        with mock.patch.dict(os.environ, env, clear=False):
            return worker.run_turn({"kind": "prompt", "prompt": "travail", "ids": []})

    def test_la_somme_des_appels_ne_tourne_pas(self):
        """Dix appels à 60 k (somme 600 k, plafond 400 k) : pas de rotation."""
        _journal(self.sessions, FIL, [60_000] * 10)
        worker = self._worker("cx-somme")
        self.assertTrue(self._tour(worker))
        self.assertEqual(worker.current_session(), FIL)
        self.assertGreaterEqual(worker.last_turn_reread, 600_000)  # le grand livre
        self.assertEqual(worker.last_turn_context_reread(), (60_000, FIL))
        self.assertFalse(worker.context_rotation_due())

    def test_cumul_au_dela_du_seuil_ne_tourne_pas(self):
        """#10958 : 600 k cumulés > seuil de session (150 k) mais contexte
        à 60 k sous le plafond (400 k) : pas de rotation."""
        _journal(self.sessions, FIL, [60_000] * 10)
        worker = self._worker("cx-cumul")
        for _ in range(3):
            self.assertTrue(self._tour(worker))
        self.assertGreaterEqual(worker.session_tokens, worker.session_max_tokens())
        self.assertGreaterEqual(worker.session_turns, 3)
        self.assertFalse(worker.context_rotation_due())
        self.assertFalse(worker.rotation_due())
        with mock.patch.object(worker, "_rotate") as rotation:
            self.assertFalse(worker.maybe_rotate())
            rotation.assert_not_called()

    def test_un_dernier_appel_au_dela_du_plafond_tourne(self):
        _journal(self.sessions, FIL, [60_000] * 9 + [450_000])
        worker = self._worker("cx-gros")
        self.assertTrue(self._tour(worker))
        self.assertEqual(worker.last_turn_context_reread(), (450_000, FIL))
        self.assertTrue(worker.context_rotation_due())
        with mock.patch.object(worker, "_rotate", return_value=True) as rotation, \
                mock.patch.object(worker, "_rotation_allowed", return_value=True):
            self.assertTrue(worker.maybe_rotate())
            rotation.assert_called_once()
            self.assertIn("context cap", rotation.call_args[0][0])

    def test_plafond_par_defaut_codex_100k(self):
        """#11123 : sans réglage d'agent, Codex tourne dès 95 k (plafond par
        défaut 100 k moins la marge de 5 %)."""
        worker = self._worker("cx-defaut", reglage=False)
        self.assertEqual(worker.context_max_tokens(), 100_000)
        self.assertEqual(worker.context_rotation_threshold(), 95_000)
        _journal(self.sessions, FIL, [60_000] * 9 + [94_999])
        self.assertTrue(self._tour(worker))
        self.assertEqual(worker.last_turn_context_reread(), (94_999, FIL))
        self.assertFalse(worker.context_rotation_due())
        _journal(self.sessions, FIL, [60_000] * 9 + [95_000])
        self.assertTrue(self._tour(worker))
        self.assertEqual(worker.last_turn_context_reread(), (95_000, FIL))
        self.assertTrue(worker.context_rotation_due())
        with mock.patch.object(worker, "_rotate", return_value=True) as rotation, \
                mock.patch.object(worker, "_rotation_allowed", return_value=True):
            self.assertTrue(worker.maybe_rotate())
            rotation.assert_called_once()
            self.assertIn("context cap: 95000 tokens in context (cap 100000, "
                          "rotation from 95000)", rotation.call_args[0][0])
        # un réglage d'agent (400 k ici) garde la priorité sur le défaut
        agent = self._worker("cx-reglable")
        self.assertEqual(agent.context_max_tokens(), 400_000)
        self.assertEqual(agent.context_rotation_threshold(), 380_000)

    def test_journal_illisible_ne_tourne_pas_sur_la_somme(self):
        """Sans journal, le grand livre garde la somme (alerte), mais la
        rotation ne tourne pas sur elle."""
        worker = self._worker("cx-sans")
        self.assertTrue(self._tour(worker))
        self.assertIsNone(worker.last_turn_context)
        self.assertGreaterEqual(worker.last_turn_reread, 600_000)
        self.assertEqual(worker.current_session(), FIL)
        self.assertFalse(worker.context_rotation_due())

    def test_worker_relance_ne_tourne_pas_sur_la_somme(self):
        """Worker relancé : plus de relevé d'appel en mémoire, le grand livre
        seul ne fait pas tourner une session Codex."""
        _journal(self.sessions, FIL, [60_000] * 10)
        worker = self._worker("cx-relance")
        self.assertTrue(self._tour(worker))
        worker.last_turn_context = worker.last_turn_context_session = None
        self.assertGreaterEqual(worker.last_turn_reread, 600_000)
        self.assertFalse(worker.context_rotation_due())


class GardeCodexEnVolTest(PgTestCase):
    """#11507 : Codex ne publie aucun usage d'appel en vol ; le contexte du
    tour se relit dans son journal au point sûr. Constat du 30/12 : codex3 à
    208 k pour un plafond de 100 k, aucune clôture avant la fin du tour."""

    PLAFOND = 100_000
    _worker = RotationCodexTest._worker

    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE turn_costs, spend_pending CASCADE")
        self.sessions = os.path.join(self.tmp, "codex-sessions")

    def _tour_long(self, worker, dernier: int, attente: str = "30") -> bool:
        env = {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
               "AMEESH_TEST_CODEX_JOURNAL": self.sessions,
               "AMEESH_CODEX_SESSIONS": self.sessions,
               "AMEESH_TEST_CODEX_LAST_USAGE": json.dumps({
                   "input_tokens": dernier, "cached_input_tokens": dernier - 1000,
                   "output_tokens": 50}),
               "AMEESH_TEST_CODEX_TOOL_THEN_SLEEP": attente}
        with mock.patch.dict(os.environ, env, clear=False):
            return worker.run_turn({"kind": "prompt", "prompt": "travail", "ids": []})

    def test_tour_long_au_dela_du_plafond_clos_puis_rotation(self):
        worker = self._worker("cx-vol")
        debut = time.monotonic()
        self._tour_long(worker, 208_418)
        self.assertLess(time.monotonic() - debut, 25)  # clos, pas les 30 s
        self.assertTrue((worker.last_turn_closed or "").startswith("context cap"),
                        worker.last_turn_closed)
        self.assertEqual(worker.last_turn_context_reread(), (208_418, FIL))
        self.assertTrue(worker.context_rotation_due())

    def test_journal_sous_le_plafond_ne_clot_pas(self):
        worker = self._worker("cx-vol-sous")
        self._tour_long(worker, 60_000, attente="0.2")
        self.assertIsNone(worker.last_turn_closed)
        self.assertEqual(worker.last_turn_context_reread(), (60_000, FIL))
        self.assertFalse(worker.context_rotation_due())

    def test_journal_d_un_tour_precedent_ignore(self):
        """Un journal sans `task_started` dans la fenêtre du tour : rien."""
        _journal(self.sessions, FIL, [208_418])
        worker = self._worker("cx-vol-ancien")
        self.assertIsNone(worker.codex_live_context(FIL, time.time()))

    def test_relecture_bornee_dans_le_temps(self):
        worker = self._worker("cx-vol-cadence")
        with mock.patch.object(cost.CostBook, "codex_turn_last_call_usage",
                               return_value={"usage": {"input_tokens": 120_000}}) as lu:
            self.assertEqual(worker.codex_live_context(FIL, 0.0, now=100.0), 120_000)
            self.assertIsNone(worker.codex_live_context(FIL, 0.0, now=110.0))
            self.assertEqual(worker.codex_live_context(FIL, 0.0, now=116.0), 120_000)
            self.assertIsNone(worker.codex_live_context(None, 0.0, now=200.0))
        self.assertEqual(lu.call_count, 2)


class BriefRotationBorneTest(PgTestCase):
    """#11507 : le brief de rotation — rotation normale sur résumé agent
    comprise — est borné en jetons au premier tour de la session neuve.
    Constat : une session peut « repartir presque pleine » après rotation si
    le résumé n'est pas borné en jetons.

    Témoin : la borne est CONSERVATRICE et vérifiée sur la taille réelle du
    brief, pas par la même estimation que celle qui le coupe. Chaque jeton
    d'un tokenizer BPE/SentencePiece/par caractères couvre au moins un octet
    UTF-8 du texte ; borner les octets du brief à `ROTATION_BRIEF_MAX_TOKENS`
    garantit donc le nombre réel de jetons sous ce seuil, même pour un texte
    dense en identifiants, code ou caractères, où `ceil(octets / 3)` sous-
    estimerait."""

    PLAFOND = 100_000

    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE turn_costs, spend_pending CASCADE")
        self.sessions = os.path.join(self.tmp, "codex-sessions")

    def _worker(self, name: str):
        runner = Runner(self.cfg, self.db, once=True)
        cwd = os.path.join(self.tmp, "work", name)
        os.makedirs(cwd, exist_ok=True)
        self.register(name, "codex", cwd=cwd)
        storage.of(self.db).operations.set_settings(
            name, {"context_max_tokens": str(self.PLAFOND)})
        lease = registry.claim(self.db, name, runner.runner_id, 3600)
        self.assertIsNotNone(lease)
        worker = AgentWorker(runner, registry.get(self.db, name), lease)
        self.addCleanup(worker.watchdog_stop.set)
        return worker

    def test_la_borne_en_jetons_est_la_borne_conservatrice_des_octets(self):
        # texte dense (identifiants, code, suite de caractères) : le nombre
        # d'octets UTF-8 minore le nombre réel de jetons, jamais l'inverse
        dense = ("alpha_9Z = beta[012]; " * 40 + "é" * 100)
        self.assertEqual(adapters.token_upper_bound(dense),
                         len(dense.encode("utf-8")))
        self.assertEqual(adapters.token_upper_bound("é"), 2)  # deux octets
        self.assertEqual(adapters.token_upper_bound(""), 0)

    def test_brief_de_rotation_borne_et_borne_publiee_au_premier_tour(self):
        worker = self._worker("cx-brief")
        env = {"AMEESH_BIN_DIR": FAKEBIN, "AMEESH_TEST_LOG": self.turns_log,
               "AMEESH_CODEX_SESSIONS": self.sessions,
               "AMEESH_TEST_CODEX_JOURNAL": self.sessions}
        # Résumé volontairement énorme et mixte (identifiants denses + suite
        # de caractères multi-octets) : au-delà du plafond en octets.
        enorme = "token_9aZ_" * 400 + "é" * 12_000
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertTrue(worker.run_turn(
                {"kind": "prompt", "prompt": "travail", "ids": []}))
            worker.rotation_forcee = "brief de test"
            with mock.patch.dict(os.environ, {
                    "AMEESH_TEST_MESSAGES": json.dumps([enorme],
                                                       ensure_ascii=False)},
                    clear=False):
                self.assertTrue(worker.maybe_rotate())
        self.assertEqual(worker.resume_origin, "agent")
        self.assertTrue(worker.resume_summary)
        self.assertIsNone(worker.current_session())
        ouverture = worker._ouverture()
        octets = len(ouverture.encode("utf-8"))
        # Témoin demandé : les jetons réels sont ≤ aux octets UTF-8 (borne
        # conservatrice), et les octets du brief tiennent sous le seuil.
        self.assertEqual(adapters.token_upper_bound(ouverture), octets)
        self.assertLessEqual(octets, adapters.ROTATION_BRIEF_MAX_TOKENS)
        self.assertIn("[…]", ouverture)  # le résumé a cédé la place au plafond
        self.assertIn("<session-resume", ouverture)  # le cadre reste entier
        self.assertIn("Session resumed after rotation.", ouverture)
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertTrue(worker.run_turn(
                {"kind": "prompt", "prompt": "suite", "ids": []}))
        # le prompt réellement remis au harnais au premier tour commence par
        # ce brief borné
        prompt = next(a for a in self.turns()[-1]["argv"]
                      if "Session resumed after rotation." in a)
        self.assertTrue(prompt.startswith(ouverture))
        self.assertTrue(prompt.endswith("suite"))
        rows = self.db.query(
            "select data from ameesh_events where type = %s"
            " and data->>'agent' = %s order by id desc limit 1",
            (cost.CONTEXT_EVENT, "cx-brief"))
        self.assertTrue(rows, "aucun événement turn.context publié")
        data = rows[0]["data"]
        rotation = data["decision"]["rotation"]
        self.assertEqual(rotation["kind"], "session_size")
        self.assertEqual(rotation["brief_bytes"], octets)
        self.assertEqual(rotation["brief_tokens_max"], octets)
        self.assertLessEqual(rotation["brief_tokens_max"],
                             adapters.ROTATION_BRIEF_MAX_TOKENS)
        # la borne publiée reste lisible par le corpus de rejeu
        ligne = context_corpus.corpus_line(data)
        self.assertEqual(ligne["decision"]["rotation"]["brief_bytes"], octets)
        self.assertEqual(ligne["decision"]["rotation"]["brief_tokens_max"],
                         octets)


if __name__ == "__main__":
    unittest.main()
