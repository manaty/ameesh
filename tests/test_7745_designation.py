# SPDX-License-Identifier: AGPL-3.0-only
"""#7745 — la désignation lit l'indépendance par delta d'auteur.

Témoins du lot, sans base : la sélection seule et le plancher manuel.

(1) une tête à deux familles d'auteurs (codex + deepseek) est couverte par les
    trois familles : claude+deepseek pour le delta codex, claude+codex pour le
    delta deepseek (#7678) ; la règle historique, elle, n'en désignait qu'une
    et attendait ;
(2) s'il n'y a que deux familles, un delta reste découvert et la sélection
    attend en nommant le delta ;
(3) un siège manuel de la famille d'un auteur d'un autre delta couvre les
    deltas qu'elle n'a pas écrits ;
(4) une famille globale (#2924) reste ajoutée aux deltas de commit et forme
    son propre delta d'auteur (#10671) : le delta mixte qu'elle laisse
    impossible échoue fermé avec une raison explicite ;
(5) le plancher manuel (`_manual_covers`) juge la même couverture.
"""
from __future__ import annotations

import unittest

from ameesh import review_designation as rd
from ameesh import review_designation_activation as act

FAMILIES = ("claude", "codex", "deepseek")
CODEX = {"name": "codex-author", "family": "codex"}
DEEPSEEK = {"name": "ds-author", "family": "deepseek"}
TWO_DELTAS = [{"codex"}, {"deepseek"}]


def row(name, harness="deepseek"):
    """Une ligne de registre de relecteur (capacité et rôle prouvés, #4779)."""
    return {"name": name, "team": "ameesh", "harness": harness,
            "session_harness": "", "status": "idle", "mode": "execute",
            "status_text": "", "capabilities": ["read", "prepare", "propose"],
            "roles": ["implementation"]}


def candidates(*names, loads=None):
    return rd.candidates_from_registry(
        [row(name, harness=name.split("-")[0]) for name in names],
        families=FAMILIES, project="ameesh", loads=loads)


class SelectByDeltaTest(unittest.TestCase):

    def select(self, candidate_names, **kw):
        authors = kw.pop("authors", (CODEX, DEEPSEEK))
        return rd.select(required=kw.pop("required", 2), authors=authors,
                         candidates=candidates(*candidate_names),
                         families=FAMILIES, **kw)

    def test_two_author_families_take_the_three_families(self):
        out = self.select(("claude-r", "codex-r", "deepseek-r"),
                          deltas=TWO_DELTAS)
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(out["missing"], 0)
        self.assertEqual({seat["family"] for seat in out["reviewers"]},
                         {"claude", "codex", "deepseek"})

    def test_the_historical_rule_still_waits_on_the_same_head(self):
        # Sans lecture par delta (provenance illisible), la porte garde la
        # règle historique : les familles codex et deepseek sont exclues en
        # bloc, seul claude reste, il manque un avis.
        out = self.select(("claude-r", "codex-r", "deepseek-r"))
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual(out["missing"], 1)
        self.assertEqual([seat["family"] for seat in out["reviewers"]],
                         ["claude"])

    def test_two_families_leave_a_delta_uncovered(self):
        out = self.select(("claude-r", "codex-r"), deltas=TWO_DELTAS)
        self.assertEqual(out["state"], rd.WAITING, out)
        # Le delta codex n'a que claude, il lui manque deepseek. Le manque se
        # lit sur le pire delta, avec les familles candidates disponibles.
        self.assertEqual(out["missing"], 1)
        self.assertIn("1 (author families: codex; 1 missing)", out["why"])

    def test_manual_seat_is_named_when_no_reviewer_is_added(self):
        out = self.select((), required=1, authors=[{"name": "author", "family": "claude"}],
                          already=[{"name": "codex-r", "family": "codex"}],
                          deltas=[{"claude"}, {"claude"}, {"claude"}])
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(out["reviewers"], [])
        self.assertIn("manual seats retained: codex-r/codex", out["why"])

    def test_a_manual_seat_of_another_delta_counts(self):
        # codex1 a écrit le delta codex : son siège ne couvre pas ce delta,
        # mais il couvre le delta deepseek, qui demande pourtant deux autres
        # familles. La sélection ajoute donc claude et deepseek, et garde le
        # siège manuel au lieu de l'écarter en bloc.
        out = self.select(
            ("claude-r", "deepseek-r"),
            already=[{"name": "codex-r", "family": "codex"}],
            deltas=TWO_DELTAS)
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual([seat["name"] for seat in out["manual"]], ["codex-r"])
        self.assertEqual(
            {seat["family"] for seat in out["manual"] + out["reviewers"]},
            {"claude", "codex", "deepseek"})

    def test_one_eligible_family_is_designated_while_waiting(self):
        # #2447 : un harnais emprunté ne change pas la famille du delta, et
        # une seule famille indépendante est pourvue tout de suite (#3596),
        # le second avis attendant. Le gel ne rend pas une liste vide.
        out = self.select(("claude-r",), authors=(CODEX,),
                          deltas=[{"codex"}])
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual([seat["name"] for seat in out["reviewers"]],
                         ["claude-r"])
        self.assertEqual(out["missing"], 1)

    def test_a_carried_family_delta_is_not_covered_by_one_reviewer(self):
        # #10671 : le delta du commit codex porte en plus la famille reportée
        # deepseek (#2924), et deepseek forme son propre delta. Seul claude
        # reste éligible sur le delta mixte : les deux avis y sont impossibles,
        # la désignation attend avec la raison explicite même avec trois
        # familles disponibles.
        deltas = [{"codex", "deepseek"}, {"deepseek"}]
        out = self.select(("claude-r",),
                          deltas=deltas,
                          global_families={"deepseek"})
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual(out["missing"], 1)
        self.assertEqual([seat["name"] for seat in out["reviewers"]],
                         ["claude-r"])
        self.assertEqual(out["forbidden"], ["deepseek"])
        self.assertIn("deux familles impossibles : provenance #2924",
                      out["why"])
        out = self.select(("claude-r", "codex-r", "deepseek-r"),
                          deltas=deltas,
                          global_families={"deepseek"})
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual(out["missing"], 1)
        self.assertEqual(out["forbidden"], ["deepseek"])
        self.assertIn("deux familles impossibles : provenance #2924",
                      out["why"])

    def test_two_declared_eligible_families_take_two_seats(self):
        # #10062 : quatre familles déclarées ; le delta claude+codex laisse
        # deepseek et gemini éligibles, donc deux sièges, pas un.
        four = ("claude", "codex", "deepseek", "gemini")
        out = rd.select(
            required=2, authors=(CODEX,), families=four,
            candidates=[rd.Candidate("deepseek-r", "deepseek", True, 0),
                        rd.Candidate("gemini-r", "gemini", True, 0)],
            deltas=[{"claude", "codex"}])
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual({seat["family"] for seat in out["reviewers"]},
                         {"deepseek", "gemini"})

    def test_an_unknown_author_family_still_waits(self):
        out = self.select(("claude-r", "codex-r", "deepseek-r"),
                          authors=[CODEX, {"name": "ghost", "family": ""}],
                          deltas=TWO_DELTAS)
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertIn("author family unknown: ghost", out["why"])


class ManualFloorTest(unittest.TestCase):
    """#7745 : le plancher manuel juge la couverture par delta, pas le compte."""

    def inputs(self, seats, commit_families, global_families=()):
        policy = act.Policy(rules=(), families=FAMILIES, risk="sensitive",
                            required=2, ref="", commit="", source="")
        return act.Inputs(
            item={}, freeze={}, repo="", base="", paths=[], commits=[],
            policy=policy, authors=[CODEX, DEEPSEEK], unknown_authors=[],
            correctors=[], candidates=[], notify="",
            manual=[seat["name"] for seat in seats], manual_seats=list(seats),
            commit_families=dict(commit_families),
            global_families=set(global_families))

    def test_one_manual_family_does_not_cover_two_author_families(self):
        inputs = self.inputs([{"name": "codex-r", "family": "codex"}],
                             {"a": {"codex"}, "b": {"deepseek"}})
        self.assertFalse(act._manual_covers(inputs))

    def test_the_three_manual_families_cover_the_head(self):
        inputs = self.inputs(
            [{"name": "claude-r", "family": "claude"},
             {"name": "codex-r", "family": "codex"},
             {"name": "deepseek-r", "family": "deepseek"}],
            {"a": {"codex"}, "b": {"deepseek"}})
        self.assertTrue(act._manual_covers(inputs))

    def test_without_a_delta_reading_the_old_count_applies(self):
        # Le chemin historique fait confiance aux sièges déjà filtrés par
        # `_manual_seats` (familles d'auteurs écartées en bloc) : deux sièges
        # comptent deux avis. La lecture par delta, elle, voit que codex n'a
        # pas écrit le delta deepseek mais a écrit l'autre.
        seats = [{"name": "claude-r", "family": "claude"},
                 {"name": "codex-r", "family": "codex"}]
        self.assertTrue(act._manual_covers(self.inputs(seats, {})))
        self.assertFalse(act._manual_covers(
            self.inputs(seats, {"a": {"codex"}, "b": {"deepseek"}})))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
