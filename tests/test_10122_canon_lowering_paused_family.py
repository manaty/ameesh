# SPDX-License-Identifier: AGPL-3.0-only
"""#10122 — le repli d'une famille en pause est une baisse d'exigence.

`paused_family_reviews: 1` posé ou élargi sur une règle `train_reviews`, ou
`reviews.paused_family_min_hours` ouvert ou baissé, laissent tous les comptes
`reviews` inchangés mais permettent à la porte d'admettre un lot sur un avis :
`canon_lowering` les compte comme une baisse (plancher de deux avis).
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from ameesh import canon_lowering

from .test_3554_canon_lowering import MECHANICS, _cfg, _federation, _Repo

SECRET_RULE = '"deploy/**/*secret*"\n            reviews: 2'
BATCH_RULE = '"src/batch/**"\n            reviews: 2'
KEY = "\n            paused_family_reviews: 1"


def _keyed(text, rule):
    assert rule in text, rule
    return text.replace(rule, rule + KEY)


def _min_hours(hours):
    return MECHANICS.replace("  light_reviews: 1\n", "  light_reviews: 1\n"
                             "  paused_family_min_hours: %d\n" % hours)


class PausedFamilyLoweringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10122-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.canon = _Repo(os.path.join(self.tmp, "canon"))
        self.project = _Repo(os.path.join(self.tmp, "ameesh"))
        for path in ("deploy/keep-secret.py", "deploy/run.py", "src/batch/job.py",
                     "README.md"):
            self.project.write(path, "x\n")
        self.project.commit("project")
        self.cfg = _cfg(self.canon.root, {
            "ameesh": {"repo": self.project.root, "target": "main"},
            "nexlink": {"repo": self.project.root, "target": "main"},
        })
        canon_lowering._SCANNED.clear()
        canon_lowering._LOADED.clear()
        canon_lowering._GLOBAL.clear()

    def _pair(self, base_federation, head_federation, *,
              base_mechanics=MECHANICS, head_mechanics=MECHANICS):
        self.canon.write("processus/mecanique.yaml", base_mechanics)
        self.canon.write("federation.yaml", base_federation)
        base = self.canon.commit("base")
        self.canon.write("processus/mecanique.yaml", head_mechanics)
        self.canon.write("federation.yaml", head_federation)
        head = self.canon.commit("head")
        return canon_lowering.for_lot(
            self.cfg, self.canon.root, base, head,
            ["federation.yaml", "processus/mecanique.yaml"])

    def test_adding_paused_family_reviews_is_a_lowering(self):
        plain = _federation(batch_reviews=2)
        found = self._pair(plain, _keyed(plain, SECRET_RULE))
        self.assertEqual(found.errors, ())
        self.assertGreater(found.floor, 0)
        self.assertEqual([(item.path, item.reason) for item in found.lowered],
                         [("deploy/keep-secret.py", "paused_family_reviews 0→1")])
        self.assertEqual(found.lowered[0].before_reviews,
                         found.lowered[0].after_reviews)
        text = found.journal_text()
        self.assertIn("deploy/keep-secret.py", text)
        self.assertIn("(paused_family_reviews 0→1)", text)
        self.assertEqual(found.to_dict()["lowered"][0]["reason"],
                         "paused_family_reviews 0→1")

    def test_widening_paused_family_reviews_is_a_lowering(self):
        base = _keyed(_federation(batch_reviews=2), SECRET_RULE)
        found = self._pair(base, _keyed(base, BATCH_RULE))
        self.assertEqual(found.floor, 2)
        self.assertEqual([item.path for item in found.lowered], ["src/batch/job.py"])

    def test_removing_paused_family_reviews_is_a_hardening(self):
        plain = _federation(batch_reviews=2)
        found = self._pair(_keyed(plain, SECRET_RULE), plain)
        self.assertEqual(found.floor, 0)
        self.assertEqual(found.lowered, ())
        self.assertGreaterEqual(found.hardened, 1)

    def test_a_key_shadowed_by_an_unkeyed_maximal_rule_lowers_nothing(self):
        # La clé posée sur `deploy/**` (1 avis) ne couvre pas keep-secret.py,
        # dont la règle maximale (2 avis) ne l'accorde pas.
        plain = _federation(batch_reviews=2)
        rule = '"deploy/**"\n            reviews: 1'
        found = self._pair(plain, _keyed(plain, rule))
        self.assertEqual(found.floor, 0, found.journal_text())

    def test_paused_family_min_hours_opening_or_lowering_is_a_lowering(self):
        plain = _federation(batch_reviews=2)
        for before, after, lowered in ((None, 12, True), (24, 12, True),
                                       (12, 24, False), (12, None, False),
                                       (12, 12, False)):
            with self.subTest(before=before, after=after):
                canon_lowering._GLOBAL.clear()
                found = self._pair(
                    plain, plain + "# %s\n" % after,
                    base_mechanics=MECHANICS if before is None else _min_hours(before),
                    head_mechanics=MECHANICS if after is None else _min_hours(after))
                self.assertEqual(found.errors, ())
                if lowered:
                    self.assertEqual(found.floor, 2)
                    self.assertEqual(found.lowered_settings, (
                        "reviews.paused_family_min_hours %d→%d"
                        % (before or 0, after),))
                    self.assertIn("paused_family_min_hours", found.journal_text())
                else:
                    self.assertEqual(found.floor, 0)
                    self.assertEqual(found.lowered_settings, ())

    def test_an_old_journal_dict_without_settings_still_renders(self):
        data = canon_lowering.Detection(
            base="a" * 40, head="b" * 40, errors=("doute",)).to_dict()
        data.pop("lowered_settings")
        self.assertIn("doute", canon_lowering.journal_text(data))


if __name__ == "__main__":
    unittest.main()
