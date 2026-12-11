# SPDX-License-Identifier: AGPL-3.0-only
"""#10255 — le journal du gel nomme une preuve de lot concluante à part.

Le gel publie deux verdicts (#10091) : le lot (tests changés, témoins,
importateurs) et les contrats. Quand la borne coupe les contrats, la preuve
du lot reste concluante mais ``report_state`` rend ``unavailable`` : la mesure
des notes de gel restait donc à zéro verte. Le journal dit désormais
``prevalidation lot-conclusive: green|red``, distinct d'un vert complet ; la
CI du paquet reste la preuve des contrats (canon §3).
"""
from __future__ import annotations

import unittest

from ameesh import prevalidation_calls as calls


def proof(*, lot="green", contracts="incomplete", lot_conclusive=True):
    """Un rapport de repli #10091, lot et contrats séparés."""
    return {
        "schema": "ameesh-prevalidation/1", "lot": 10255, "sha": "a" * 40,
        "base": "b" * 40, "outcome": "run-incomplete", "ok": False,
        "causes": ["run-incomplete"], "modules": ["test_lot"],
        "planned": ["test_lot", "test_c1"], "missing": ["test_c1"],
        "parts": ["psycopg:1", "psycopg:2"],
        "verdicts": {
            "lot": {"state": lot, "conclusive": lot_conclusive,
                    "modules": ["test_lot"], "played": ["test_lot"],
                    "missing": [], "parts": ["psycopg:1"], "failed": [],
                    "why": ""},
            "contracts": {"state": contracts,
                          "conclusive": contracts in ("green", "red"),
                          "modules": ["test_c1"], "played": [],
                          "missing": ["test_c1"], "parts": ["psycopg:2"],
                          "failed": [],
                          "why": "modules non exécutés: test_c1"},
        },
    }


class JournalStateTest(unittest.TestCase):
    def test_a_green_lot_with_cut_contracts_is_not_a_full_green(self):
        got = proof()
        self.assertEqual(calls.report_state(got), "unavailable")
        self.assertEqual(calls.journal_state(got), "lot-conclusive: green")

    def test_a_red_lot_is_still_the_global_red(self):
        got = proof(lot="red")
        self.assertEqual(calls.report_state(got), "red")
        self.assertEqual(calls.journal_state(got), "red")

    def test_an_incomplete_lot_stays_unavailable(self):
        got = proof(lot="incomplete", lot_conclusive=False)
        self.assertEqual(calls.journal_state(got), "unavailable")

    def test_a_full_green_stays_a_full_green(self):
        got = proof(contracts="green")
        got["ok"] = True
        got["outcome"] = "green"
        got["causes"] = []
        self.assertEqual(calls.journal_state(got), "green")

    def test_a_report_without_split_verdicts_is_unchanged(self):
        got = proof()
        del got["verdicts"]
        self.assertEqual(calls.journal_state(got), "unavailable")

    def test_a_green_contract_does_not_change_an_incomplete_lot(self):
        got = proof(lot="incomplete", lot_conclusive=False, contracts="green")
        self.assertEqual(calls.journal_state(got), "unavailable")


if __name__ == "__main__":
    unittest.main()
