# SPDX-License-Identifier: AGPL-3.0-only
"""#10091 — une preuve « lot » concluante, distincte des contrats.

Constat (#249016) : la part des contrats du repli (`toujours.txt` et filet,
42 modules) pèse environ 2 520 s mesurées pour `FREEZE_BUDGET_S = 570 s`.
Elle ne finit jamais, et tout repli restait `run-incomplete` même quand le lot
était vert : 0/26 gels concluants au 08/12.

Décision de mesh-design (option a) : la prévalidation publie deux verdicts
séparés — « lot » (tests changés, témoins directs et voisins d'import, joués
avant les contrats) et « contrats » (non concluant tant que le budget ne
suffit pas). Un rouge du lot est bloquant et visible au gel ; `meets_canon`
garde son exigence complète et la CI du paquet reste la preuve des contrats.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace

from ameesh import prevalidation as pv
from ameesh import prevalidation_calls as calls
from tests.test_2644_prevalidation_calls import FULL_PLAN_SCRIPT, Repo, params


def _part(index: int, of: int, label: str, modules, verdict: str = "") -> dict:
    entry = {"driver": "psycopg", "part": index, "of": of, "label": label,
             "modules": tuple(modules)}
    if verdict:
        entry["verdict"] = verdict
    return entry


class VerdictFixture(unittest.TestCase):

    def selection(self, *, lot=("test_lot",), witnesses=(),
                  neighbours=("test_imp",), contracts=("test_c1", "test_c2"),
                  marks=True) -> pv.Selection:
        parts = []
        listed = []
        if lot:
            listed.append(("psycopg lot", lot, "lot"))
        if neighbours:
            listed.append(("psycopg importateurs", neighbours, "lot"))
        if contracts:
            listed.append(("psycopg contrats", contracts, "contracts"))
        for index, (label, modules, verdict) in enumerate(listed, 1):
            parts.append(_part(index, len(listed), label, modules,
                               verdict if marks else ""))
        modules = tuple(name for _label, names, _verdict in listed
                        for name in names)
        return pv.Selection(
            head="a" * 40, base="b" * 40, modules=modules,
            parts=tuple(parts), contracts=tuple(contracts),
            fallback={"cause": "selection-full",
                      "causes": ["selection-full"],
                      "changed_tests": list(lot),
                      "witnesses": list(witnesses),
                      "importers": list(neighbours),
                      "contracts": list(contracts),
                      "modules": list(modules)})

    def proof(self, selection, *, outcome="run-incomplete", modules=(),
              fins=None, failed=(), failed_by_part=None, environment=()):
        flow = {"modules": tuple(modules), "tests": 9,
                "fins_par_part": dict(fins or {}),
                "failed": tuple(failed),
                "failed_by_part": dict(failed_by_part or {})}
        if environment:
            flow["environment"] = tuple(environment)
        return selection.proof(
            lot=10091, host="vm1",
            run={"outcome": outcome, "exit": 124, "seconds": 300},
            flow=flow)


class TwoVerdictsTest(VerdictFixture):

    def test_a_green_lot_is_conclusive_when_the_contracts_are_cut(self):
        got = self.proof(
            self.selection(),
            modules=("test_lot", "test_imp"),
            fins={"psycopg:1": "succes", "psycopg:2": "succes"})
        self.assertEqual(got["outcome"], "run-incomplete")
        self.assertEqual(got["verdicts"]["lot"]["state"], "green")
        self.assertTrue(got["verdicts"]["lot"]["conclusive"])
        self.assertEqual(got["verdicts"]["contracts"]["state"], "incomplete")
        self.assertFalse(got["verdicts"]["contracts"]["conclusive"])
        self.assertEqual(calls.report_state(got), "unavailable")
        line = calls.freeze_line({"state": "unavailable", "report": got})
        self.assertIn("verdict lot : CONCLUANT — verte", line)
        self.assertIn("contrats : non concluant", line)
        self.assertIn("la CI complète du paquet reste la preuve des contrats",
                      line)
        self.assertNotIn("à jouer localement", line)

    def test_the_lot_verdict_does_not_depend_on_a_plan_mark(self):
        # un rapport de repli antérieur ne porte pas `verdict` sur ses parts :
        # les listes du bloc fallback rangent la preuve, jamais l'étiquette.
        got = self.proof(
            self.selection(marks=False),
            modules=("test_lot", "test_imp"),
            fins={"psycopg:1": "succes", "psycopg:2": "succes"})
        self.assertEqual(got["verdicts"]["lot"]["state"], "green")
        self.assertEqual(got["verdicts"]["contracts"]["state"], "incomplete")

    def test_an_unfinished_importer_leaves_the_lot_non_conclusive(self):
        got = self.proof(
            self.selection(),
            modules=("test_lot",),
            fins={"psycopg:1": "succes"})
        self.assertEqual(got["verdicts"]["lot"]["state"], "incomplete")
        self.assertIn("test_imp", got["verdicts"]["lot"]["why"])
        self.assertEqual(calls.report_state(got), "unavailable")
        line = calls.freeze_line({"state": "unavailable", "report": got})
        self.assertIn("verdict lot : non concluant", line)
        self.assertIn("à jouer localement", line)

    def test_contract_only_fallback_says_no_lot_test(self):
        got = self.proof(
            self.selection(lot=(), neighbours=()),
            outcome="green",
            modules=("test_c1", "test_c2"),
            fins={"psycopg:1": "succes"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["verdicts"]["lot"]["state"], "incomplete")
        self.assertIn("aucun témoin ni voisin",
                      got["verdicts"]["lot"]["why"])
        self.assertEqual(got["verdicts"]["contracts"]["state"], "green")
        line = calls.freeze_line({"state": "green", "report": got})
        self.assertIn("verdict lot : non concluant", line)
        self.assertIn("contrats : CONCLUANT — verte", line)

    def test_an_all_green_fallback_publishes_both_green(self):
        got = self.proof(
            self.selection(), outcome="green",
            modules=("test_lot", "test_imp", "test_c1", "test_c2"),
            fins={"psycopg:1": "succes", "psycopg:2": "succes",
                  "psycopg:3": "succes"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["verdicts"]["lot"]["state"], "green")
        self.assertEqual(got["verdicts"]["contracts"]["state"], "green")
        self.assertTrue(got["verdicts"]["lot"]["conclusive"])
        self.assertTrue(got["verdicts"]["contracts"]["conclusive"])

    def test_a_normal_selection_has_no_split_verdicts(self):
        selection = pv.Selection(
            head="a" * 40, base="b" * 40, modules=("test_a",),
            parts=(_part(1, 1, "psycopg 1/1", ("test_a",)),))
        got = selection.proof(
            lot=10091, host="vm1",
            run={"outcome": "green", "exit": 0, "seconds": 1},
            flow={"modules": ("test_a",), "tests": 1,
                  "fins_par_part": {"psycopg:1": "succes"}})
        self.assertNotIn("verdicts", got)


class BlockingLotRedTest(VerdictFixture):

    def test_a_lot_red_is_blocking_and_visible_at_the_freeze(self):
        test = "tests.test_lot.T.test_x"
        got = self.proof(
            self.selection(),
            modules=("test_lot", "test_imp"),
            fins={"psycopg:1": "echec", "psycopg:2": "succes"},
            failed=(test,), failed_by_part={"psycopg:1": (test,)})
        self.assertEqual(got["outcome"], "run-red")
        self.assertEqual(got["verdicts"]["lot"]["state"], "red")
        self.assertTrue(got["verdicts"]["lot"]["conclusive"])
        self.assertEqual(calls.report_state(got), "red")
        line = calls.freeze_line({"state": "red", "report": got})
        self.assertIn("prevalidation: ROUGE", line)
        self.assertIn("verdict lot : CONCLUANT — ROUGE", line)
        self.assertIn(test, line)

    def test_a_named_lot_red_before_the_part_end_is_not_erased(self):
        # le test a échoué puis la part a été coupée : aucune fin `echec`.
        # Le rouge nommé du lot est réel et devient l'issue globale, même si
        # les contrats manquent au budget (canon §3).
        test = "tests.test_lot.T.test_x"
        got = self.proof(
            self.selection(),
            modules=("test_lot",),
            failed=(test,), failed_by_part={"psycopg:1": (test,)})
        self.assertEqual(got["outcome"], "run-red")
        self.assertIn("run-red", got["causes"])
        self.assertEqual(got["verdicts"]["lot"]["state"], "red")
        self.assertEqual(calls.report_state(got), "red")
        self.assertIn("prevalidation: ROUGE",
                      calls.freeze_line({"state": "red", "report": got}))

    def test_gate_preempted_does_not_erase_a_named_lot_red(self):
        # B cx2 : la porte peut arrêter le run après un échec nommé du lot.
        # `gate-preempted` est une indisponibilité d'infrastructure : il ne
        # doit pas transformer ce rouge en preuve non concluante.
        test = "tests.test_lot.T.test_x"
        got = self.proof(
            self.selection(),
            outcome="gate-preempted",
            modules=("test_lot",),
            failed=(test,), failed_by_part={"psycopg:1": (test,)})
        self.assertIn("gate-preempted", got["causes"])
        self.assertEqual(got["verdicts"]["lot"]["state"], "red")
        self.assertTrue(got["verdicts"]["lot"]["conclusive"])
        self.assertEqual(calls.report_state(got), "red")
        self.assertIn("prevalidation: ROUGE",
                      calls.freeze_line({"state": "red", "report": got}))

    def test_a_promoted_contract_failure_is_not_lost(self):
        # B cx2 : un contrat promu dans la part du lot reste un contrat. Son
        # échec ne peut pas laisser la preuve des contrats verte.
        test = "tests.test_c1.T.test_x"
        selection = self.selection(lot=("test_lot", "test_c1"),
                                   contracts=("test_c2",))
        selection = replace(selection, contracts=("test_c1", "test_c2"))
        got = self.proof(
            selection,
            modules=("test_lot", "test_imp", "test_c2"),
            fins={"psycopg:1": "succes", "psycopg:2": "succes",
                  "psycopg:3": "succes"},
            failed=(test,), failed_by_part={"psycopg:1": (test,)})
        self.assertEqual(got["verdicts"]["contracts"]["state"], "red")
        self.assertIn(test, got["verdicts"]["contracts"]["failed"])

    def test_a_promoted_contract_absence_is_not_green(self):
        # B cx2 : absent du run, le contrat promu manque à la preuve des
        # contrats ; elle reste non concluante, jamais verte.
        selection = self.selection(lot=("test_lot", "test_c1"),
                                   contracts=("test_c2",))
        selection = replace(selection, contracts=("test_c1", "test_c2"))
        got = self.proof(
            selection,
            modules=("test_lot", "test_imp", "test_c2"),
            fins={"psycopg:1": "succes", "psycopg:2": "succes",
                  "psycopg:3": "succes"})
        self.assertEqual(got["verdicts"]["contracts"]["state"], "incomplete")
        self.assertIn("test_c1", got["verdicts"]["contracts"]["missing"])
        self.assertIn("test_c1", got["verdicts"]["contracts"]["why"])

    def test_a_contract_red_blocks_but_leaves_the_lot_green(self):
        test = "tests.test_c1.T.test_x"
        got = self.proof(
            self.selection(),
            modules=("test_lot", "test_imp", "test_c1"),
            fins={"psycopg:1": "succes", "psycopg:2": "succes",
                  "psycopg:3": "echec"},
            failed=(test,), failed_by_part={"psycopg:3": (test,)})
        self.assertEqual(got["outcome"], "run-red")
        self.assertEqual(got["verdicts"]["lot"]["state"], "green")
        self.assertEqual(got["verdicts"]["contracts"]["state"], "red")
        self.assertEqual(calls.report_state(got), "red")
        line = calls.freeze_line({"state": "red", "report": got})
        self.assertIn("verdict lot : CONCLUANT — verte", line)
        self.assertIn("contrats : CONCLUANT — ROUGE", line)

    def test_environment_failures_do_not_paint_the_lot_red(self):
        test = "tests.test_lot.T.test_x"
        got = self.proof(
            self.selection(),
            modules=("test_lot", "test_imp"),
            fins={"psycopg:1": "echec", "psycopg:2": "succes"},
            failed=(test,), failed_by_part={"psycopg:1": (test,)},
            environment=(test,))
        self.assertEqual(got["outcome"], "run-incomplete")
        self.assertEqual(got["verdicts"]["lot"]["state"], "incomplete")
        self.assertIn("environnement", got["verdicts"]["lot"]["why"])
        self.assertEqual(calls.report_state(got), "unavailable")


class PartMarkTest(unittest.TestCase):
    """#10091 : le plan de repli déclare lui-même la preuve de chaque part."""

    def test_the_fallback_plan_marks_lot_then_contracts(self):
        repo = Repo(script=FULL_PLAN_SCRIPT)
        self.addCleanup(repo.cleanup)
        repo.write("tests/parts/toujours.txt", "test_cluster\n")
        for name in ("test_cluster", "test_l107_executor_contract",
                     "test_l161f_contract", "test_migrations_additives",
                     "test_7368_staging_migrations_preflight",
                     "test_10235_carry_renumber_declaration"):
            repo.write("tests/%s.py" % name, "x = 1\n")
        # l'importateur existe déjà à la base : il n'est pas un test changé
        repo.write("tests/test_imp.py", "from ameesh import gate\nx = gate\n")
        repo.write("tests/parts/durees.json", json.dumps(
            {"psycopg": {"test_lot": 5.0, "test_imp": 1.0}}))
        repo.write("src/ameesh/gate.py", "def review_gate():\n    return 1\n")
        base = repo.commit("base")
        repo.write("src/ameesh/gate.py", "def review_gate():\n    return 2\n")
        repo.write("tests/test_lot.py",
                   "from ameesh import gate\n\ndef test():\n"
                   "    gate.review_gate()\n")
        head = repo.commit("lot")
        prepared = calls.prepare(repo.root, head, base)
        self.addCleanup(prepared.close)
        block = replace(params(hosts=("vm1",)),
                        contracts=("tests/parts/toujours.txt",))
        got = calls.contract_fallback(
            prepared,
            calls.Parameters(params=block, repo="/canon", commit="c" * 40,
                             project="ameesh"),
            head=head, base=base)
        self.assertIsNotNone(got)
        self.assertEqual(got["changed_tests"], ["test_lot"])
        self.assertEqual(got["importers"], ["test_imp"])
        parts = prepared.plan["parts"]["psycopg"]
        self.assertEqual([(p["label"], p["verdict"]) for p in parts],
                         [("psycopg lot", "lot"),
                          ("psycopg importateurs", "lot"),
                          ("psycopg contrats", "contracts")])
        chosen = pv.selection(prepared.plan, head=head, base=base)
        self.assertTrue(chosen.ok, chosen.why)
        self.assertEqual([p.get("verdict") for p in chosen.parts],
                         ["lot", "lot", "contracts"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
