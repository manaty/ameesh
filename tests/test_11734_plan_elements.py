# SPDX-License-Identifier: AGPL-3.0-only
"""#11734 (A5 de #11705) : éléments de plan/<projet>/ passés en prod.

Exigences du lot : un élément dont un seul lot est livré n'est pas en prod ;
tous livrés et actifs, il l'est ; un lot sans lien n'est pas compté."""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import activation, plan_elements as pe, work

from .support import PgTestCase

INDEX = """---
type: Index
title: "Feuille de route"
---

# Feuille de route

| # | Élément | Fini quand (en production) | Lots restants | État |
|---|---|---|---|---|
| 1 | Premier | visible en prod | #1, #2 | en cours |
| 2 | Deuxième | visible en prod | #3 | à faire |
| 3 | Troisième | visible en prod | — | à faire |

## Reporté

- rien
"""

WITH_KEYS = """| # | Clé | Élément | État |
|---|---|---|---|
| 1 | `mesh-pc` | Mesh dans le PC | en cours |
| 2 |  | Sans clé | à faire |
"""

ACTIVE = {"step": activation.ACTIVE, "counted": True, "label": "active in staging"}
MERGED = {"step": activation.MERGED, "counted": False, "label": "merged, not active yet"}
OPEN = {"step": activation.OPEN, "counted": False, "label": None}
UNMEASURED = {"step": activation.UNMEASURED, "counted": False, "label": "x"}
ABANDONED = {"step": activation.ABANDONED, "counted": False, "label": None}


class ParseTest(unittest.TestCase):
    def test_ref(self):
        self.assertEqual(pe.parse_ref("nexlink/2"), ("nexlink", "2"))
        self.assertEqual(pe.parse_ref(" demo/mesh-pc "), ("demo", "mesh-pc"))
        for bad in ("", "nexlink", "nexlink/", "/2", "Nexlink/2", "a/b/c", "a/-x"):
            with self.assertRaises(pe.PlanElementError, msg=bad):
                pe.parse_ref(bad)

    def test_index_rows_keyed_by_number(self):
        rows = pe.index_elements(INDEX)
        self.assertEqual(sorted(rows), ["1", "2", "3"])
        self.assertEqual(rows["2"]["title"], "Deuxième")
        self.assertEqual(rows["1"]["source"], "index")

    def test_stable_key_column_wins_over_number(self):
        rows = pe.index_elements(WITH_KEYS)
        self.assertEqual(sorted(rows), ["2", "mesh-pc"])
        self.assertEqual(rows["mesh-pc"]["number"], "1")

    def test_no_table_no_element(self):
        self.assertEqual(pe.index_elements("# rien\n\ntexte\n"), {})
        self.assertEqual(pe.index_elements("| a | b |\n|---|---|\n| 1 | 2 |\n"), {})


class WeeklyLineTest(unittest.TestCase):
    def test_unreadable_plan_is_said_not_raised(self):
        with mock.patch.object(pe, "canon_elements",
                               side_effect=pe.PlanElementError("no readable canon")):
            line = pe.weekly_line(None, "demo", since=0, until=1)
        self.assertIn("chiffre illisible", line)
        self.assertIn("no readable canon", line)


class ReviewTest(unittest.TestCase):
    """mesh-design (01/01) : un « # » réordonné est « à revoir », jamais compté."""
    elements = pe.index_elements(INDEX)
    keyed = pe.index_elements(WITH_KEYS)

    def row(self, key, commit="a" * 40):
        return {"work_item_id": 7, "element": key, "canon_commit": commit}

    def test_same_title_holds(self):
        self.assertIsNone(pe.to_review(self.row("2"), self.elements, "c" * 40,
                                       lambda c: {"2": "Deuxième"}))

    def test_reordered_row_is_to_review(self):
        out = pe.to_review(self.row("2"), self.elements, "c" * 40,
                           lambda c: {"2": "Premier"})
        self.assertEqual(out, {"lot": 7, "element": "2", "was": "Premier",
                               "now": "Deuxième"})

    def test_unreadable_commit_is_to_review(self):
        out = pe.to_review(self.row("2"), self.elements, "c" * 40, lambda c: None)
        self.assertEqual((out["lot"], out["was"]), (7, None))

    def test_link_without_commit_is_to_review(self):
        # relecture mty-amh-docs-01 : NULL n'est pas une preuve
        boom = mock.Mock(side_effect=AssertionError("not read"))
        out = pe.to_review(self.row("2", None), self.elements, "c" * 40, boom)
        self.assertEqual((out["lot"], out["element"], out["was"]), (7, "2", None))

    def test_same_commit_and_stable_key_are_not_checked(self):
        boom = mock.Mock(side_effect=AssertionError("not read"))
        self.assertIsNone(pe.to_review(self.row("2", "c" * 40), self.elements,
                                       "c" * 40, boom))
        self.assertIsNone(pe.to_review(self.row("mesh-pc"), self.keyed, "c" * 40, boom))


class AssessTest(unittest.TestCase):
    def test_one_lot_of_two_delivered_is_not_in_prod(self):
        out = pe.assess([1, 2], {}, {1: ACTIVE, 2: OPEN}, {1: 100.0})
        self.assertFalse(out["in_prod"])
        self.assertEqual(out["pending"], [2])
        # livré (fusionné) mais pas actif : toujours pas en prod (§5)
        out = pe.assess([1, 2], {}, {1: ACTIVE, 2: MERGED}, {1: 100.0})
        self.assertFalse(out["in_prod"])

    def test_all_delivered_and_active_is_in_prod(self):
        out = pe.assess([1, 2], {}, {1: ACTIVE, 2: ACTIVE}, {1: 100.0, 2: 250.0})
        self.assertTrue(out["in_prod"])
        self.assertEqual(out["entered_at"], 250.0)

    def test_element_without_lot_is_not_in_prod(self):
        self.assertFalse(pe.assess([], {}, {}, {})["in_prod"])

    def test_abandoned_lot_does_not_hold_the_element(self):
        out = pe.assess([1, 2], {}, {1: ACTIVE, 2: ABANDONED}, {1: 5.0})
        self.assertTrue(out["in_prod"])
        self.assertFalse(pe.assess([2], {}, {2: ABANDONED}, {})["in_prod"])

    def test_unmeasured_is_not_proof(self):
        out = pe.assess([1], {}, {1: UNMEASURED}, {})
        self.assertFalse(out["in_prod"])
        self.assertEqual(out["unmeasured"], [1])

    def test_undated_activation(self):
        out = pe.assess([1, 2], {}, {1: ACTIVE, 2: ACTIVE}, {1: 5.0, 2: None})
        self.assertTrue(out["in_prod"])
        self.assertIsNone(out["entered_at"])


PLAN = {"commit": "c" * 40, "elements": pe.index_elements(INDEX)}


class DatabaseTest(PgTestCase):
    def lot(self, title="lot"):
        return work.add(self.db, title=title, app="ameesh", type="evolution",
                        actor="auteur")["id"]

    def test_link_checks_the_canon_and_journals(self):
        lot = self.lot()
        with self.assertRaisesRegex(pe.PlanElementError, "not found in the canon"):
            pe.link(self.db, lot, "demo/9", actor="pilote", plan=PLAN)
        out = pe.link(self.db, lot, "demo/2", actor="pilote", plan=PLAN)
        self.assertEqual((out["project"], out["element"]), ("demo", "2"))
        self.assertEqual(pe.links(self.db, "demo"), {"2": [lot]})
        # un lot sert un seul élément : le lien est remplacé
        pe.link(self.db, lot, "demo/1", actor="pilote", plan=PLAN)
        self.assertEqual(pe.links(self.db, "demo"), {"1": [lot]})
        notes = [e.get("note") or "" for e in work.events(self.db, lot)]
        self.assertTrue(any(n == "plan element: demo/1" for n in notes), notes)
        self.assertTrue(pe.unlink(self.db, lot, actor="pilote"))
        self.assertFalse(pe.unlink(self.db, lot, actor="pilote"))
        self.assertEqual(pe.links(self.db, "demo"), {})
        with self.assertRaisesRegex(pe.PlanElementError, "not found"):
            pe.link(self.db, 999999, "demo/1", actor="pilote", plan=PLAN)

    def test_figure(self):
        a, b, c, unlinked = (self.lot("a"), self.lot("b"), self.lot("c"), self.lot("u"))
        pe.link(self.db, a, "demo/1", actor="pilote", plan=PLAN)
        pe.link(self.db, b, "demo/1", actor="pilote", plan=PLAN)
        pe.link(self.db, c, "demo/2", actor="pilote", plan=PLAN)
        now = time.time()
        steps = {a: ACTIVE, b: ACTIVE, c: ACTIVE, unlinked: ACTIVE}

        def compute(db, items, cfg=None):
            ids = {int(i["id"]) for i in items}
            self.assertNotIn(unlinked, ids)       # un lot sans lien n'est pas lu
            return {i: steps[i] for i in ids}

        entered = {a: now - 3600, b: now - 60, c: now - 30 * 86400}
        with mock.patch.object(activation, "compute", side_effect=compute), \
                mock.patch.object(pe, "_entered_at",
                                  side_effect=lambda db, item, step, shas, cfg:
                                  entered[int(item["id"])]):
            fig = pe.figure(self.db, "demo", since=now - 7 * 86400, until=now + 1,
                            plan=PLAN)
        self.assertEqual(fig["total"], 3)
        self.assertEqual(fig["in_prod"], ["1", "2"])
        self.assertEqual(fig["entered_prod"], ["1"])   # 2 : entré il y a 30 jours
        self.assertEqual(fig["remaining"], ["3"])
        self.assertEqual(fig["unlinked"], ["3"])
        line = pe.line_of(fig)
        self.assertIn("1 élément(s) passé(s) en prod dans la semaine (1)", line)
        self.assertIn("1 restant(s) sur 3 (3)", line)

        # un seul lot de l'élément 1 livré : l'élément n'est plus en prod
        steps[b] = OPEN
        with mock.patch.object(activation, "compute", side_effect=compute), \
                mock.patch.object(pe, "_entered_at",
                                  side_effect=lambda db, item, step, shas, cfg:
                                  entered[int(item["id"])]):
            fig = pe.figure(self.db, "demo", since=now - 7 * 86400, until=now + 1,
                            plan=PLAN)
        self.assertEqual(fig["in_prod"], ["2"])
        self.assertEqual(fig["entered_prod"], [])
        self.assertEqual(fig["remaining"], ["1", "3"])

    def test_stale_link_is_not_counted(self):
        lot = self.lot()
        pe.link(self.db, lot, "demo/3", actor="pilote", plan=PLAN)
        shrunk = {"commit": PLAN["commit"],
                  "elements": {k: v for k, v in PLAN["elements"].items() if k != "3"}}
        with mock.patch.object(activation, "compute", return_value={lot: ACTIVE}):
            fig = pe.figure(self.db, "demo", since=0, until=time.time() + 1, plan=shrunk)
        self.assertEqual(fig["stale_links"], ["3"])
        self.assertEqual(fig["in_prod"], [])
        self.assertIn("lien à revoir : → 3 (absent du plan)", pe.line_of(fig))

    def test_figure_without_cfg_uses_the_connection_cfg(self):
        # relecture mty-amh-docs-01 : le relevé appelle weekly_line sans cfg
        sentinel = object()
        seen = []
        with mock.patch.object(self.db, "cfg", sentinel, create=True), \
                mock.patch.object(pe, "canon_elements",
                                  side_effect=lambda cfg, project: seen.append(cfg) or PLAN), \
                mock.patch.object(pe, "_titles_reader",
                                  side_effect=lambda cfg, project: seen.append(cfg) or
                                  (lambda c: None)):
            line = pe.weekly_line(self.db, "demo", since=0, until=1)
        self.assertEqual(seen, [sentinel, sentinel])
        self.assertNotIn("illisible", line)

    def test_reordered_number_link_is_not_counted(self):
        lot = self.lot()
        pe.link(self.db, lot, "demo/1", actor="pilote", plan=PLAN)
        # l'owner a réordonné : la ligne 1 porte désormais « Deuxième »
        moved = {"commit": "d" * 40, "elements": pe.index_elements(
            INDEX.replace("| 1 | Premier", "| 1 | Autre"))}
        with mock.patch.object(activation, "compute", return_value={lot: ACTIVE}):
            fig = pe.figure(self.db, "demo", since=0, until=time.time() + 1, plan=moved,
                            titles_at=lambda c: {"1": "Premier"})
        self.assertEqual(fig["in_prod"], [])
        self.assertEqual(fig["review_links"],
                         [{"lot": lot, "element": "1", "was": "Premier", "now": "Autre"}])
        self.assertIn("lien à revoir : #%d → 1" % lot, pe.line_of(fig))
        self.assertNotIn("1", fig["unlinked"])   # à revoir, pas « sans lot lié »


if __name__ == "__main__":
    unittest.main()
