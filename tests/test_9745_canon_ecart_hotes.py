# SPDX-License-Identifier: AGPL-3.0-only
"""#9745 : un écart canon limité aux fiches d'hôtes n'est pas une dérive.

Coupure nexlink du 03/12 23:00Z : la synchro canon de l'hôte était en retard
(commit audité = épingle f7095a0a), mais le lecteur classe/barème de la porte
lisait déjà le canon à sa référence configurée 108e1bd2. Le diff ne touchait
que hotes/ameesh-ci-{1,2,3}.md : aucune règle d'avis, et pourtant le train a
refusé de composer. Le diff épingle..référence fait foi, comme pour la
requalification mécanique (#3366) ; tout fichier de règles ou tout diff
illisible reste un écart.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from ameesh import mechanics, review_lot, train_canon, work

DECLARES = {"review_policies": {"risk_classes": {
    "projects": {"nexlink": {"default": "light", "rules": []}}}}}


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(text)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", path)
    return _git(repo, "rev-parse", "HEAD")


class CanonEcartHotesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "canon")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q")
        _commit(self.repo, "federation.yaml", "id: manaty\n")
        _commit(self.repo, "processus/mecanique.yaml", "version: 1\n")
        self.pin = _commit(self.repo, "hotes/ameesh-agents-2.md", "a\n")

    def gap(self, ref, *, root=None, pin=None):
        pin = pin or self.pin
        source = types.SimpleNamespace(mode="git", repo=self.repo, commit=ref, prefix="")
        canon = types.SimpleNamespace(root=root or self.repo, sources=[source],
                                      federation=DECLARES)
        with mock.patch.object(work, "configured_canons", return_value=[canon]), \
                mock.patch.object(mechanics, "light_reviews_at", return_value=1), \
                mock.patch.object(mechanics, "review_flags_at",
                                  return_value=(True, True)), \
                mock.patch.object(mechanics, "load_global",
                                  return_value=types.SimpleNamespace(
                                      families=("claude", "codex"))), \
                mock.patch.object(review_lot, "compiled_families",
                                  return_value=("claude", "codex")):
            return train_canon.gate_rules_gap(object(), object(), "nexlink",
                                              self.repo, pin)

    def test_incident_hotes_only_reference_ahead_is_no_gap(self):
        _commit(self.repo, "hotes/ameesh-ci-1.md", "ci1\n")
        _commit(self.repo, "hotes/ameesh-ci-2.md", "ci2\n")
        ref = _commit(self.repo, "hotes/ameesh-ci-3.md", "ci3\n")
        self.assertEqual(self.gap(ref), "")

    def test_federation_change_stays_a_gap(self):
        ref = _commit(self.repo, "federation.yaml", "id: manaty\nx: 1\n")
        self.assertIn("référence configurée", self.gap(ref))

    def test_member_federation_change_stays_a_gap(self):
        ref = _commit(self.repo, "membres/nexlink/federation.yaml", "id: nx\n")
        self.assertIn("référence configurée", self.gap(ref))

    def test_mechanics_change_stays_a_gap(self):
        ref = _commit(self.repo, "processus/mecanique.yaml", "version: 2\n")
        self.assertIn("référence configurée", self.gap(ref))

    def test_other_canon_root_stays_a_gap(self):
        ref = _commit(self.repo, "hotes/ameesh-ci-1.md", "ci1\n")
        other = os.path.join(self.tmp.name, "autre")
        os.makedirs(other)
        self.assertIn("référence configurée", self.gap(ref, root=other))

    def test_unreadable_reference_stays_a_gap(self):
        self.assertIn("référence configurée", self.gap("c" * 40))
        self.assertIn("référence configurée", self.gap("abc"))


if __name__ == "__main__":
    unittest.main()
