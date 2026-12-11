# SPDX-License-Identifier: AGPL-3.0-only
"""#10318 — la comparaison du canon ne dépend plus de l'hôte qui la calcule.

Constat (#10305, home#368) : la désignation au gel, sur un hôte sans les
dépôts des projets, concluait au doute (deux avis) ; le rafraîchissement, sur
un autre hôte, mesurait (un avis) ; la porte refusait puis validait la même
tête selon l'hôte. Et `for_lot` rendait None (plancher 0) sur un dépôt vide ou
inexistant, ou un commit qui ne se résout pas.

Témoins : un dépôt ou un commit illisible sur un diff de politique donne
floor=2 ; la porte et la désignation lisent la même conclusion pour un même
gel, quel que soit l'hôte, et un doute journalisé tient jusqu'à une mesure.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from ameesh import (canon_lowering, lot_class, merge_queue, registry,
                    review_designation_activation as act, storage, work)

from .support import PgTestCase
from .test_3554_canon_lowering import MECHANICS, _cfg, _federation, _Repo


def _canon(root):
    canon = _Repo(os.path.join(root, "canon"))
    canon.write("processus/mecanique.yaml", MECHANICS)
    canon.write("federation.yaml", _federation())
    canon.write("agents/pilot.md", "---\ntitle: pilot\n---\n")
    return canon, canon.commit("base")


def _project(root):
    project = _Repo(os.path.join(root, "ameesh"))
    for index in range(3):
        project.write("src/batch/f%02d.py" % index, "x\n")
    project.write("README.md", "x\n")
    project.commit("project")
    return project


class UnreadableIsADoubtTest(unittest.TestCase):
    """Défaut (2) : un dépôt ou un commit illisible n'est jamais un plancher 0."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10318-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.canon, self.base = _canon(self.tmp)
        self.canon.write("federation.yaml", _federation(secret_rule=False))
        self.head = self.canon.commit("head")
        self.cfg = _cfg(self.canon.root)

    def test_a_missing_or_empty_repository_gives_two_reviews(self):
        for repo in ("/nonexistent", "", os.path.join(self.tmp, "empty")):
            if repo.endswith("empty"):
                _Repo(repo)
            with self.subTest(repo=repo):
                found = canon_lowering.for_lot(self.cfg, repo, self.base,
                                               self.head, ["federation.yaml"])
                self.assertIsNotNone(found)
                self.assertEqual(found.floor, 2)
                self.assertTrue(found.errors)

    def test_an_unresolved_commit_gives_two_reviews(self):
        for base, head in ((self.base, "f" * 40), ("e" * 40, self.head),
                           (self.base, "")):
            with self.subTest(base=base[:4], head=head[:4]):
                found = canon_lowering.for_lot(self.cfg, self.canon.root, base,
                                               head, ["federation.yaml"])
                self.assertIsNotNone(found)
                self.assertEqual(found.floor, 2)
                self.assertIn("commit illisible", found.errors[0])

    def test_a_diff_outside_the_policy_still_costs_nothing(self):
        self.assertIsNone(canon_lowering.for_lot(
            self.cfg, "/nonexistent", self.base, "f" * 40, ["README.md"]))


class SettleTest(unittest.TestCase):
    """Défaut (1) : une seule conclusion par tête, réglée par le journal."""

    HEAD = "b" * 40

    def _entry(self, floor, measured, ident=1):
        return {"schema": canon_lowering.EVIDENCE_SCHEMA, "base": "a" * 40,
                "head": self.HEAD, "floor": floor, "measured": measured,
                "id": ident}

    def _measure(self, lowered=()):
        return canon_lowering.Detection(base="a" * 40, head=self.HEAD,
                                        lowered=lowered, hardened=3)

    def _doubt(self):
        return canon_lowering.Detection(
            base="a" * 40, head=self.HEAD,
            errors=("politique de ameesh modifiée mais dépôt illisible",))

    def test_a_journaled_doubt_holds_against_an_unjournaled_measure(self):
        found = canon_lowering.settle(self._measure(), [self._entry(2, False)])
        self.assertEqual(found.floor, 2)
        self.assertIn("doute non levé", found.settled_by)

    def test_a_journaled_measure_lifts_a_doubt_of_this_host(self):
        found = canon_lowering.settle(self._doubt(), [self._entry(2, False, 1),
                                                      self._entry(0, True, 2)])
        self.assertEqual(found.floor, 0)
        self.assertEqual(found.errors, ())
        self.assertTrue(found.lifted)
        self.assertIn("journal #2", found.settled_by)

    def test_the_designation_measure_lifts_the_journaled_doubt(self):
        found = canon_lowering.settle(self._measure(), [self._entry(2, False)],
                                      lifts=True)
        self.assertEqual(found.floor, 0)
        self.assertEqual(found.journal["evidence"]["measured"], True)
        self.assertEqual(found.journal["evidence"]["floor"], 0)

    def test_a_lowering_proved_here_is_never_ignored(self):
        lowered = (canon_lowering.Lowered("ameesh", "deploy/x", "sensitive",
                                          "light", 2, 1),)
        found = canon_lowering.settle(self._measure(lowered),
                                      [self._entry(0, True)])
        self.assertEqual(found.floor, 2)

    def test_a_journaled_lowering_binds_a_measure_without_one(self):
        found = canon_lowering.settle(self._measure(), [self._entry(2, True)],
                                      lifts=True)
        self.assertEqual(found.floor, 2)

    def test_forged_or_foreign_lines_do_not_count(self):
        self.assertIsNone(canon_lowering._entry({"evidence": None}))
        self.assertIsNone(canon_lowering._entry(
            {"evidence": {"schema": "other", "floor": 0, "measured": True,
                          "head": self.HEAD}}))
        self.assertIsNone(canon_lowering._entry(
            {"evidence": {"schema": canon_lowering.EVIDENCE_SCHEMA, "floor": 1,
                          "measured": True, "head": self.HEAD}}))


class SameConclusionAcrossHostsTest(PgTestCase):
    """Porte et désignation lisent la même conclusion pour un même gel."""

    def setUp(self):
        super().setUp()
        self.tmp_repo = tempfile.mkdtemp(prefix="ameesh-10318-db-")
        self.addCleanup(shutil.rmtree, self.tmp_repo, True)
        self.canon, self.base = _canon(self.tmp_repo)
        self.canon.git("checkout", "-q", "-b", "canon/10318-policy")
        # un durcissement (home#176) : mesuré, il ne coûte rien ; sans le
        # dépôt du projet, c'est un doute
        self.canon.write("federation.yaml", _federation(batch_reviews=2))
        self.head = self.canon.commit("head")
        self.project = _project(self.tmp_repo)
        # hôte A : sans les dépôts des projets ; hôte B : avec
        self.host_a = _cfg(self.canon.root)
        self.host_b = _cfg(self.canon.root, {
            "ameesh": {"repo": self.project.root, "target": "main"},
            "nexlink": {"repo": self.project.root, "target": "main"}})
        registry.upsert(self.db, "author", harness="deepseek",
                        host="test", status="idle")
        self.item = work.add(self.db, title="canon : durcissement",
                             app="ameesh", branch="canon/10318-policy",
                             branch_target="main", assignee="author")
        self.lot = int(self.item["id"])
        self.mark = storage.of(self.db).work.add_milestone(
            self.lot, "frozen", sha=self.head, actor="author", verdict=None,
            note="")
        self.freeze = {"id": int(self.mark["id"]), "sha": self.head}

    def _designate(self, cfg):
        """La désignation au gel (ou son rafraîchissement) sur un hôte."""
        policy = act.Policy(rules=(), families=("claude", "codex", "deepseek"),
                            risk="light", required=1, ref="canon@base",
                            commit=self.base, source=self.canon.root)
        target = act.Target(repo=self.canon.root, declared="main",
                            sha=self.base, head=self.head)
        with mock.patch.object(act, "_policy", return_value=policy):
            inputs = act.prepare(cfg, self.db, self.lot, freeze=self.freeze,
                                 fetch=False, target=target)
        self.assertNotIsInstance(inputs, act.Unavailable, inputs)
        item = work.get(self.db, self.lot)
        act._note_canon_lowering(self.db, item, self.freeze, inputs)
        return inputs.policy.required

    def _gate(self, cfg):
        klass = lot_class.of_lot(self.db, self.lot, cfg=cfg,
                                 repo=self.canon.root, base=self.base)
        return int((klass.get("canon_lowering") or {}).get("floor") or 0)

    def test_the_gate_reads_the_designation_conclusion_on_every_host(self):
        # 1. gel sur l'hôte A : doute, deux avis, journalisé
        self.assertEqual(self._designate(self.host_a), 2)
        # 2. la porte, sur l'un ou l'autre hôte, lit le même doute
        self.assertEqual(self._gate(self.host_a), 2)
        self.assertEqual(self._gate(self.host_b), 2)
        # 3. le rafraîchissement sur l'hôte B mesure : la mesure datée lève
        self.assertEqual(self._designate(self.host_b), 1)
        # 4. la porte lit la mesure sur les deux hôtes, même sans les dépôts
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)
        # 5. un nouveau gel sur l'hôte A ne fait pas retomber dans le doute
        self.assertEqual(self._designate(self.host_a), 1)
        rows = storage.of(self.db).work.events_noted(
            canon_lowering.PREFIX, 0.0, ids=[self.lot])
        proofs = [canon_lowering._entry(row) for row in rows]
        self.assertEqual(sorted((p["measured"], p["floor"]) for p in proofs),
                         [(False, 2), (True, 0)], rows)

    def test_the_required_count_is_the_same_for_gate_and_designation(self):
        self._designate(self.host_b)
        klass = lot_class.of_lot(self.db, self.lot, cfg=self.host_a,
                                 repo=self.canon.root, base=self.base)
        self.assertNotIn("reviews_floor_by", klass)
        self.assertEqual(self._designate(self.host_a), 1)
        self.assertLessEqual(merge_queue.required_verdicts(klass), 1)


if __name__ == "__main__":
    unittest.main()
