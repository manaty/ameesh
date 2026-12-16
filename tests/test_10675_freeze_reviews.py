# SPDX-License-Identifier: AGPL-3.0-only
"""#10675 — `work show` distingue la tête relue de la création des avis du gel.

Nexlink #10137 (16/12) : `reviewed: null` (création, #2988) lu comme « aucun
avis » alors que trois `ok` nommaient la tête gelée ; relecteurs relancés et
une VM réveillée pour rien. `freeze_reviews` expose les avis du gel courant,
en lecture seule : rien n'en est déduit, le quorum reste à `review_gate`.
"""
from __future__ import annotations

import json
import unittest

from ameesh import intake_neighbors, mesh_cli, plan_git, work

from .support import PgTestCase

OLD = "a" * 40
NEW = "b" * 40


def _mark(id_, kind, sha, at, actor="", verdict="", note=""):
    return {"id": id_, "kind": kind, "sha": sha, "at_ts": float(at),
            "actor": actor, "verdict": verdict, "note": note}


class FreezeReviewsTest(unittest.TestCase):

    def test_avis_courants_sans_tete_relue_de_creation(self):
        rows = [_mark(1, "frozen", NEW, 10, "auteur"),
                _mark(2, "verdict", NEW, 11, "r1", "ok"),
                _mark(3, "verdict", NEW[:12], 12, "r2", "ok"),
                _mark(4, "verdict", NEW, 13, "r3", "ok")]
        view = plan_git.freeze_reviews(rows)
        self.assertEqual(view["sha"], NEW)
        self.assertEqual([v["actor"] for v in view["verdicts"]], ["r1", "r2", "r3"])
        self.assertEqual(view["other_heads"], 0)
        self.assertFalse(view["authorizes"])
        self.assertEqual(view["quorum"], "merge_queue.review_gate")
        line = intake_neighbors.format_freeze_reviews(view)
        self.assertIn("3 at bbbbbbbbbbbb", line)
        self.assertIn("quorum: merge_queue.review_gate", line)

    def test_avis_seulement_sur_l_ancienne_tete(self):
        rows = [_mark(1, "frozen", OLD, 10, "auteur"),
                _mark(2, "verdict", OLD, 11, "r1", "ok"),
                _mark(3, "frozen", NEW, 20, "auteur")]
        view = plan_git.freeze_reviews(rows)
        self.assertEqual((view["sha"], view["verdicts"], view["other_heads"]),
                         (NEW, [], 1))
        self.assertEqual(intake_neighbors.format_freeze_reviews(view),
                         "0 at bbbbbbbbbbbb ; 1 on other heads — read-only, "
                         "quorum: merge_queue.review_gate")

    def test_absence_de_gel(self):
        self.assertIsNone(intake_neighbors.format_freeze_reviews(
            plan_git.freeze_reviews([])))
        view = plan_git.freeze_reviews([_mark(1, "verdict", OLD, 11, "r1", "ok")])
        self.assertEqual((view["sha"], view["freeze"], view["other_heads"]), ("", None, 1))
        self.assertEqual(intake_neighbors.format_freeze_reviews(view),
                         "— (no freeze) ; 1 on other heads")

    def test_relecture_reportee_et_dernier_avis_par_relecteur(self):
        rows = [_mark(1, "frozen", OLD, 10, "auteur"),
                _mark(2, "verdict", OLD, 11, "r1", "ok"),
                _mark(3, "frozen", NEW, 20, "auteur"),
                _mark(4, "verdict", NEW, 21, "r1", "ok",
                      "verdict carried: alignment %s → %s on develop@cccc" % (OLD[:12], NEW[:12])),
                _mark(5, "verdict", NEW, 22, "r2", "blocked"),
                _mark(6, "verdict", NEW, 23, "r2", "ok")]
        view = plan_git.freeze_reviews(rows)
        self.assertEqual([(v["actor"], v["verdict"], v["carried"]) for v in view["verdicts"]],
                         [("r1", "ok", True), ("r2", "ok", False)])
        self.assertIn("(r1 ok (carried), r2 ok)",
                      intake_neighbors.format_freeze_reviews(view))

    def test_jalon_annule_ecarte(self):
        rows = [_mark(1, "frozen", NEW, 10, "auteur"),
                dict(_mark(2, "verdict", NEW, 11, "r1", "ok"), annulled=True)]
        self.assertEqual(plan_git.freeze_reviews(rows)["verdicts"], [])


class WorkShowFreezeReviewsTest(PgTestCase):

    def test_json_garde_reviewed_et_ajoute_freeze_reviews(self):
        lot = int(work.add(self.db, title="lot gelé", app="p")["id"])
        for kind, actor, verdict in (("frozen", "auteur", None),
                                     ("verdict", "r1", "ok")):
            self.db.execute(
                "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, verdict)"
                " VALUES (%s, %s, %s, %s, %s)", (lot, kind, NEW, actor, verdict))
        item = mesh_cli.work_detail(self.cfg, self.db, lot)
        self.assertIn("reviewed", item)
        self.assertEqual(item["freeze_reviews"]["sha"], NEW)
        self.assertEqual([v["actor"] for v in item["freeze_reviews"]["verdicts"]], ["r1"])
        proc = self.mesh("work", "show", str(lot), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("reviewed", payload)
        self.assertFalse(payload["freeze_reviews"]["authorizes"])
        proc = self.mesh("work", "show", str(lot))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("freeze reviews: 1 at bbbbbbbbbbbb (r1 ok)", proc.stdout)


if __name__ == "__main__":
    unittest.main()
