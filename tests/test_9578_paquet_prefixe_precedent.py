# SPDX-License-Identifier: AGPL-3.0-only
"""#9578 — une désignation #3801 n'est confirmée que si le préfixe précédent
l'unité est vert.

Paquet h-20261130-02 (#9576) : le rouge
`HttpContractTest.test_discovery_then_openapi_without_a_token` venait de
l'unité #8547, rouge dès son préfixe. La lecture #3801 désignait pourtant
#9569, et le rejeu #7239 partait du préfixe de #9569 : il le voyait rouge
sans tester le préfixe précédent, confirmait le retrait et posait un
`packet-unit-red` à tort. Le rejeu part désormais du préfixe précédent
(la base pour la première unité) : vert là et rouge à l'unité = retrait
confirmé ; rouge là = test non imputable, aucun retrait, la ci-full tranche.

Aucune base, aucun réseau ; empilement git réel, rejeu simulé.
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests import test_7239_paquet_3801_rejeu_prefixe as t7239

paquet_auto = t7239.paquet_auto

TARGET = t7239.TARGET
NEW = "tests.test_new_own.T.test_new"


class PreviousPrefixTest(t7239.StackCase):
    """Le rejeu part du commit cumulé qui précède l'unité désignée."""

    def removal(self, lot: int, tests=(TARGET,)) -> "paquet_auto.Removal":
        return paquet_auto.Removal(
            lot=lot, tests=list(tests), attributed=True, proof="3801",
            evidence=["test tests/test_own_a.py"])

    def replay_by_value(self, calls=None):
        """Le rouge suit VALUE.txt : la base et l'unité a sont vertes."""
        def replay(worktree, label, modules, *, timeout, **_kwargs):
            if calls is not None:
                calls.append(label)
            red = (worktree / "VALUE.txt").read_text().strip() != "1"
            return (t7239._red(label, modules) if red
                    else t7239._green(label, modules))
        return replay

    def run_designated(self, composition, removals, *, base="", replay=None,
                       timeout=10):
        with mock.patch.object(paquet_auto, "run_tests",
                               side_effect=replay or self.replay_by_value()):
            return paquet_auto.designated_prefix(
                self.repo, composition, removals, timeout=timeout,
                base=base, log=lambda _line: None)

    def test_rouge_deja_present_au_prefixe_precedent_ne_designe_pas(self) -> None:
        # Le test rougit dès l'unité b (position 2, VALUE=2). La couverture
        # désigne l'unité c (position 3) : le préfixe précédent (b) est rouge,
        # donc c n'est pas la fautive et aucun retrait n'est appliqué.
        calls: list[str] = []
        removals, flaky, why = self.run_designated(
            self.composition, [self.removal(3)],
            replay=self.replay_by_value(calls))
        self.assertEqual(removals, [])
        self.assertEqual(flaky, [])
        self.assertIn("préfixe précédent", why)
        self.assertEqual(calls, ["préfixe 2 (#2)"])

    def test_rouge_au_prefixe_de_l_unite_avec_le_precedent_vert_confirme(
            self) -> None:
        # Le test est vert sur le préfixe de l'unité a, rouge sur celui de b :
        # b est bien la fautive, la preuve #3801 est confirmée.
        calls: list[str] = []
        removals, flaky, why = self.run_designated(
            self.composition, [self.removal(2)],
            replay=self.replay_by_value(calls))
        self.assertEqual((flaky, why), ([], ""))
        self.assertEqual([removal.lot for removal in removals], [2])
        self.assertEqual(removals[0].proof, "3801")
        self.assertEqual(calls, ["préfixe 1 (#1)", "préfixe 2 (#2)"])

    def test_rouge_des_la_base_ne_designe_pas_la_premiere_unite(self) -> None:
        # Une unité d'ajout (position 1) au-dessus d'une base déjà rouge
        # (VALUE=2) : le préfixe précédent est la base, rouge ; l'unité n'est
        # pas imputable et le retrait n'est pas appliqué.
        unit_d = self.commit_unit("d", "docs/d.md", "d\n")
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(4, "d" * 40, unit_d)],
            discarded=[], head=unit_d)
        calls: list[str] = []
        removals, flaky, why = self.run_designated(
            composition, [self.removal(4)], base=self.unit_c,
            replay=self.replay_by_value(calls))
        self.assertEqual(removals, [])
        self.assertEqual(flaky, [])
        self.assertIn("préfixe précédent", why)
        self.assertEqual(calls, ["préfixe précédent (base)"])

    def test_un_test_ajoute_par_l_unite_n_est_pas_ecarte(self) -> None:
        # Le module du test n'existe pas avant l'unité qui l'ajoute : il n'y
        # est pas rouge (erreur d'import), et l'unité reste confirmable.
        self.write("tests/test_new_own.py",
                   "import unittest\n"
                   "\n"
                   "class T(unittest.TestCase):\n"
                   "    def test_new(self):\n"
                   "        self.fail('nouveau test de l unite')\n")
        unit_d = self.commit("unité d (nouveau test)")
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(4, "d" * 40, unit_d)],
            discarded=[], head=unit_d)

        calls: list[str] = []

        def replay(worktree, label, modules, *, timeout, **_kwargs):
            calls.append(label)
            if (worktree / "tests/test_new_own.py").is_file():
                return t7239._red(label, modules, test=NEW)
            return t7239._green(label, modules)

        removals, flaky, why = self.run_designated(
            composition, [self.removal(4, tests=[NEW])],
            base=self.unit_c, replay=replay)
        self.assertEqual((flaky, why), ([], ""))
        self.assertEqual([removal.lot for removal in removals], [4])
        self.assertEqual(removals[0].proof, "3801")
        # La base n'est pas rejouée pour un module qui n'y existe pas ; seul
        # le préfixe de l'unité l'est.
        self.assertEqual(calls, ["préfixe 1 (#4)"])

    def test_rejeu_du_prefixe_precedent_non_concluant_ne_confirme_pas(
            self) -> None:
        def replay(_worktree, label, modules, *, timeout, **_kwargs):
            if label == "préfixe 2 (#2)":
                return t7239._timed_out(label, modules)
            return t7239._green(label, modules)

        removals, flaky, why = self.run_designated(
            self.composition, [self.removal(3)], replay=replay)
        self.assertEqual(removals, [])
        self.assertEqual(flaky, [])
        self.assertIn("préfixe 2 (#2) non concluant", why)


if __name__ == "__main__":
    unittest.main()
