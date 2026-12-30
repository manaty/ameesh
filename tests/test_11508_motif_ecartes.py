# SPDX-License-Identifier: AGPL-3.0-only
"""#11508 : un lot prêt ou validé absent du paquet garde son motif au manifeste.

h-20261229-05 : la recomposition a écrit #11407 « déjà écarté au départ de la
composition », sans la cause d'origine (le manifeste conservé n'était relu que
pour ses numéros). Un validé en attente sans cause calculée n'avait aucune
ligne.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

from ameesh import packet_candidates

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "paquet-auto.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("test_11508_paquet_auto", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script()

MANIFEST = """# Paquet banc

## Composition (1 unités, 1 lots)

| unité | lot(s) | source | commit | note |
|---|---|---|---|---|
| 1 | #1 | `aaaaaaaaaaaa` | `bbbbbbbbbbbb` | composition |

## Écartés

| lot | motif |
|---|---|
| #7 | plafond du paquet — 8 unités au plus, cité #9 |
| #8 | coupure suivante : recomposition — déjà écarté au départ de la composition (motif d'origine : conflit avec #1) ; non admis, coupure suivante |
"""


class PriorMotiveTest(unittest.TestCase):
    def test_manifest_motives_are_read_with_their_lot(self) -> None:
        motives = paquet_auto.parse_discarded_motives(MANIFEST)
        self.assertEqual(sorted(motives), [7, 8])
        self.assertIn("plafond du paquet", motives[7])
        # Un id cité dans le motif n'est jamais un écarté.
        self.assertEqual(paquet_auto.parse_discarded_lots(MANIFEST), {7, 8})

    def test_recomposition_cites_the_original_motive(self) -> None:
        motives = paquet_auto.parse_discarded_motives(MANIFEST)
        _members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(7, "c" * 40), paquet_auto.Candidate(8, "d" * 40),
             paquet_auto.Candidate(9, "e" * 40)],
            [], worktree=pathlib.Path("."), already_discarded=set(),
            prior_discarded=motives, base="f" * 40)
        by_lot = {item.lot: item.detail for item in discarded}
        self.assertIn("motif d'origine : plafond du paquet", by_lot[7])
        # Deux recompositions de suite : la cause d'origine, une seule fois.
        self.assertEqual(by_lot[8].count("motif d'origine"), 1)
        self.assertEqual(
            by_lot[8],
            "déjà écarté au départ de la composition "
            "(motif d'origine : conflit avec #1) ; non admis, coupure suivante")
        self.assertIn("hors de la composition conservée", by_lot[9])

    def test_motive_with_parentheses_survives_several_recompositions(self) -> None:
        """Le motif d'origine, parenthèses finales comprises, reste exact après
        plusieurs tours de recomposition (sans suffixe réincorporé ni perte de
        parenthèses)."""
        original = "conflit avec #1 (verrou pris) — voir (note finale)"
        discarded_initial = [paquet_auto.Discarded(8, "plafond du paquet", original)]
        manifest = paquet_auto.build_manifest(
            name="banc", target="main", base_sha="a" * 40, carrier=99,
            composition=paquet_auto.Composition(
                units=[], discarded=discarded_initial, head="c" * 40),
            table="", tests=[], freeze_seconds=0.0, waiting=0, waiting_entries=[])
        expected = "plafond du paquet — " + original
        self.assertEqual(paquet_auto.parse_discarded_motives(manifest)[8], expected)
        for _turn in range(3):
            motives = paquet_auto.parse_discarded_motives(manifest)
            self.assertEqual(paquet_auto._prior_motive(motives[8]), expected)
            _members, discarded = paquet_auto.keep_composition(
                [paquet_auto.Candidate(8, "d" * 40)], [],
                worktree=pathlib.Path("."), already_discarded=set(),
                prior_discarded=motives, base="f" * 40)
            self.assertEqual([item.lot for item in discarded], [8])
            self.assertEqual(
                discarded[0].detail,
                "déjà écarté au départ de la composition "
                "(motif d'origine : %s) ; non admis, coupure suivante" % expected)
            manifest = paquet_auto.build_manifest(
                name="banc", target="main", base_sha="a" * 40, carrier=99,
                composition=paquet_auto.Composition(
                    units=[], discarded=discarded, head="c" * 40),
                table="", tests=[], freeze_seconds=0.0, waiting=0,
                waiting_entries=[])

    def test_a_set_still_works_and_says_the_motive_is_unread(self) -> None:
        _members, discarded = paquet_auto.keep_composition(
            [paquet_auto.Candidate(7, "c" * 40)], [], worktree=pathlib.Path("."),
            already_discarded=set(), prior_discarded={7}, base="f" * 40)
        self.assertIn("motif non relu au manifeste", discarded[0].detail)


class WaitingWithoutCauseTest(unittest.TestCase):
    def test_validated_lot_without_cause_has_its_line(self) -> None:
        payload = {"waiting": [5, 6], "candidates": [
            {"work_item": 5, "state": "validated", "causes": []},
            {"work_item": 6, "state": "qa", "causes": []}]}
        entries = packet_candidates.waiting_entries(payload)
        self.assertEqual([entry["work_item"] for entry in entries], [5])
        composition = paquet_auto.Composition(units=[], discarded=[], head="c" * 40)
        manifest = paquet_auto.build_manifest(
            name="banc", target="main", base_sha="a" * 40, carrier=99,
            composition=composition, table="", tests=[], freeze_seconds=0.0,
            waiting=2, waiting_entries=entries)
        self.assertIn("| #5 | motif non calculé", manifest)
        self.assertNotIn("| #6 |", manifest)


if __name__ == "__main__":
    unittest.main()
