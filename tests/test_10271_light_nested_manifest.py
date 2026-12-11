# SPDX-License-Identifier: AGPL-3.0-only
"""#10271 — un lot léger garde le plancher `light_reviews` du canon.

#10234 (auteur claude, dix fichiers classés `light`) a été gelé avec
`required: 2` : le repli `CRITICAL_SCOPE` prenait le `pyproject.toml` d'un
banc d'exemple (`examples/fixtures/...`) pour le manifeste du projet, et la
porte attendait une seconde famille introuvable. Le manifeste de la racine
reste un chemin critique ; celui d'un exemple suit la classe que le canon lui
donne (`light`), et le lot demande alors un avis.

Témoins : les dix chemins du gel 29431bf5078e de #10234 demandent un avis ;
la porte l'accepte sur un `ok` deepseek quand l'auteur est claude ; le
`pyproject.toml` de la racine garde deux avis quand aucune règle ne le nomme.
"""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import lot_class, mechanics, merge_queue
from ameesh import review_designation_activation as rda
from ameesh.modules.dev import review

HEAD = "a" * 40
FAMILIES = {"author": "claude", "deepseek": "deepseek"}

#: les dix chemins du gel 29431bf5078e de #10234, tous classés `light`.
PATHS_10234 = (
    "docs/api/module-contract-v1-coverage.md",
    "docs/api/module-contract-v1.d/10234.md",
    "docs/api/module-contract-v1.md",
    "docs/api/module-contract-v1.surface.json",
    "examples/fixtures/public-fixture-witness/README.md",
    "examples/fixtures/restored-database-witness/README.md",
    "examples/fixtures/restored-database-witness/pyproject.toml",
    "examples/fixtures/restored-database-witness/restored_witness.py",
    "src/ameesh/public/fixture.py",
    "tests/test_10234_fixture_attach.py",
)


def canon(*, rules=(), reviews=(), default="light"):
    """Un canon en mémoire : classe et nombre d'avis du projet ameesh."""
    source = types.SimpleNamespace(mode="git", repo="fixture", commit=HEAD,
                                   prefix="")
    return types.SimpleNamespace(root="fixture", sources=[source], federation={
        "review_policies": {
            "risk_classes": {"projects": {"ameesh": {
                "default": default, "rules": list(rules)}}},
            "train_reviews": {
                "schema": "ameesh-train-reviews-policy/1",
                "projects": {"ameesh": {"rules": list(reviews)}}},
        }})


def klass_of(paths, *, source=None):
    """La classe du gel, avec le plancher léger `light_reviews: 1` du canon."""
    source = source or canon()
    with mock.patch.object(mechanics, "light_reviews_at", return_value=1), \
            mock.patch.object(mechanics, "review_flags_at", return_value=(False, True)):
        return lot_class.class_of_paths([source], "ameesh", list(paths))


class LightNestedManifestTest(unittest.TestCase):
    def test_the_10234_paths_need_one_review(self):
        klass = klass_of(PATHS_10234)
        self.assertEqual(klass["class"], "light")
        self.assertFalse(klass["doubt"])
        self.assertFalse(merge_queue.critical_scope(klass))
        self.assertEqual(merge_queue.required_verdicts(klass), 1)

    def test_the_gate_accepts_a_deepseek_ok_from_a_claude_author(self):
        klass = klass_of(PATHS_10234)
        marks = [{"kind": "verdict", "verdict": "ok", "sha": HEAD,
                  "actor": "deepseek", "at_ts": 1, "id": 1}]
        with mock.patch.object(merge_queue, "actor_family",
                               side_effect=lambda _db, name, **_: FAMILIES.get(name, "")):
            gate = merge_queue.review_gate(None, marks, HEAD, klass=klass,
                                           item={"assignee": "author"})
        self.assertEqual(gate["class"], "light")
        self.assertEqual(gate["required"], 1)
        self.assertTrue(gate["ok"], gate["why"])

    def test_the_root_manifest_keeps_the_two_review_floor(self):
        # Le motif de secours garde son rôle pour le manifeste du projet : un
        # `pyproject.toml` de la racine, qu'aucune règle ne nomme, demande deux
        # avis (comme avant #10271).
        klass = klass_of(("pyproject.toml",))
        self.assertTrue(merge_queue.critical_scope(klass))
        self.assertEqual(merge_queue.required_verdicts(klass), 2)


class DesignationPolicyTest(unittest.TestCase):
    def test_the_designation_reads_the_same_one_review(self):
        # La désignation au gel (`_policy`) et la porte lisent le même
        # `required_verdicts` : le gel de #10234 avait écrit `policy: 2`.
        loaded = types.SimpleNamespace(
            reviews_for=lambda paths: mechanics.ReviewNeed("light", 1),
            review_policy=review.ReviewPolicy(default="light", rules=()),
            rules=(), families=("claude", "deepseek"),
            source="fixture@%s" % HEAD)
        source = types.SimpleNamespace(repo="fixture", commit=HEAD)
        cfg = types.SimpleNamespace(canon="fixture")
        with mock.patch.object(rda, "policy_sources",
                               return_value=[(source, HEAD, loaded)]):
            policy = rda._policy(cfg, None, "ameesh", list(PATHS_10234))
        self.assertNotIsInstance(policy, rda.Unavailable)
        self.assertEqual((policy.risk, policy.required), ("light", 1))


if __name__ == "__main__":
    unittest.main()
