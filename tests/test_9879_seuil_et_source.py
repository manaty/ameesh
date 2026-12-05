# SPDX-License-Identifier: AGPL-3.0-only
"""#9879 (panier #9852) : le seuil de session et sa source, d'un même bloc.

`session_max_tokens` relit le canon à chaque appel (#9852, #4448) alors que la
source publiée dans `turn.context.policy.sources` venait du bloc gardé au tour
(`canon_session`, #6046) : un canon changé ou devenu illisible pendant le tour
publiait une valeur et une provenance de deux blocs différents.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import mechanics
from ameesh.runner import AgentWorker

from .test_4448_rotation_par_harnais import document

HOTE = 150_000
PAR_HARNAIS = ("session:\n  max_tokens: 400000\n"
               "  max_tokens_by_harness:\n    codex: 2000000\n")


def _worker():
    return SimpleNamespace(
        cfg=SimpleNamespace(turn_reread_budget=0.0,
                            context_max_tokens=15_000_000,
                            context_max_tokens_by_harness={},
                            turn_max_seconds=3600,
                            session_policy="par-lot",
                            window_input_reserve=-1,
                            window_output_reserve=-1),
        agent={"roles": ["relecture"]},
        runner=SimpleNamespace(session_max_tokens=HOTE),
        _ledger_harness=lambda: "codex")


class MemeBlocTest(unittest.TestCase):

    def test_canon_illisible_en_cours_de_tour(self):
        """Bloc gardé au tour lisible, canon illisible ensuite : la valeur et
        la source retombent ensemble sur l'hôte."""
        worker = _worker()
        bloc = document(PAR_HARNAIS).session
        with mock.patch.object(mechanics, "session_block", side_effect=[bloc, None, None]):
            AgentWorker.canon_session(worker)  # le bloc du tour est gardé
            self.assertEqual(AgentWorker.session_max_tokens_setting(worker),
                             (float(HOTE), "host"))
            self.assertEqual(
                AgentWorker.context_setting_sources(worker)["session_max_tokens"],
                "host")

    def test_canon_change_en_cours_de_tour(self):
        """Surcharge du harnais retirée pendant le tour : la source suit la
        valeur relue (`canon`), pas le bloc gardé (`canon:harness`)."""
        worker = _worker()
        avant = document(PAR_HARNAIS).session
        apres = document("session:\n  max_tokens: 400000\n").session
        with mock.patch.object(mechanics, "session_block",
                               side_effect=[avant, apres, apres]):
            AgentWorker.canon_session(worker)
            self.assertEqual(AgentWorker.session_max_tokens_setting(worker),
                             (400_000.0, "canon"))
            self.assertEqual(
                AgentWorker.context_setting_sources(worker)["session_max_tokens"],
                "canon")

    def test_source_lue_avec_la_valeur_publiee(self):
        """La publication passe la source lue avec la valeur : aucune
        relecture qui pourrait la contredire."""
        worker = _worker()
        bloc = document(PAR_HARNAIS).session
        with mock.patch.object(mechanics, "session_block", return_value=bloc) as lu:
            seuil, source = AgentWorker.session_max_tokens_setting(worker)
            self.assertEqual((seuil, source), (2_000_000.0, "canon:harness"))
            lus = lu.call_count
            sources = AgentWorker.context_setting_sources(
                worker, session_max_source=source)
            self.assertEqual(sources["session_max_tokens"], "canon:harness")
            # seul le bloc gardé au tour est lu, pour les budgets
            self.assertEqual(lu.call_count, lus + 1)


if __name__ == "__main__":
    unittest.main()
