# SPDX-License-Identifier: AGPL-3.0-only
"""#10084 — la prévalidation au gel joue les témoins directs du lot.

Constat (auditeur, 09/12 01:10Z) : sur 24 h, aucune prévalidation de gel
concluante (31 run-incomplete sur 26 lots) et trois lots retirés de paquet
sur des témoins de l'ancienne règle des avis : test_1467_train_runner,
test_7745_delta_gate, test_3220_deleted_prior_content. Les rapports les
rangeaient dans `importers_skipped` : le quota « plus court d'abord » des
importateurs prenait neuf modules bon marché qui ne nommaient pas la fonction
changée (`merge_queue.review_gate`). La part des contrats (≈ 2 500 s mesurées)
ne finit jamais dans le budget du gel, et la note ne disait pas que la part
du lot avait fini verte.

Témoins : un test qui importe le fichier changé et nomme la fonction touchée
passe dans la part du lot, avant les importateurs bon marché ; un témoin hors
budget est nommé (à jouer par l'auteur) ; un run incomplet dit l'état de
chaque part ; les modules muets se lisent dans l'ordre du plan.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace

from ameesh import prevalidation as pv
from ameesh import prevalidation_calls as calls
from tests.test_2644_prevalidation_calls import FULL_PLAN_SCRIPT, Repo, params


GATE_BASE = '''\
def review_gate(db):
    return 1


class Train:
    def tick(self):
        return 1


def other_function():
    return 1
'''

GATE_HEAD = '''\
def review_gate(db):
    return 2


class Train:
    def tick(self):
        return 1


def other_function():
    return 1


def added_helper():
    return 3
'''


class WitnessFallbackTest(unittest.TestCase):

    def setUp(self):
        self.repo = Repo(script=FULL_PLAN_SCRIPT)
        self.addCleanup(self.repo.cleanup)
        self.repo.write("tests/parts/toujours.txt", "test_cluster\n")
        for name in ("test_cluster", "test_l107_executor_contract",
                     "test_l161f_contract", "test_migrations_additives",
                     "test_7368_staging_migrations_preflight",
                     "test_10235_carry_renumber_declaration"):
            self.repo.write("tests/%s.py" % name, "x = 1\n")
        durations = {}
        # douze importateurs bon marché qui ne nomment rien de changé : le
        # quota par racine (9) les prenait avant le témoin
        for i in range(12):
            name = "test_cheap_%02d" % i
            self.repo.write("tests/%s.py" % name,
                            "from ameesh import gate\nx = gate\n")
            durations[name] = 0.1
        self.repo.write("tests/test_witness.py",
                        "from ameesh import gate\n\n"
                        "def test():\n    gate.review_gate(None)\n")
        durations["test_witness"] = 50.0
        self.repo.write("tests/test_witness_slow.py",
                        "from ameesh.gate import review_gate, added_helper\n")
        durations["test_witness_slow"] = 500.0
        # nomme une fonction que le diff ne touche pas : pas un témoin
        self.repo.write("tests/test_other.py",
                        "from ameesh.gate import other_function\n")
        durations["test_other"] = 0.2
        # nomme la fonction sans importer le fichier : pas un témoin
        self.repo.write("tests/test_namesake.py", "review_gate = 1\n")
        for path, text, seconds in getattr(self, "EXTRA", ()):
            self.repo.write(path, text)
            if seconds is not None:
                durations[path.rsplit("/", 1)[-1][:-3]] = seconds
        self.repo.write("tests/parts/durees.json",
                        json.dumps({"psycopg": durations}))
        self.repo.write("src/ameesh/gate.py", GATE_BASE)
        self.base = self.repo.commit("base du lot")
        self.repo.write("src/ameesh/gate.py", GATE_HEAD)
        self.head = self.repo.commit("lot")

    def fallback(self):
        prepared = calls.prepare(self.repo.root, self.head, self.base)
        self.addCleanup(prepared.close)
        block = replace(params(hosts=("vm1",)),
                        contracts=("tests/parts/toujours.txt",))
        got = calls.contract_fallback(
            prepared, calls.Parameters(params=block, repo="/canon",
                                       commit="c" * 40, project="ameesh"),
            head=self.head, base=self.base)
        self.assertIsNotNone(got)
        return got, prepared.plan

    def test_changed_symbols_come_from_hunks_and_definitions(self):
        prepared = SimpleNamespace(repo=self.repo.root, base=self.base)
        got = calls._changed_symbols(prepared, self.base, self.head)
        self.assertEqual(got, {"ameesh.gate": {"review_gate", "added_helper"}})

    def test_the_witness_plays_with_the_lot_before_cheap_importers(self):
        got, plan = self.fallback()
        self.assertEqual(got["witnesses"], ["test_witness"])
        self.assertNotIn("test_witness", got["importers"])
        self.assertNotIn("test_namesake", pv.planned_modules(plan))
        parts = plan["parts"]["psycopg"]
        self.assertEqual(parts[0]["label"], "psycopg lot")
        self.assertEqual(parts[0]["modules"], ["test_witness"])
        self.assertEqual(parts[1]["label"], "psycopg importateurs")
        # le quota des importateurs reste « plus court d'abord » : il prend
        # ses neuf modules bon marché, le témoin n'en dépend plus
        self.assertEqual(parts[1]["modules"],
                         ["test_cheap_%02d" % i for i in range(9)])
        self.assertTrue(pv.selection(plan, head=self.head, base=self.base).ok)

    def test_a_witness_over_budget_is_named_for_the_author(self):
        got, _ = self.fallback()
        self.assertEqual(got["witnesses_skipped"],
                         [{"module": "test_witness_slow", "seconds": 500.0}])
        chosen = pv.Selection(head=self.head, base=self.base,
                              modules=("test_witness",),
                              parts=({"driver": "psycopg", "part": 1, "of": 1,
                                      "modules": ("test_witness",)},),
                              fallback=got)
        report = chosen.proof(
            lot=10084, host="vm1",
            run={"outcome": "green", "exit": 0, "seconds": 60},
            flow={"modules": ("test_witness",), "tests": 1,
                  "fins_par_part": {"psycopg:1": "succes"}})
        text = " ".join(report["detail"])
        self.assertIn("1 témoin(s)", text)
        self.assertIn("test_witness_slow (500.0 s)", text)


class ContractWitnessTest(unittest.TestCase):
    """B impl-11 : un témoin direct qui est aussi un contrat passe dans la
    part du lot, une seule fois ; hors budget, il est nommé."""

    EXTRA = (("tests/parts/toujours.txt",
              "test_cluster\ntest_contract_witness\n", None),
             ("tests/test_contract_witness.py",
              "from ameesh.gate import review_gate\n", 10.0))
    setUp = WitnessFallbackTest.setUp
    fallback = WitnessFallbackTest.fallback

    def test_a_contract_witness_plays_in_the_lot_part_once(self):
        got, plan = self.fallback()
        self.assertIn("test_contract_witness", got["contracts"])
        self.assertEqual(got["witnesses"],
                         ["test_contract_witness", "test_witness"])
        parts = plan["parts"]["psycopg"]
        self.assertEqual(parts[0]["label"], "psycopg lot")
        self.assertIn("test_contract_witness", parts[0]["modules"])
        self.assertEqual(
            pv.planned_modules(plan).count("test_contract_witness"), 1)
        for part in parts[1:]:
            self.assertNotIn("test_contract_witness", part["modules"])


class ContractWitnessOverBudgetTest(unittest.TestCase):
    """Hors budget, un témoin-contrat reste dans la part des contrats et il
    est nommé dans `witnesses_skipped`."""

    EXTRA = (ContractWitnessTest.EXTRA[0],
             ("tests/test_contract_witness.py",
              "from ameesh.gate import review_gate\n", 500.0))
    setUp = WitnessFallbackTest.setUp
    fallback = WitnessFallbackTest.fallback

    def test_a_contract_witness_over_budget_is_named(self):
        got, plan = self.fallback()
        self.assertIn({"module": "test_contract_witness", "seconds": 500.0},
                      got["witnesses_skipped"])
        self.assertNotIn("test_contract_witness", got["witnesses"])
        self.assertIn("test_contract_witness",
                      plan["parts"]["psycopg"][-1]["modules"])


class ChangedSymbolsTest(unittest.TestCase):
    """Le nom touché est celui qui contient la ligne, pas le contexte de git."""

    def symbols(self, before: str, after: str) -> set[str]:
        repo = Repo()
        self.addCleanup(repo.cleanup)
        repo.write("src/ameesh/queue.py", before)
        base = repo.commit("base")
        repo.write("src/ameesh/queue.py", after)
        head = repo.commit("lot")
        prepared = SimpleNamespace(repo=repo.root, base=base)
        return calls._changed_symbols(prepared, base, head).get(
            "ameesh.queue", set())

    def test_a_nested_helper_before_the_hunk_is_not_the_changed_name(self):
        # #10062 : le pilote python de git nommait `_verdict_family`, helper
        # imbriqué défini plus haut dans `review_gate`
        before = ("def review_gate(db):\n"
                  "    def _verdict_family(mark):\n"
                  "        return mark\n"
                  "    x = 1\n"
                  "    return x\n")
        after = before.replace("    x = 1\n", "    x = 2\n")
        self.assertEqual(self.symbols(before, after), {"review_gate"})

    def test_a_changed_method_names_its_class_and_itself(self):
        # le contexte par défaut de git ne nommait que `class Requirement`
        before = ("class Requirement:\n"
                  "    def klass(self):\n"
                  "        return 1\n"
                  "\n"
                  "    def other_method(self):\n"
                  "        return 1\n")
        after = before.replace("        return 1\n\n", "        return 2\n\n", 1)
        self.assertEqual(self.symbols(before, after), {"Requirement", "klass"})

    def test_a_removed_function_and_package_names(self):
        before = ("def ameesh():\n    return 1\n\n\n"
                  "def removed_one():\n    return 1\n")
        after = "def ameesh():\n    return 2\n"
        # `ameesh` est un composant du module : il nommerait toute la suite
        self.assertEqual(self.symbols(before, after), {"removed_one"})

    def test_a_removed_end_of_body_names_its_function(self):
        # #10094 : `+2,0` ne contient pas la ligne 3, hors de la fonction au SHA
        before = "def review_gate():\n    a = 1\n    b = 2\n"
        after = "def review_gate():\n    a = 1\n"
        self.assertEqual(self.symbols(before, after), {"review_gate"})

    def test_a_removed_module_line_after_a_function_names_nothing(self):
        before = ("def review_gate():\n    a = 1\n\n\n"
                  "LIMIT_ONE = 1\nLIMIT_TWO = 2\n")
        after = "def review_gate():\n    a = 1\n\n\nLIMIT_ONE = 1\n"
        self.assertEqual(self.symbols(before, after), set())

    def test_a_removal_inside_a_method_names_class_and_method(self):
        before = ("class Requirement:\n"
                  "    def klass(self):\n"
                  "        a = 1\n"
                  "        return a\n"
                  "\n"
                  "    def other_method(self):\n"
                  "        return 1\n")
        after = before.replace("        return a\n", "", 1)
        self.assertEqual(self.symbols(before, after), {"Requirement", "klass"})


class PlayedLineTest(unittest.TestCase):

    def test_an_incomplete_run_says_which_part_finished(self):
        chosen = pv.Selection(
            head="a" * 40, base="b" * 40,
            modules=("test_lot", "test_imp", "test_cluster"),
            parts=({"driver": "psycopg", "part": 1, "of": 3, "label": "psycopg lot",
                    "modules": ("test_lot",)},
                   {"driver": "psycopg", "part": 2, "of": 3,
                    "label": "psycopg importateurs", "modules": ("test_imp",)},
                   {"driver": "psycopg", "part": 3, "of": 3,
                    "label": "psycopg contrats", "modules": ("test_cluster",)}),
            fallback={"cause": "selection-full", "causes": ["selection-full"],
                      "changed_tests": ["test_lot"]})
        report = chosen.proof(
            lot=10084, host="vm1",
            run={"outcome": "run-incomplete", "exit": 124, "seconds": 300},
            flow={"modules": ("test_lot", "test_imp"), "tests": 9,
                  "fins_par_part": {"psycopg:1": "succes", "psycopg:2": "succes"}})
        self.assertEqual(report["outcome"], "run-incomplete")
        self.assertEqual(
            report["detail"][0],
            "joué : psycopg:1 psycopg lot (1 module(s)) : succes, "
            "psycopg:2 psycopg importateurs (1 module(s)) : succes, "
            "psycopg:3 psycopg contrats (1 module(s)) : sans fin")
        self.assertIn("joué : psycopg:1", calls.describe(report))

    def test_missing_modules_are_said_in_plan_order(self):
        line = calls.describe({
            "causes": ["run-incomplete"],
            "planned": ["test_9_lot", "test_1256_ci_runners"],
            "missing": ["test_1256_ci_runners", "test_9_lot"]})
        self.assertIn("modules non exécutés: test_9_lot, test_1256_ci_runners",
                      line)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
