# SPDX-License-Identifier: AGPL-3.0-only
"""#10324 — un `ok` de la famille de l'auteur n'éteint plus le repli ni l'exception.

Le compte brut des `ok` (deux : un indépendant, un de la famille de l'auteur)
désactivait le repli #6990 et l'exception owner #10138 avant l'exclusion des
auteurs ; l'avis écarté bloquait l'admission (#10313).
"""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import merge_queue, review_exception, review_family_paused, work

HEAD = "a" * 40
T = 1792812000.0
H = 3600.0
FAMILIES = ("claude", "codex", "deepseek")
KLASS = {"class": "sensitive", "doubt": False,
         "files": [{"path": "src/ameesh/merge_queue.py", "class": "sensitive",
                    "rule": ["src/ameesh/merge_queue.py"]}],
         "train_reviews": 2,
         "train_reviews_paths": {"src/ameesh/merge_queue.py": 2},
         "train_reviews_wide": 0,
         "paused_family_min_hours": 12, "paused_family_reviews": 1}
FAMILY = {"author": "claude", "rel": "deepseek", "aud": "claude",
          "cx1": "codex"}.get
EXCEPTION = {"schema": review_exception.SCHEMA, "decision": 252875, "option": "a",
             "family": "codex", "until": T + 16 * H, "required": 2, "admitted": 1}
FALLBACK = {"schema": review_family_paused.FALLBACK_SCHEMA, "family": "codex",
            "resume_ts": T + 30 * H, "accounts": ["primary"], "min_hours": 12,
            "required": 2, "shortfall": 1}


def marks(*actors):
    rows = [{"id": 1, "kind": "frozen", "sha": HEAD, "actor": "author",
             "at_ts": T - 4 * H}]
    for index, actor in enumerate(actors):
        rows.append({"id": 3 + index, "kind": "verdict", "sha": HEAD, "actor": actor,
                     "verdict": "ok", "at_ts": T - H + index})
    return rows


def gate(actors, *, exception=None, fallback=None, record=True, packet=True):
    with mock.patch.object(review_exception, "of_lot", return_value=exception), \
            mock.patch.object(merge_queue, "_paused_family_fallback",
                              return_value=fallback), \
            mock.patch.object(merge_queue, "_record_paused_family_fallback") as kept, \
            mock.patch.object(merge_queue, "_exact_verdict_receipt", return_value={}), \
            mock.patch.object(work, "note") as noted:
        out = merge_queue.review_gate(
            types.SimpleNamespace(), marks(*actors), HEAD, klass=dict(KLASS),
            item={"id": 10313, "app": "ameesh", "assignee": "author", "state": "qa"},
            families=FAMILIES, family_of=lambda name: FAMILY(name, ""),
            record=record, packet=packet, now=T)
    return out, noted, kept


class AuthorFamilyOkTest(unittest.TestCase):

    def test_the_owner_exception_admits_despite_an_author_family_ok(self):
        # #10313 : rel-01 (deepseek) + auditeur (claude, famille de l'auteur).
        out, noted, _ = gate(("rel", "aud"), exception=EXCEPTION)
        self.assertTrue(out["ok"], out["why"])
        self.assertEqual(out["required"], 1)
        self.assertEqual(out["exception"]["decision"], 252875)
        self.assertEqual([row["actor"] for row in out["accepted"]], ["rel"])
        self.assertEqual([row["reason"] for row in out["rejected"]], ["author-family"])
        noted.assert_called_once()

    def test_the_after_family_is_compared_to_the_independent_ok(self):
        # L'avis écarté (claude) précède l'avis indépendant (codex) : le
        # contrôle B2 lit l'avis retenu, jamais `latest_ok[0]`.
        out, noted, _ = gate(("aud", "cx1"), exception=EXCEPTION)
        self.assertFalse(out["ok"])
        self.assertEqual(out["required"], 2)
        self.assertIn("also the family of the remaining review", out["exception_refused"])
        noted.assert_not_called()

    def test_the_paused_family_fallback_admits_despite_an_author_family_ok(self):
        out, _, kept = gate(("rel", "aud"), fallback=FALLBACK)
        self.assertTrue(out["ok"], out["why"])
        self.assertEqual(out["fallback"]["family"], "codex")
        kept.assert_called_once()

    def test_a_direct_merge_still_keeps_both_reviews(self):
        for packet in (False, None):
            with self.subTest(packet=packet):
                out, noted, kept = gate(("rel", "aud"), exception=EXCEPTION,
                                        fallback=FALLBACK, packet=packet)
                self.assertFalse(out["ok"])
                self.assertIn("reserved to a packet admission", out["why"])
                noted.assert_not_called()
                kept.assert_not_called()

    def test_no_reduction_without_proof(self):
        out, _, _ = gate(("rel", "aud"))
        self.assertFalse(out["ok"])
        self.assertEqual(out["required"], 2)

    def test_two_independent_families_need_no_reduction(self):
        out, noted, _ = gate(("rel", "cx1"), exception=EXCEPTION)
        self.assertTrue(out["ok"], out["why"])
        self.assertEqual(out["required"], 2)
        self.assertNotIn("exception", out)
        noted.assert_not_called()


if __name__ == "__main__":
    unittest.main()
