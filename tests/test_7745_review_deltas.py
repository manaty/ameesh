# SPDX-License-Identifier: AGPL-3.0-only
"""#7745 — la règle d'indépendance par delta d'auteur.

Témoins du lot :
- une tête à deux familles d'auteurs (codex + deepseek) est validable avec les
  trois familles : les avis claude+deepseek couvrent le delta codex,
  claude+codex couvrent le delta deepseek ;
- une tête où un delta n'a qu'un avis d'une autre famille reste refusée ;
- une famille globale (contenu d'un gel antérieur réécrit, #2924) reste
  ajoutée à chaque delta de commit et forme aussi son propre delta d'auteur
  (#10671) ; si elle laisse un delta de commit impossible à couvrir, la porte
  échoue fermé avec la raison explicite `IMPOSSIBLE_PROVENANCE`.
"""
from __future__ import annotations

import unittest

from ameesh import review_deltas as rdl

FAMILIES = ("claude", "codex", "deepseek")
CODEX = "a" * 40
DEEPSEEK = "b" * 40
CLAUDE = "c" * 40


class DeltaFamiliesTest(unittest.TestCase):

    def test_each_commit_keeps_its_own_author_families(self):
        deltas = rdl.delta_families(
            [CODEX, DEEPSEEK],
            {CODEX: {"codex"}, DEEPSEEK: {"deepseek"}})
        self.assertEqual(deltas, [{"codex"}, {"deepseek"}])

    def test_a_global_family_is_its_own_delta(self):
        # #10671 : la famille reportée (#2924) reste ajoutée à chaque delta de
        # commit (son contenu y survit) et forme en plus son propre delta
        # d'auteur, qui garde son besoin de deux avis hors de sa famille.
        deltas = rdl.delta_families(
            [CODEX, DEEPSEEK],
            {CODEX: {"codex"}, DEEPSEEK: {"deepseek"}},
            global_families={"claude"})
        self.assertEqual(deltas,
                         [frozenset({"claude", "codex"}),
                          frozenset({"claude", "deepseek"}),
                          frozenset({"claude"})])

    def test_a_commit_without_a_reading_is_unknown(self):
        self.assertIsNone(rdl.delta_families([CODEX], {}))

    def test_a_human_delta_has_no_family(self):
        deltas = rdl.delta_families([CODEX], {CODEX: set()})
        self.assertEqual(deltas, [set()])
        self.assertTrue(rdl.covered(deltas, {"claude", "codex"}, 2))


class CoverageTest(unittest.TestCase):
    """La borne d'un delta est sa propre famille, pas celle de toute la tête."""

    def test_two_author_families_are_valid_with_three_families(self):
        deltas = [{"codex"}, {"deepseek"}]
        self.assertFalse(rdl.covered(deltas, {"claude"}, 2))
        self.assertFalse(rdl.covered(deltas, {"claude", "codex"}, 2))
        self.assertTrue(rdl.covered(deltas, {"claude", "codex", "deepseek"}, 2))
        # Le témoin nomme la couverture : claude+deepseek pour codex,
        # claude+codex pour deepseek.
        self.assertTrue(rdl.covered(deltas, ["claude", "deepseek", "codex"], 2))

    def test_one_author_family_leaves_two_other_families(self):
        self.assertTrue(rdl.covered([{"claude"}], {"codex", "deepseek"}, 2))

    def test_a_delta_with_only_one_other_family_is_refused(self):
        # Deux familles en tout, deux avis : le delta claude n'a que codex.
        self.assertFalse(rdl.covered([{"claude"}], {"claude", "codex"}, 2))
        missing = rdl.uncovered([{"claude"}], {"claude", "codex"}, 2)
        self.assertEqual(missing[0]["eligible"], ["codex"])
        self.assertEqual(missing[0]["missing"], 1)

    def test_a_carried_family_delta_keeps_two_reviews(self):
        # #10671 : la famille reportée deepseek reste ajoutée au delta du
        # commit codex (provenance #2924) et forme son propre delta. Le delta
        # de commit codex+deepseek n'a plus que claude éligible : impossible
        # de couvrir deux avis, la porte échoue fermé avec la raison explicite
        # même avec les trois familles. Le delta reporté deepseek, lui, exigé
        # deux avis hors de deepseek.
        deltas = rdl.delta_families(
            [CODEX], {CODEX: {"codex"}}, {"deepseek"})
        self.assertEqual(deltas, [frozenset({"codex", "deepseek"}),
                                  frozenset({"deepseek"})])
        for reviewers in ({"claude"}, {"claude", "codex"},
                          {"claude", "deepseek"},
                          {"claude", "codex", "deepseek"}):
            self.assertFalse(
                rdl.covered(deltas, reviewers, 2,
                            policy_families=FAMILIES,
                            carried_families={"deepseek"}),
                (reviewers, deltas))
        missing = rdl.uncovered(
            deltas, {"claude"}, 2, policy_families=FAMILIES,
            carried_families={"deepseek"})
        self.assertEqual([row["index"] for row in missing], [0, 1])
        self.assertEqual([row["missing"] for row in missing], [1, 1])
        all_families = rdl.uncovered(
            deltas, {"claude", "codex", "deepseek"}, 2,
            policy_families=FAMILIES, carried_families={"deepseek"})
        self.assertEqual([row["index"] for row in all_families], [0])
        self.assertEqual(all_families[0]["missing"], 1)
        self.assertEqual(all_families[0]["impossible_provenance"],
                         rdl.IMPOSSIBLE_PROVENANCE)

    def test_a_mixed_delta_without_provenance_keeps_the_10062_reduction(self):
        # #10062 : un delta mixte d'un même commit, sans famille reportée,
        # reste borné à un avis quand la politique n'en laisse qu'une éligible,
        # #11677 : seulement levé par la sortie tracée (`lifted`).
        deltas = [{"claude", "codex"}, {"claude", "deepseek"}]
        self.assertEqual(rdl.eligible_families(deltas[0], FAMILIES), ["deepseek"])
        self.assertEqual(rdl.eligible_families(deltas[1], FAMILIES), ["codex"])
        self.assertFalse(rdl.covered(deltas, {"claude"}, 2,
                                     policy_families=FAMILIES, lifted=True))
        self.assertTrue(rdl.covered(deltas, {"codex", "deepseek"}, 2,
                                    policy_families=FAMILIES, lifted=True))
        self.assertFalse(rdl.covered(deltas, {"codex", "deepseek"}, 2,
                                     policy_families=FAMILIES))
        missing = rdl.uncovered(deltas, {"claude"}, 2,
                                policy_families=FAMILIES, lifted=True)
        self.assertEqual([row["index"] for row in missing], [0, 1])
        self.assertEqual([row["missing"] for row in missing], [1, 1])

    def test_an_ambiguous_delta_excludes_each_proven_family(self):
        # #10062 : les deux familles d'auteur sont exclues ; celle qui reste
        # couvre le delta à elle seule.
        delta = [{"claude", "codex"}]
        self.assertEqual(rdl.eligible_families({"claude", "codex"}, FAMILIES),
                         ["deepseek"])
        self.assertFalse(rdl.covered(delta, {"claude"}, 2,
                                     policy_families=FAMILIES))
        self.assertFalse(rdl.covered(delta, {"codex"}, 2,
                                     policy_families=FAMILIES))
        self.assertTrue(rdl.covered(delta, {"deepseek"}, 2,
                                    policy_families=FAMILIES, lifted=True))
        self.assertTrue(rdl.covered(delta, {"codex", "deepseek"}, 1,
                                    policy_families=FAMILIES))

    def test_distinct_families_off_lets_one_family_cover_both_reviews(self):
        deltas = [{"claude"}, {"codex"}]
        self.assertFalse(rdl.covered(deltas, ["deepseek"], 2))
        self.assertTrue(rdl.covered(deltas, ["deepseek", "deepseek"], 2,
                                    distinct=False))
        # Les deux avis distincts de la même famille restent insuffisants
        # quand la politique exige des familles distinctes.
        self.assertFalse(rdl.covered(deltas, ["deepseek", "deepseek"], 2))


class MultiFamilyDeltaTest(unittest.TestCase):
    """#10062 : un delta à plusieurs familles d'auteurs borne son besoin.

    Le cas #6625 : un delta écrit par claude et codex ne laisse que deepseek
    éligible dans la politique. Deux avis de deux autres familles y sont
    impossibles ; le besoin est ramené à un avis, calcul partagé par la porte
    et le train. Une famille déclarée et éligible mais pas encore entendue
    reste due, et `distinct=False` ne réduit jamais le besoin.
    """

    def test_two_author_families_with_one_eligible_family_are_covered(self):
        # #11677 : la borne ne vaut que levée par la sortie tracée (`lifted`) ;
        # sans elle, le refus est explicite (`SHORT_FAMILIES`).
        delta = [{"claude", "codex"}]
        self.assertEqual(
            rdl.needed_verdicts({"claude", "codex"}, FAMILIES, 2, lifted=True), 1)
        self.assertTrue(rdl.covered(delta, {"deepseek"}, 2,
                                    policy_families=FAMILIES, lifted=True))
        self.assertEqual(rdl.uncovered(delta, {"deepseek"}, 2,
                                       policy_families=FAMILIES, lifted=True), [])
        self.assertFalse(rdl.covered(delta, {"deepseek"}, 2,
                                     policy_families=FAMILIES))
        # Les deux familles d'auteur restent bien exclues du delta.
        self.assertEqual(
            rdl.eligible_families({"claude", "codex"}, FAMILIES),
            ["deepseek"])

    def test_no_eligible_family_is_an_explicit_shortage(self):
        delta = [{"claude", "codex"}]
        self.assertFalse(rdl.covered(delta, {"claude", "codex"}, 2,
                                     policy_families=FAMILIES))
        missing = rdl.uncovered(delta, {"claude", "codex"}, 2,
                                policy_families=FAMILIES)
        self.assertEqual(missing[0]["eligible"], [])
        self.assertEqual(missing[0]["missing"], 2)  # #11677 : besoin entier

    def test_a_single_author_family_keeps_the_policy_requirement(self):
        # Une famille en pause ou absente ne fait pas tomber le besoin : le
        # delta à une seule famille d'auteur garde les deux avis.
        self.assertEqual(rdl.needed_verdicts({"claude"}, FAMILIES, 2), 2)
        self.assertFalse(rdl.covered([{"claude"}], {"claude", "codex"}, 2,
                                     policy_families=FAMILIES))

    def test_a_declared_family_not_yet_heard_is_still_due(self):
        # Quatre familles déclarées : pour le delta claude+codex, deepseek et
        # gemini sont éligibles ; un seul avis deepseek ne couvre pas.
        four = ("claude", "codex", "deepseek", "gemini")
        delta = [{"claude", "codex"}]
        self.assertEqual(rdl.needed_verdicts(delta[0], four, 2), 2)
        self.assertFalse(rdl.covered(delta, {"deepseek"}, 2,
                                     policy_families=four))
        missing = rdl.uncovered(delta, {"deepseek"}, 2, policy_families=four)
        self.assertEqual(missing[0]["missing"], 1)
        self.assertTrue(rdl.covered(delta, {"deepseek", "gemini"}, 2,
                                    policy_families=four))
        self.assertEqual(rdl.minimal_seats(delta, ["deepseek", "gemini"], 2,
                                           policy_families=four),
                         ["deepseek", "gemini"])

    def test_no_reduction_without_distinct_families(self):
        # distinct=False : deux avis de la même famille sont permis, donc le
        # besoin de la politique reste 2 même avec une seule famille éligible.
        delta = [{"claude", "codex"}]
        self.assertEqual(
            rdl.needed_verdicts(delta[0], FAMILIES, 2, distinct=False), 2)
        self.assertFalse(rdl.covered(delta, {"deepseek"}, 2,
                                     policy_families=FAMILIES,
                                     distinct=False))
        self.assertTrue(rdl.covered(delta, ["deepseek", "deepseek"], 2,
                                    policy_families=FAMILIES, distinct=False))

    def test_no_reduction_without_the_policy_universe(self):
        # Lecture incomplète : la porte refuse par défaut, sans borner.
        delta = [{"claude", "codex"}]
        self.assertEqual(rdl.needed_verdicts(delta[0], None, 2), 2)
        self.assertFalse(rdl.covered(delta, {"deepseek"}, 2))


class MinimalSeatsTest(unittest.TestCase):
    """Le gel désigne le plus petit ensemble de familles, jamais une dispense."""

    def test_two_outside_families_are_enough_for_one_author(self):
        self.assertEqual(
            rdl.minimal_seats([{"claude"}], ["codex", "deepseek"], 2), ["codex", "deepseek"])

    def test_a_second_author_family_takes_the_third_seat(self):
        self.assertEqual(
            rdl.minimal_seats([{"codex"}, {"deepseek"}], FAMILIES, 2),
            ["claude", "codex", "deepseek"])

    def test_a_manual_seat_of_an_author_family_counts_for_the_other_deltas(self):
        # Un siège deepseek ne couvre pas le delta codex (il lui manque un
        # second avis) : les deux autres familles restent à désigner.
        self.assertEqual(
            rdl.minimal_seats([{"codex"}, {"deepseek"}], FAMILIES, 2,
                              already=["deepseek"]),
            ["claude", "codex"])

    def test_no_target_when_the_policy_lacks_families(self):
        self.assertIsNone(rdl.minimal_seats([{"claude"}], ["claude", "codex"], 2))

    def test_a_global_family_is_never_a_seat_but_the_remaining_families_cover(self):
        # #10062 : sur des deltas mixtes claude+codex et claude+deepseek,
        # codex et deepseek suffisent, un avis par delta, une fois la sortie
        # tracée (#11677) ; sans elle, aucun siège ne couvre (attente dite).
        deltas = [{"claude", "codex"}, {"claude", "deepseek"}]
        self.assertIsNone(rdl.minimal_seats(deltas, FAMILIES, 2,
                                            policy_families=FAMILIES))
        seats = rdl.minimal_seats(deltas, FAMILIES, 2,
                                  policy_families=FAMILIES, lifted=True)
        self.assertEqual(seats, ["codex", "deepseek"])
        self.assertNotIn("claude", seats)

    def test_an_already_covered_head_needs_no_seat(self):
        self.assertEqual(
            rdl.minimal_seats([{"codex"}], FAMILIES, 1,
                              already=["claude", "deepseek"]), [])


class CompletedTsTest(unittest.TestCase):
    """#2965 + #7745 : la période ouverte ne se date qu'une fois **chaque**
    delta couvert ; une tête à deux familles d'auteurs en demande trois."""

    def marks(self):
        return [dict(id=1, actor="claude-r", verdict="ok", at_ts=1.0),
                dict(id=2, actor="codex-r", verdict="ok", at_ts=2.0),
                dict(id=3, actor="deepseek-r", verdict="ok", at_ts=3.0)]

    def test_a_third_family_reopens_only_the_delta_it_covers(self):
        from ameesh import merge_queue
        eligible = {"claude-r": "claude", "codex-r": "codex",
                    "deepseek-r": "deepseek"}
        deltas = [{"codex"}, {"deepseek"}]
        # Sans lecture par commit (repli historique), deux familles suffisent
        # à la tête entière : la porte se date au second avis.
        self.assertEqual(merge_queue._gate_completed_ts(
            self.marks()[:2], eligible, required=2, waived=False,
            distinct_families=True), 2.0)
        # Avec les deltas, le delta codex n'a que claude : la porte reste
        # fermée jusqu'au troisième avis, celui de deepseek.
        self.assertIsNone(merge_queue._gate_completed_ts(
            self.marks()[:2], eligible, required=2, waived=False,
            distinct_families=True, deltas=deltas))
        self.assertEqual(merge_queue._gate_completed_ts(
            self.marks(), eligible, required=2, waived=False,
            distinct_families=True, deltas=deltas), 3.0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
