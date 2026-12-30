# SPDX-License-Identifier: AGPL-3.0-only
"""#11542 — le relevé rattache un lot à la fusion du train qui l'a livré.

#11436 : la tête gelée 5fa73a65 est fusionnée dans `develop` par le commit de
train 30fd86903. `train_git._commit` date ce commit du max des dates de ses
parents + 1 s, donc avant le jalon `frozen` ; `probe` concluait « déjà ancêtre
au gel, pas une livraison » et `sync-merges` laissait le lot ouvert. Le train
nomme pourtant le membre et son gel : cette preuve prime la date du commit.
"""
from __future__ import annotations

import json
import os
import subprocess

from ameesh import registry, storage, work
from ameesh.modules.dev import plan_git

from .support import PgTestCase


class TrainMergeDeliveryTest(PgTestCase):
    frozen_commit_ts = 1798608231
    freeze_ts = 1798608258

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "depot11542")
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "develop")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.hooksPath", os.devnull)
        self.base = self.commit("socle", when=self.frozen_commit_ts - 3600)
        self.git("checkout", "-q", "-b", "lot/11436")
        self.frozen = self.commit("travail", when=self.frozen_commit_ts)
        self.git("checkout", "-q", "develop")
        registry.upsert(self.db, "claude1", harness="claude", host=self.cfg.host,
                        cwd=self.repo)
        self.item = work.add(self.db, title="lot train", app="ameesh",
                             assignee="claude1", actor="orch")
        for state in ("build", "qa"):
            work.move(self.db, self.item["id"], state, actor="orch")
        self.frozen_id = self.freeze_milestone(self.frozen, at=self.freeze_ts)
        self.carrier = self.train_merge(self.frozen_id, self.frozen,
                                        when=self.frozen_commit_ts + 1)
        self.git("update-ref", "refs/heads/develop", self.carrier)
        self.git("update-ref", "refs/remotes/origin/develop", self.carrier)
        self.git("config", "ameesh.target", "origin/develop")

    def git(self, *args, env=None):
        full = dict(os.environ)
        if env:
            full.update(env)
        proc = subprocess.run(["git", "-C", self.repo, *args], capture_output=True,
                              text=True, env=full)
        if proc.returncode != 0:
            raise AssertionError("git %s: %s" % (" ".join(args), proc.stderr))
        return proc.stdout.strip()

    def commit(self, name, *, when):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as fh:
            fh.write(name + "\n")
        self.git("add", name)
        self.git("commit", "-qm", "ajoute %s" % name,
                 env=dict(GIT_AUTHOR_DATE="@%d +0000" % int(when),
                          GIT_COMMITTER_DATE="@%d +0000" % int(when)))
        return self.git("rev-parse", "HEAD")

    def freeze_milestone(self, sha, *, at):
        storage.of(self.db).work.add_milestone(
            self.item["id"], "frozen", sha=sha, actor="auteur", verdict=None, note="")
        row = self.db.query(
            "SELECT id FROM work_item_milestones WHERE work_item_id = %s"
            " AND kind = 'frozen' ORDER BY id DESC LIMIT 1", [self.item["id"]])[0]
        mid = int(row["id"])
        self.db.execute("UPDATE work_item_milestones SET at = to_timestamp(%s)"
                        " WHERE id = %s", [at, mid])
        return mid

    def train_merge(self, member_frozen_id, member_frozen, *, when):
        tree = self.git("rev-parse", member_frozen + "^{tree}")
        lot = int(self.item["id"])
        message = ("Integration train\n\n"
                   + json.dumps(dict(
                       base=self.base,
                       members=[[lot, 1, "develop", int(member_frozen_id),
                                 member_frozen, "github.com/o/r"]],
                       nonce="fixture", source="github.com/o/r", target="develop"),
                       sort_keys=True)
                   + "\n\nameesh-work: %d\n" % lot)
        env = dict(os.environ, GIT_AUTHOR_NAME="ameesh train",
                   GIT_AUTHOR_EMAIL="train@ameesh.invalid",
                   GIT_COMMITTER_NAME="ameesh train",
                   GIT_COMMITTER_EMAIL="train@ameesh.invalid",
                   GIT_AUTHOR_DATE="@%d +0000" % int(when),
                   GIT_COMMITTER_DATE="@%d +0000" % int(when))
        proc = subprocess.run(["git", "-C", self.repo, "commit-tree", tree,
                               "-p", self.base, "-p", member_frozen],
                              input=message, text=True, capture_output=True, env=env)
        if proc.returncode != 0:
            raise AssertionError("commit-tree: %s" % proc.stderr)
        return proc.stdout.strip()

    def entry(self, report):
        return next(r for r in report["results"] if r["work_item"] == self.item["id"])

    def test_sync_merges_closes_the_lot_attached_to_a_post_freeze_train_merge(self):
        self.assertTrue(plan_git._content_ancestor(
            self.repo, self.frozen, "origin/develop", at_ts=self.freeze_ts,
            lot=self.item["id"], frozen_id=self.frozen_id))
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop",
                                      dry_run=True)
        entry = self.entry(report)
        self.assertEqual(entry["result"], "would-merge", entry)
        self.assertEqual((entry["how"], entry["ref"]), ("ancestor", self.frozen))
        self.assertIn("integration train %s" % self.carrier[:12], entry["detail"])
        self.assertEqual(work.get(self.db, self.item["id"])["state"], "qa")
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop")
        entry = self.entry(report)
        self.assertEqual(entry["result"], "merged", entry)
        self.assertIn(work.get(self.db, self.item["id"])["state"], work.MERGED_STATES)
        merged = [mark for mark in work.milestones(self.db, self.item["id"])
                  if mark["kind"] == "merged" and not mark.get("annulled")]
        self.assertEqual([mark["sha"] for mark in merged], [self.frozen])

    def test_refrozen_same_head_after_the_train_merge_is_not_a_delivery(self):
        second_id = self.freeze_milestone(self.frozen, at=self.freeze_ts + 600)
        self.assertGreater(second_id, self.frozen_id)
        self.assertFalse(plan_git._content_ancestor(
            self.repo, self.frozen, "origin/develop", at_ts=self.freeze_ts + 600,
            lot=self.item["id"], frozen_id=second_id))
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop")
        entry = self.entry(report)
        self.assertEqual(entry["result"], "open", entry)
        self.assertIn("already an ancestor", entry["detail"])
        self.assertEqual(work.get(self.db, self.item["id"])["state"], "qa")
