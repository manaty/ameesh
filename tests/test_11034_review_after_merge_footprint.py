# SPDX-License-Identifier: AGPL-3.0-only
"""#11034 : une REVUE après fusion ne modifie pas le dépôt ; elle ne porte
jamais l'empreinte inférée du texte de son gabarit (`processus/lots.md`,
`docs/PLAN-DE-TRAVAIL.md`, `src/ameesh/backlog.py`, `src/ameesh/review_lot.py`),
qui faisait se bloquer les REVUE entre elles. À sa création, elle porte une
empreinte explicite vide et non bloquante ; un lot ordinaire garde l'inférence
d'impact du dépôt."""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import review_lot, storage, work, work_footprints as fp

from .test_l165_prise_lots import _Lots

TEMPLATE_PATHS = ["docs/PLAN-DE-TRAVAIL.md", "processus/lots.md",
                  "src/ameesh/backlog.py", "src/ameesh/review_lot.py"]


def _analysis(paths):
    return {"status": "known", "reason": None,
            "paths": [{"path": p, "confidence": "high", "why": "cited"} for p in paths],
            "weak": [], "footprint": list(paths), "policy": "open",
            "note": "Impact analysis: test", "elapsed_ms": 0, "git_calls": 0}


class ReviewFootprintTest(_Lots):
    def setUp(self):
        super().setUp()
        self.agent("a1", harness="deepseek")
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, recorded_at)"
            " VALUES (%s, %s, now() - interval '1 minute')", ("a1", "deepseek"))

    def source_lot(self, title, sha):
        item = work.add(self.db, title=title, app="ameesh", assignee="a1")
        work.milestone(self.db, item["id"], "frozen", sha=sha, actor="a1")
        return item["id"]

    def open_review(self, lot):
        return review_lot.open_after_merge(
            self.db, lot=lot, klass={"class": "light", "why": "policy of ameesh"},
            merged_sha="b" * 40, pr=476, target="main")

    def test_deux_revues_apres_fusion_de_lots_disjoints_s_assignent_toutes_deux(self):
        self.agent("reviewer1", harness="claude")
        self.agent("reviewer2", harness="codex")
        first = self.source_lot("un chemin léger", "a" * 40)
        second = self.source_lot("un autre chemin léger", "c" * 40)
        calls = []

        def analyze(*args, **kwargs):
            calls.append(kwargs.get("title"))
            return _analysis(TEMPLATE_PATHS)

        with mock.patch.object(fp, "analyze_for_creation", side_effect=analyze):
            one = self.open_review(first)
            two = self.open_review(second)
        self.assertTrue(one["created"], one)
        self.assertTrue(two["created"], two)
        self.assertEqual(calls, [])
        for out in (one, two):
            self.assertEqual(fp.paths_of(self.db, out["id"]), [])
            self.assertEqual(
                storage.of(self.db).work_footprints.for_items([out["id"]]), [])
            self.assertEqual(
                storage.of(self.db).work_footprints.overlapping(out["id"]), [])
        work.assign(self.db, one["id"], "reviewer1", actor="test")
        work.assign(self.db, two["id"], "reviewer2", actor="test")
        self.assertEqual(work.get(self.db, one["id"])["assignee"], "reviewer1")
        self.assertEqual(work.get(self.db, two["id"])["assignee"], "reviewer2")

    def test_un_lot_ordinaire_garde_l_inference_d_empreinte(self):
        calls = []

        def analyze(*args, **kwargs):
            calls.append(kwargs.get("title"))
            return _analysis(TEMPLATE_PATHS)

        with mock.patch.object(fp, "analyze_for_creation", side_effect=analyze):
            item = work.add(
                self.db, title="corriger un chemin ordinaire", app="ameesh",
                body="Relecture après fusion (canon `processus/lots.md` §2) : "
                     "`docs/PLAN-DE-TRAVAIL.md`, `src/ameesh/backlog.py`, "
                     "`src/ameesh/review_lot.py`.")
        self.assertEqual(calls, ["corriger un chemin ordinaire"])
        self.assertEqual(fp.paths_of(self.db, item["id"]), TEMPLATE_PATHS)


if __name__ == "__main__":
    unittest.main()
