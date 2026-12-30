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
import unittest
from unittest import mock

from ameesh import registry, storage, train, work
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

    def train_merge(self, member_frozen_id, member_frozen, *, when,
                    first_parent=None):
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
                               "-p", first_parent or self.base, "-p", member_frozen],
                              input=message, text=True, capture_output=True, env=env)
        if proc.returncode != 0:
            raise AssertionError("commit-tree: %s" % proc.stderr)
        return proc.stdout.strip()

    def target_commit(self, message, parent, *, when):
        env = dict(os.environ, GIT_AUTHOR_DATE="@%d +0000" % int(when),
                   GIT_COMMITTER_DATE="@%d +0000" % int(when))
        tree = self.git("rev-parse", parent + "^{tree}")
        proc = subprocess.run(["git", "-C", self.repo, "commit-tree", tree,
                               "-p", parent],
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
        self.assertEqual((entry["how"], entry["ref"]), ("ancestor", self.carrier))
        self.assertIn("integration train %s" % self.carrier[:12], entry["detail"])
        self.assertEqual(work.get(self.db, self.item["id"])["state"], "qa")
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop")
        entry = self.entry(report)
        self.assertEqual(entry["result"], "merged", entry)
        self.assertEqual((entry["how"], entry["ref"]), ("ancestor", self.carrier))
        self.assertIn(work.get(self.db, self.item["id"])["state"], work.MERGED_STATES)
        merged = [mark for mark in work.milestones(self.db, self.item["id"])
                  if mark["kind"] == "merged" and not mark.get("annulled")]
        self.assertEqual([mark["sha"] for mark in merged], [self.carrier])

    def test_train_delivery_carrier_skips_commits_before_and_after_the_merge(self):
        between = self.target_commit("entre", self.base,
                                     when=self.frozen_commit_ts - 1800)
        carrier = self.train_merge(self.frozen_id, self.frozen,
                                   when=self.frozen_commit_ts + 1,
                                   first_parent=between)
        after = self.target_commit("apres", carrier,
                                   when=self.frozen_commit_ts + 100)
        self.git("update-ref", "refs/heads/develop", after)
        self.git("update-ref", "refs/remotes/origin/develop", after)
        delivery = plan_git._train_delivery(
            self.repo, self.frozen, "origin/develop",
            lot=self.item["id"], frozen_id=self.frozen_id)
        self.assertIsNotNone(delivery)
        self.assertEqual(delivery["sha"], carrier)
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop",
                                      dry_run=True)
        entry = self.entry(report)
        self.assertEqual((entry["result"], entry["how"], entry["ref"]),
                         ("would-merge", "ancestor", carrier))
        self.assertIn("integration train %s" % carrier[:12], entry["detail"])

    def test_sync_merges_retention_guards_name_the_train_merge_sha(self):
        self.register("dev-a", "claude")
        work.note(self.db, self.item["id"], "hold: passe réelle due", actor="dev-a")
        entered = plan_git.entered_in(self.repo, self.carrier, "origin/develop")
        self.assertFalse(entered(self.frozen_commit_ts - 300))
        self.assertTrue(entered(self.freeze_ts + 10))
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop",
                                      dry_run=True)
        entry = self.entry(report)
        self.assertEqual((entry["result"], entry["ref"], entry["retention"]["what"]),
                         ("would-withhold", self.carrier, "hold"))
        self.assertIn(self.carrier[:12], entry["detail"])
        self.assertEqual(work.get(self.db, self.item["id"])["state"], "qa")
        report = plan_git.sync_merges(self.db, self.repo, target="origin/develop")
        entry = self.entry(report)
        self.assertEqual((entry["result"], entry["ref"], entry["retention"]["what"]),
                         ("withheld", self.carrier, "hold"))
        self.assertIn(self.carrier[:12], entry["detail"])
        self.assertEqual(work.get(self.db, self.item["id"])["state"], "qa")
        merged = [mark for mark in work.milestones(self.db, self.item["id"])
                  if mark["kind"] == "merged" and not mark.get("annulled")]
        self.assertEqual(merged, [])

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


class MockPortsSettlementGuardTest(unittest.TestCase):
    """#11552 : un port factice (Mock) n'active pas le règlement des membres.

    `getattr(mock, "settles_members", False)` rend un Mock vrai : sans la
    garde stricte `is True`, le règlement était appelé puis l'état copié sans
    enrôlement, et la suite de l'étape ne mutait plus l'état chargé."""

    def state(self):
        return {"source": "s", "target": "develop", "phase": "landed",
                "plan": {"id": "p1", "head": "a" * 40,
                         "members": [{"work_item_id": 1}]},
                "settlement_pending": [{"lot": 1}]}

    def engine(self, ports):
        return train.Engine(ports, source="s", target="develop",
                            policy=train.Policy(enabled=True))

    def test_mock_ports_do_not_settle_members_nor_copy_the_state(self):
        state = self.state()
        ports = mock.Mock()
        result, changed = self.engine(ports)._reconcile_member_settlement(state, 10.0)
        self.assertIs(result, state)
        self.assertFalse(changed)
        ports.settle_pending.assert_not_called()

    def test_real_port_without_pending_returns_the_state_untouched(self):
        class Ports:
            settles_members = True

            def settle_pending(self, entries, *, now=None):
                raise AssertionError("settle_pending should not be called")

        state = {"source": "s", "target": "develop", "phase": "ci",
                 "plan": {"id": "p1", "head": "a" * 40}}
        result, changed = self.engine(Ports())._reconcile_member_settlement(state, 10.0)
        self.assertIs(result, state)
        self.assertFalse(changed)
