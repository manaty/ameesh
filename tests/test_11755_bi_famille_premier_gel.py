# SPDX-License-Identifier: AGPL-3.0-only
"""#11755 (#11731 point 3) — la désignation prévient dès le premier gel.

Un auteur deepseek qui gèle un lot sensible sous un forfait claude (#11298)
est désigné codex + deepseek ; s'il reprend le lot sous son harnais propre,
ses deltas portent les deux familles et le regel ne trouve plus que codex
(#11711, #11666). Le premier gel le dit dans la raison de la désignation,
sans changer les sièges.
"""
from __future__ import annotations

import unittest

from ameesh import review_designation as rd

FAMILIES = ("claude", "codex", "deepseek")
SHA = "a" * 40
LOT = {"id": 11755, "title": "t", "app": "ameesh", "assignee": "impl-06"}
RULES = {"rules": [{"paths": ["src/ameesh/db.py"], "reviews": 2},
                   {"paths": ["src/ameesh/work.py"], "reviews": 1}]}


def row(name, harness):
    return {"name": name, "team": "ameesh", "harness": harness,
            "session_harness": harness, "status": "idle", "mode": "execute",
            "status_text": "", "capabilities": ["read", "report-drift", "propose"],
            "roles": ["implementation"]}


class Port:
    def __init__(self):
        self.commits = []

    def latest_freeze(self, lot):
        return {"id": 1, "sha": SHA}

    def recorded(self, lot, freeze_id):
        return None

    def commit(self, lot, *, freeze, required, state, reviewers, missing, why,
               authors, policy_ref="", notify="", messages=(),
               unknown_authors=(), manual=()):
        out = {"state": state, "reviewers": [dict(r) for r in reviewers],
               "why": why, "messages": list(messages)}
        self.commits.append(out)
        return out


class BiFamilyNoticeTest(unittest.TestCase):

    def notice(self, authors, own, required=2, excluded=()):
        return rd.bi_family_notice(authors, own, required=required,
                                   families=FAMILIES, excluded_families=excluded)

    def test_borrowed_forfait_on_a_two_family_lot_is_announced(self):
        text = self.notice([{"name": "impl-06", "family": "claude"}],
                           {"impl-06": "deepseek"})
        self.assertIn("impl-06 (wrote under claude, own family deepseek)", text)
        self.assertIn("only codex remains", text)
        self.assertIn("#11731", text)

    def test_own_family_or_light_lot_says_nothing(self):
        author = [{"name": "impl-06", "family": "claude"}]
        self.assertEqual(self.notice(author, {"impl-06": "claude"}), "")
        self.assertEqual(self.notice(author, {}), "")
        self.assertEqual(self.notice(author, {"impl-06": "deepseek"}, required=1), "")

    def test_enough_families_left_says_nothing(self):
        text = rd.bi_family_notice(
            [{"name": "impl-06", "family": "claude"}], {"impl-06": "deepseek"},
            required=2, families=FAMILIES + ("gemini",))
        self.assertEqual(text, "")

    def test_proven_bi_family_author_and_exclusion(self):
        text = self.notice([{"name": "cx1", "family": "",
                             "families": ["codex", "deepseek"]}], {})
        self.assertIn("cx1 (wrote under codex, deepseek, own family ?)", text)
        text = self.notice([{"name": "impl-06", "family": "claude"}],
                           {"impl-06": "deepseek"}, excluded=("codex",))
        self.assertIn("no family remains", text)


class ApplyTest(unittest.TestCase):

    def apply(self, own):
        port = Port()
        pool = rd.candidates_from_registry(
            [row("cx", "codex"), row("ds", "deepseek")], families=FAMILIES,
            project="ameesh")
        out = rd.apply(LOT, policy=RULES, paths=["src/ameesh/db.py"], port=port,
                       freeze_sha=SHA, authors=[{"name": "impl-06", "family": "claude"}],
                       candidates=pool, risk="sensitive", notify="mesh-design",
                       families=FAMILIES, own_families=own)
        return out

    def test_first_freeze_designates_and_warns(self):
        out = self.apply({"impl-06": "deepseek"})
        self.assertEqual(out["state"], rd.DESIGNATED)
        self.assertEqual(sorted(r["family"] for r in out["reviewers"]),
                         ["codex", "deepseek"])
        self.assertIn("author bi-family", out["why"])

    def test_single_family_author_is_unchanged(self):
        out = self.apply({"impl-06": "claude"})
        self.assertEqual(out["state"], rd.DESIGNATED)
        self.assertNotIn("bi-family", out["why"])
        self.assertNotIn("bi-family", self.apply(None)["why"])


if __name__ == "__main__":
    unittest.main()
