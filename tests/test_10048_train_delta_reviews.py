# SPDX-License-Identifier: AGPL-3.0-only
"""#10048 — le train relit l'indépendance par delta d'auteur.

La porte de fusion lit l'indépendance par commit (#7745) : une famille
d'auteur ne ferme que son propre delta. Le train appelle la même porte, mais
la classe qu'il lui passait (`Requirement.klass`) ne portait ni la base gelée
ni la cible ; `merge_queue._attribution_on_freeze` rendait alors `None` et la
porte retombait sur la règle « tête entière » : la famille de tout auteur de
la tête était exclue, et un lot à deux familles d'auteurs sur des deltas
disjoints ne pouvait plus entrer dans aucun paquet (#6625).

Témoin : une tête gelée écrite par deepseek puis codex sur deux fichiers
disjoints, relue par claude, codex et deepseek. Chaque delta est couvert par
les deux familles qu'il n'a pas écrites ; le lot est préparé puis inscrit au
train.
"""
from __future__ import annotations

import json
import os
import subprocess
import types
import unittest

from ameesh import (registry, resolutions, train_admissions, train_candidates,
                    train_git, train_history, train_policy, work)
from .support import PgTestCase
from .test_1467_train_history import HistoryFixture


class TrainDeltaReviewsTest(HistoryFixture, PgTestCase):
    """Un lot à deux familles d'auteurs entre au train par la règle par delta."""

    def setUp(self):
        super().setUp()
        # Une base neuve qui porte la politique d'avis auditée (le commit de
        # politique est la base du lot : il n'apparaît pas dans le diff gelé).
        self.git("checkout", "-q", "-B", "fixture", self.base)
        policy = dict(
            review_policies=dict(
                risk_classes=dict(projects={self.project.name: dict(
                    default="sensitive", rules=[])}),
                train_reviews=dict(
                    schema="ameesh-train-reviews-policy/1",
                    projects={self.project.name: dict(rules=[dict(
                        paths=["delta/deepseek.txt", "delta/codex.txt"],
                        reviews=2)])})))
        self.base = self.commit(json.dumps(policy), actor="canon",
                                path="federation.yaml")
        registry.upsert(self.db, "codex-author", harness="codex",
                        host=self.cfg.host, cwd=self.repo, status="idle")
        registry.upsert(self.db, "ds-r", harness="deepseek",
                        host=self.cfg.host, cwd=self.repo, status="idle")
        self.first = self.commit("deepseek delta", actor="author",
                                 path="delta/deepseek.txt")
        self.receipt_commit(self.first, "author", "deepseek")
        self.head = self.commit("codex delta", actor="codex-author",
                                path="delta/codex.txt")
        self.receipt_commit(self.head, "codex-author", "codex")
        self.frozen = self.freeze(self.head, actor="author")
        # Avis croisés : chaque famille relit le delta de l'autre.
        self.verdict(self.head, "r1", "claude")
        self.verdict(self.head, "r2", "codex")
        self.verdict(self.head, "ds-r", "deepseek")
        self.git("branch", "main", self.base)
        self.git("branch", "lot/history", self.head)
        origin = os.path.join(self.repo, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, origin],
                       check=True, capture_output=True)
        self.git("remote", "add", "origin", origin)
        self.db.execute(
            "UPDATE work_items SET app = %s, branch = %s, branch_target = %s"
            " WHERE id = %s",
            (self.project.name, "lot/history", "origin/main", self.lot))
        self.item = work.get(self.db, self.lot)
        self.project = types.SimpleNamespace(name=self.project.name,
                                             repo=self.repo, target="main")
        clone = resolutions.Replayer(self.repo,
                                     os.path.join(self.repo, "private.clone"))
        self.repository = train_git.Repository(self.project, clone)
        self.history = train_history.Recorded(
            self.db, clone.path, provider=self.history.provider,
            review_rules=self.history.review_rules)
        self.policy = train_policy.Versioned(self.repo, self.base,
                                             self.project.name)
        self.admissions = train_admissions.Admissions(
            self.db, self.project, self.history, policy=self.policy)
        self.preparation = train_candidates.Preparation(
            self.db, self.project, repository=self.repository,
            history=self.history, policy=self.policy)
        self.candidate = dict(
            work_item_id=self.lot, branch="lot/history", target="main",
            causes=[], candidate=dict(sha=self.head, origin="frozen",
                                      declared=self.frozen))

    def requirement(self):
        subject = dict(work_item_id=self.lot, branch="lot/history",
                       target="main", source=self.repository.source,
                       frozen_id=self.frozen["id"], frozen_sha=self.head)
        return train_admissions.requirement_of(
            self.db, self.policy, self.item, subject, self.base, self.repo)

    def test_the_train_class_carries_the_frozen_base_and_the_target(self):
        requirement = self.requirement()
        klass = requirement.klass()
        self.assertEqual(klass["base_sha"], self.base)
        self.assertEqual(klass["target"], "main")

    def test_two_author_families_on_disjoint_deltas_are_enrolled(self):
        prepared = self.preparation.prepare(self.candidate, self.base)
        gate = prepared["history"]["reviews"]["gate"]
        self.assertTrue(gate["ok"], gate)
        rows = {row["sha"]: row for row in gate["deltas"]}
        self.assertEqual(set(rows), {self.first, self.head})
        self.assertEqual(rows[self.first]["families"], ["deepseek"])
        self.assertEqual(rows[self.head]["families"], ["codex"])
        self.assertEqual(rows[self.first]["eligible"], ["claude", "codex"])
        self.assertEqual(rows[self.head]["eligible"], ["claude", "deepseek"])
        self.assertTrue(rows[self.first]["covered"])
        self.assertTrue(rows[self.head]["covered"])
        # « Lot inscrit » : l'enrôlement réel écrit la génération de paquet.
        enrollment = train_candidates.Enrollment(
            self.preparation, self.admissions,
            initial=lambda db, **context: True)
        result = enrollment.enroll(self.candidate, self.base, actor="fixture")
        self.assertTrue(result["entry"]["packet_allocated"])
        self.assertEqual(result["entry"]["state"], "queued")
        self.assertTrue(
            result["proof"]["members"][0]["history"]["reviews"]["gate"]["ok"])
        self.assertEqual([row["work_item_id"] for row in self.admissions.entries()],
                         [self.lot])


if __name__ == "__main__":
    unittest.main()
