# SPDX-License-Identifier: AGPL-3.0-only
"""#11283 (manaty/ameesh#8335) : la session d'un avatar ne tourne jamais
(#8204) ; réveillée après l'expiration de son cache de prompt, elle est
compactée (`/compact`, même session) avant le tour quand son contexte dépasse
`compact_tokens`. Claude reçoit aussi le seuil (`--autocompact`, 100k–1M)."""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from ameesh import mechanics, runner


def _worker(**over):
    w = runner.AgentWorker.__new__(runner.AgentWorker)
    threading.Thread.__init__(w, name="bureau-t", daemon=True)  # jamais démarré
    w.name, w.proc, w.cfg, w.db = "bureau-t", None, None, None
    w.last_turn_context, w._last_context_stale = 900_000, False
    w._wake_compact_tried, w._turn_compaction = None, None
    etat = dict(harness="claude", human="smichea", session="s1", seuil=300_000,
                contexte=900_000, contexte_session="s1", silence=2 * 3600,
                travail=True)
    etat.update(over)
    w.last_turn_context = etat["contexte"]
    w.turn_harness = lambda: etat["harness"]
    w._attached_human = lambda: etat["human"]
    w.current_session = lambda: etat["session"]
    w.compact_tokens = lambda: etat["seuil"]
    w.last_turn_context_reread = lambda: (etat["contexte"], etat["contexte_session"])
    dernier = time.time() - etat["silence"]
    w._session_last_turn_ts = lambda s: dernier
    w._work_waiting = lambda: etat["travail"]
    return w


class DecisionTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(mechanics, "role_resume_idle_seconds", return_value=3540)
        patch.start()
        self.addCleanup(patch.stop)

    def test_avatar_froid_au_dela_du_seuil(self):
        due = _worker()._wake_compact_due()
        self.assertIsNotNone(due)
        self.assertIn("900000 tokens over compact_tokens 300000", due[0])
        self.assertEqual(due[1][0], "s1")

    def test_pas_de_compaction(self):
        cas = {"pas un avatar": dict(human=None),
               "autre harnais": dict(harness="codex"),
               "sans seuil": dict(seuil=None),
               "sans session": dict(session=None),
               "sous le seuil": dict(contexte=200_000),
               "mesure d'une autre session": dict(contexte_session="s0"),
               "cache encore chaud": dict(silence=30 * 60),
               "aucun travail en attente": dict(travail=False)}
        for nom, over in cas.items():
            with self.subTest(nom):
                self.assertIsNone(_worker(**over)._wake_compact_due())

    def test_mesure_inconnue_ou_perimee(self):
        w = _worker()
        w.last_turn_context = None
        self.assertIsNone(w._wake_compact_due())
        w = _worker()
        w._last_context_stale = True
        self.assertIsNone(w._wake_compact_due())

    def test_une_tentative_par_silence(self):
        w = _worker()
        w._wake_compact_tried = w._wake_compact_due()[1]
        self.assertIsNone(w._wake_compact_due())

    def test_seuil_canon_zero_desactive(self):
        with mock.patch.object(mechanics, "role_resume_idle_seconds", return_value=0):
            self.assertIsNone(_worker()._wake_compact_due())


class ExecutionTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(mechanics, "role_resume_idle_seconds", return_value=3540)
        patch.start()
        self.addCleanup(patch.stop)

    def _run(self, w, ok, compaction):
        def tour(spec):
            self.assertEqual(spec["prompt"], "/compact")
            self.assertTrue(spec["_maintenance"])
            w._turn_compaction = compaction
            return ok
        w._rotation_allowed = lambda: True
        w.run_turn = mock.Mock(side_effect=tour)
        w._conversation_state = mock.Mock()
        w._fil_note = mock.Mock()
        return w._wake_compact()

    def test_compactee_session_gardee(self):
        w = _worker()
        self.assertTrue(self._run(w, True, {"pre": 900_000, "post": 40_000}))
        texte = w._conversation_state.call_args[0][0]
        self.assertIn("900000 → 40000", texte)
        self.assertIn("session s1 (kept)", texte)
        self.assertEqual(w._wake_compact_tried[0], "s1")

    def test_sans_frontiere_ni_boucle(self):
        w = _worker()
        self.assertFalse(self._run(w, True, None))
        self.assertIn("no compact_boundary", w._conversation_state.call_args[0][0])
        self.assertIsNone(w._wake_compact_due())

    def test_tour_differe_retente(self):
        w = _worker()
        self.assertFalse(self._run(w, None, None))
        self.assertIsNone(w._wake_compact_tried)

    def test_gardes_d_un_tour(self):
        w = _worker()
        w._rotation_allowed = lambda: False
        w.run_turn = mock.Mock()
        self.assertFalse(w._wake_compact())
        w.run_turn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
