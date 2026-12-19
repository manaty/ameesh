# SPDX-License-Identifier: AGPL-3.0-only
"""#10842 — la porte, la désignation et le train lisent les mêmes deltas d'un
lot qui embarque le gel d'un autre lot.

Constat (19/12, nexlink #10534) : #10534 (deepseek) fusionne la branche gelée
de #10137 (claude). La porte retirait les commits du parent parce que sa propre
porte était satisfaite sur une tête antérieure (#4478) et validait le lot avec
deux avis claude et codex ; le train lisait la plage entière et refusait
l'admission faute d'avis deepseek sur les deltas claude du parent. Le lot
restait « validated » sans pouvoir entrer, et sa réservation de migration
retardait les autres.

Option (b), canon §2 (« independence is never assumed ») : les deltas du
parent ne sont relus que sur sa tête ; ils sont exclus partout, et l'enfant
attend l'atterrissage du parent avec la cause `blocked_by #N`. Le quorum de
l'enfant reste celui de ses propres deltas, jamais abaissé.

Témoin : le lot B (deepseek) fusionne la branche gelée du lot A (claude). La
porte, la lecture de la désignation et l'admission au train rendent le même
verdict (`blocked_by #A`) et la même liste de deltas ; une fois A fusionné
dans la cible, la porte et le train s'ouvrent sur les mêmes deltas.
"""
from __future__ import annotations

from unittest import mock

from ameesh import (merge_queue, registry, review_authors,
                    review_designation_activation as act, storage, work,
                    work_dependencies)
from ameesh.train import TrainError

from .support import PgTestCase
from .test_1467_train_history import HistoryFixture

FAMILIES = ("claude", "codex", "deepseek")


class StackedForeignFreezeTest(HistoryFixture, PgTestCase):
    """B (deepseek) embarque le gel de A (claude) par une fusion."""

    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "parent-author", harness="claude",
                        host=self.cfg.host, cwd=self.repo, status="idle")
        self.parent = int(work.add(
            self.db, title="parent", app=self.project.name,
            assignee="parent-author", branch="lot/parent",
            branch_target="main", actor="fixture")["id"])
        # A : un commit claude gelé, sur sa propre branche.
        self.git("checkout", "-q", "-B", "parent", self.base)
        self.parent_head = self.commit("parent work", actor="parent-author",
                                       path="parent.txt")
        storage.of(self.db).provenance.add(
            "commit:" + self.parent_head, self.parent_head, "parent-author",
            "s-claude", "t-claude", "claude", work_item_id=self.parent)
        self.ops.add_milestone(self.parent, "frozen", sha=self.parent_head,
                               actor="parent-author", verdict=None, note="")
        # B : son travail, puis la fusion de la branche gelée de A.
        self.git("checkout", "-q", "-B", "child", self.base)
        own = self.commit("child work", actor="author", path="child.txt")
        self.receipt_commit(own, "author", "deepseek")
        self.git("merge", "-q", "--no-ff", "-m", "merge parent", "parent")
        self.child_head = self.git("rev-parse", "HEAD")
        self.receipt_commit(self.child_head, "author", "deepseek")
        self.own = own
        work_dependencies.add(self.db, self.lot, self.parent, actor="author")
        frozen = self.freeze(self.child_head)
        self.turn("author", "deepseek")
        # Le quorum des deltas propres de B (deepseek) : claude et codex.
        self.verdict(self.child_head, "r1", "claude")
        self.verdict(self.child_head, "r2", "codex")
        self.entry = dict(self.entry, frozen_id=frozen["id"],
                          frozen_sha=self.child_head)

    def klass_on(self, base):
        return {"class": "sensitive", "base_sha": base, "target": "main",
                "files": ({"path": "child.txt", "class": "sensitive",
                           "rule": None},
                          {"path": "parent.txt", "class": "sensitive",
                           "rule": None})}

    def gate(self, base, **extra):
        return merge_queue.review_gate(
            self.db, work.milestones(self.db, self.lot), self.child_head,
            repo=self.repo, klass=self.klass_on(base),
            item=work.get(self.db, self.lot), families=FAMILIES,
            required=2, **extra)

    def designation_deltas(self, base):
        """La lecture de la désignation au gel : bornes de `prepare`."""
        _start, _paths, commits = act._range(self.repo, base, self.child_head)
        item = work.get(self.db, self.lot)
        freeze = max((mark for mark in work.milestones(self.db, self.lot)
                      if mark["kind"] == "frozen"), key=lambda mark: mark["id"])
        families: dict = {}
        review_authors.reading(
            self.db, item, freeze, commits, self.repo, families=FAMILIES,
            base=base, head=self.child_head, target=base,
            commit_families_out=families,
            admitted_heads=act._declared_parent_heads(
                self.db, item, self.repo, self.child_head))
        return sorted(families)

    def train(self, base):
        """L'admission au train, et la porte qu'elle a réellement lue."""
        seen = []
        real = merge_queue.review_gate

        def spy(*args, **kwargs):
            out = real(*args, **kwargs)
            seen.append(out)
            return out

        with mock.patch.object(merge_queue, "review_gate", side_effect=spy):
            try:
                result, error = self.history.qualify_subject(
                    self.entry, base, required=2, klass=self.klass_on(base)), None
            except TrainError as exc:
                result, error = None, exc
        return result, error, seen[-1]

    @staticmethod
    def deltas(gate):
        return sorted(row["sha"] for row in gate.get("deltas") or ())

    def test_an_open_parent_holds_the_child_with_the_same_deltas(self):
        gate = self.gate(self.base)
        self.assertFalse(gate["ok"], gate)
        self.assertEqual(gate["blocked_by"], [self.parent])
        self.assertIn("blocked_by #%d" % self.parent, gate["why"])
        # Le parent n'est un delta de l'enfant ni à la porte, ni à la
        # désignation, ni au train, qui refuse pour la même cause.
        designation = self.designation_deltas(self.base)
        self.assertEqual(designation, [self.own])
        self.assertEqual(self.deltas(gate), designation)
        result, error, train_gate = self.train(self.base)
        self.assertIsNone(result)
        self.assertIn("blocked_by #%d" % self.parent, str(error))
        self.assertEqual(train_gate["blocked_by"], [self.parent])
        self.assertEqual(self.deltas(train_gate), designation)
        # Le quorum des deltas propres est acquis ; seule l'attente ferme.
        self.assertTrue(gate["why"].startswith("blocked_by #%d" % self.parent),
                        gate["why"])
        self.assertTrue(train_gate["why"].startswith("blocked_by"), train_gate)

    def test_the_same_vehicle_covers_the_parent(self):
        # #3513 : le parent admis plus tôt dans le même véhicule atterrit
        # avec l'enfant ; il ne le retient pas.
        gate = self.gate(self.base, admitted_heads=(self.parent_head,))
        self.assertTrue(gate["ok"], gate["why"])
        self.assertNotIn("blocked_by", gate)
        self.assertEqual(self.deltas(gate), [self.own])

    def test_a_landed_parent_opens_the_gate_and_the_train_alike(self):
        # A atterrit : la cible avance sur sa tête, le lot est fusionné.
        self.git("branch", "-f", "main", self.parent_head)
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s",
                        (self.parent,))
        landed = self.parent_head
        gate = self.gate(landed)
        self.assertTrue(gate["ok"], gate["why"])
        self.assertNotIn("blocked_by", gate)
        result, error, train_gate = self.train(landed)
        self.assertIsNone(error)
        self.assertTrue(result["reviews"]["gate"]["ok"])
        self.assertEqual(self.deltas(train_gate), self.deltas(gate))
        self.assertEqual(self.designation_deltas(landed), self.deltas(gate))
        self.assertEqual(self.deltas(gate), [self.own])

    def test_a_parent_already_in_the_target_no_longer_holds(self):
        # La cible contient la tête du parent avant que le balayage des
        # fusions ne le dise fusionné : il a atterri, l'enfant n'attend plus.
        self.git("branch", "-f", "main", self.parent_head)
        gate = self.gate(self.parent_head)
        self.assertTrue(gate["ok"], gate["why"])
        self.assertNotIn("blocked_by", gate)
        _result, error, train_gate = self.train(self.parent_head)
        self.assertIsNone(error)
        self.assertEqual(self.deltas(train_gate), self.deltas(gate))
