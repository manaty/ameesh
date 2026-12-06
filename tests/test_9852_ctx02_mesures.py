# SPDX-License-Identifier: AGPL-3.0-only
"""#9852 (CTX-02) — mesures comparables de contexte et de consommation.

Le contrat ``ameesh-context/1`` (docs/design/ctx-01-compteurs-contexte.md,
CTX-01 r7) décrit les grandeurs ; ce lot les rend **mesurables sur des tours
réels** sans changer une décision :
* la provenance des réglages de contexte (canon, agent, rôle, hôte) et les
  réserves de fenêtre sont publiées avec la politique du tour ;
* le cumul des appels d'un tour Codex, déjà lu au journal de session, complète
  ``R_turn``/``O`` quand le flux n'a pas de point de départ cumulé ;
* le corpus recopie la version de harnais, le drapeau partiel et les mesures
  des sous-agents, et le rejeu reprend les réserves observées.

Les tests de performance vérifient la borne **structurelle** : la collecte est
bornée par ``MAX_CALLS`` et ne fait aucune écriture SQL par bloc de texte ;
aucune assertion ne compare une durée murale (canon manaty/home#357 : un test
instable sous charge est un B).
"""
from __future__ import annotations

import tracemalloc
import unittest
from types import SimpleNamespace

from ameesh import context_metrics, exploitation


class PolicySourceTest(unittest.TestCase):
    """#9852 : chaque réglage de contexte dit d'où il vient."""

    def setUp(self):
        self.cfg = SimpleNamespace(
            context_max_tokens=15_000_000,
            context_max_tokens_by_harness={"claude": 1_000_000},
            turn_max_seconds=3600,
            session_policy="par-lot")

    def test_context_max_suit_la_precedence_du_contrat(self):
        row = {"declared_policy": {"context_max_tokens": 2_000_000}}
        self.assertEqual(
            exploitation.context_max_tokens_source(self.cfg, row, "claude"),
            (2_000_000, "canon"))
        self.assertEqual(
            exploitation.context_max_tokens_source(
                self.cfg, {"context_max_tokens": 500_000}, "claude"),
            (500_000, "agent"))
        self.assertEqual(
            exploitation.context_max_tokens_source(self.cfg, {}, "claude"),
            (1_000_000, "harness:claude"))
        self.assertEqual(
            exploitation.context_max_tokens_source(self.cfg, {}, "codex"),
            (15_000_000, "host"))

    def test_session_max_et_politique(self):
        session = SimpleNamespace(
            by_harness=(("claude", 500_000),),
            max_tokens_for=lambda harness: (
                500_000.0 if harness == "claude" else 150_000.0))
        self.assertEqual(
            exploitation.session_max_tokens_source(
                {"session_max_tokens": 42}, "claude", 150_000, session),
            (42.0, "agent"))
        self.assertEqual(
            exploitation.session_max_tokens_source({}, "claude", 150_000, session),
            (500_000.0, "canon:harness"))
        self.assertEqual(
            exploitation.session_max_tokens_source({}, "codex", 150_000, session),
            (150_000.0, "canon"))
        self.assertEqual(
            exploitation.session_max_tokens_source({}, "claude", 150_000, None),
            (150_000.0, "host"))
        self.assertEqual(
            exploitation.session_policy_source(
                self.cfg, {"declared_policy": {"fresh_session": True}}),
            ("jamais", "canon"))
        self.assertEqual(
            exploitation.session_policy_source(
                self.cfg, {"releve": "preference"}),
            ("jamais", "avatar"))
        self.assertEqual(
            exploitation.session_policy_source(
                self.cfg, {"session_policy": "taille"}),
            ("taille", "agent"))
        self.assertEqual(
            exploitation.session_policy_source(self.cfg, {}),
            ("par-lot", "host"))

    def test_turn_max_seconds_source(self):
        self.assertEqual(
            exploitation.turn_max_seconds_source(
                self.cfg, {"turn_max_seconds": 600}),
            (600, "agent"))
        self.assertEqual(
            exploitation.turn_max_seconds_source(self.cfg, {}), (3600, "host"))


class CollectionBudgetTest(unittest.TestCase):
    """La borne de collecte, prouvée sur un flux synthétique sans mur d'horloge.

    Correctif #9852 du paquet h-20261206-01 : un seuil de 5 s pour 15 000 blocs
    a rougi sous charge en CI (28,2 s). Une durée murale n'est pas une preuve
    reproductible ; on lit la mémoire retenue à deux tailles d'entrée et on la
    compare avec une marge large (canon manaty/home#357).
    """

    USAGE = {"input_tokens": 10, "cache_read_input_tokens": 20,
             "cache_creation_input_tokens": 5, "output_tokens": 1}
    BUDGET_MEMOIRE = 100 * 1024 * 1024

    def _flux(self, normalizer, start: int, stop: int) -> None:
        for index in range(start, stop):
            normalizer.observe({"call_usage": self.USAGE,
                                "call_id": "appel-%d" % index})

    def test_collecte_bornee_et_sans_croissance_lineaire(self):
        # 15 000 blocs distincts : la borne MAX_CALLS (10 000) doit élaguer,
        # sans retenir le flux entier.
        normalizer = context_metrics.TurnNormalizer("claude", session="perf")
        tracemalloc.start()
        self._flux(normalizer, 0, context_metrics.MAX_CALLS)
        retenu, _peak = tracemalloc.get_traced_memory()
        self._flux(normalizer, context_metrics.MAX_CALLS, 15_000)
        retenu_apres, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        document = normalizer.finish()
        # budget déclaré dans docs/design/ctx-02-mesures-contexte.md : 100 Mo
        # de pic pour 15 000 blocs sur l'hôte de test.
        self.assertLess(peak, self.BUDGET_MEMOIRE)
        self.assertEqual(document["counts"]["calls"], context_metrics.MAX_CALLS)
        self.assertEqual(document["counts"]["dropped"], 5_000)
        # la borne est un minorant nommé, jamais une mesure complète
        self.assertIn(context_metrics.REASON_CALL_BOUND_REACHED,
                      document["measures"]["R_turn"]["reasons"])
        # 50 % de blocs en plus n'ajoutent aucune mesure retenue : une collecte
        # linéaire aurait crû d'environ 50 %, la marge de 20 % reste large.
        self.assertLess(retenu_apres, retenu * 1.2)

    def test_aucune_collecte_hors_des_appels(self):
        # Un bloc de texte sans usage n'ajoute aucun appel et ne fait aucune
        # mesure : la collecte ne dépend pas du volume de texte.
        normalizer = context_metrics.TurnNormalizer("claude", session="texte")
        for _ in range(50_000):
            normalizer.observe({"content_counts": {"assistants": []}})
        document = normalizer.finish()
        self.assertEqual(document["counts"]["calls"], 0)
        self.assertIsNone(document["measures"]["R_turn"]["value"])
