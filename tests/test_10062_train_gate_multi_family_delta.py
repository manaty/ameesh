# SPDX-License-Identifier: AGPL-3.0-only
"""#10062 — la porte et le train calculent le même besoin sur un delta mixte.

Constat #6625 : le delta `8ee9dc487a9d` est écrit par claude2 et committé par
codex1 (deux familles d'auteurs) ; seule la famille deepseek reste éligible.
La porte et le train exigeaient deux avis indépendants pour ce delta, alors
qu'une seule famille peut le relire : le train refusait un lot que la porte
avait validé. Le besoin d'un delta qui mêle plusieurs familles d'auteurs est
maintenant borné par les familles **déclarées par la politique** moins celles
de ses auteurs (`review_deltas.needed_verdicts`), calcul partagé par la porte,
le train, la désignation et le gel. Une famille déclarée mais pas encore
entendue reste due ; `distinct=False` ne réduit jamais le besoin.

Témoin : une tête d'un seul commit écrit par claude et committé par codex,
relue par deepseek. #11677 : sans sortie tracée, porte et train refusent ;
avec elle, la porte passe et le train qualifie la même tête. Sans aucun
avis deepseek, les deux refusent et nomment le delta sans famille éligible.
"""
from __future__ import annotations

import os

from ameesh import merge_queue, registry, review_deltas, work

from .support import PgTestCase
from .test_1467_train_history import HistoryFixture, _git

FAMILIES = ("claude", "codex", "deepseek")
PATH = "src/ameesh/merge_queue.py"


class MultiFamilyDeltaTest(HistoryFixture, PgTestCase):
    """Un delta claude+codex, une seule famille de relecture : deepseek."""

    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "-B", "mixed", self.base)
        self.head = self.mixed_commit("claude wrote, codex committed",
                                      author="claude2", committer="codex1")
        for name, harness in (("claude2", "claude"), ("codex1", "codex"),
                              ("ds-r", "deepseek")):
            registry.upsert(self.db, name, harness=harness, host=self.cfg.host,
                            cwd=self.repo, status="idle")
        # Le commit n'a pas de reçu : sa famille vient du journal des tours,
        # pour l'auteur Git comme pour le committer (#3805).
        self.turn("claude2", "claude")
        self.turn("codex1", "codex")
        self.frozen = self.freeze(self.head, actor="author")
        self.turn("author", "deepseek")
        self.entry = dict(self.entry, frozen_id=self.frozen["id"],
                          frozen_sha=self.head)
        self.klass = {"class": "sensitive",
                      "files": ({"path": PATH, "class": "sensitive",
                                 "rule": [PATH]},),
                      "base_sha": self.base, "target": "main"}

    def mixed_commit(self, text, *, author, committer, path=PATH):
        """Un commit dont l'auteur Git et le committer sont deux agents."""
        address = "%s@ameesh.invalid"
        env = dict(os.environ,
                   GIT_AUTHOR_NAME=author,
                   GIT_AUTHOR_EMAIL=address % author,
                   GIT_COMMITTER_NAME=committer,
                   GIT_COMMITTER_EMAIL=address % committer)
        destination = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(destination) or self.repo, exist_ok=True)
        with open(destination, "w", encoding="utf-8") as target:
            target.write(text)
        _git(self.repo, "add", path, env=env)
        _git(self.repo, "commit", "-qm", text, env=env)
        return _git(self.repo, "rev-parse", "HEAD", env=env)

    def gate(self):
        """La porte de fusion, sans le train : mêmes jalons, même tête."""
        return merge_queue.review_gate(
            self.db, self.marks(), self.head, repo=self.repo,
            klass=self.klass, item=work.get(self.db, self.lot),
            families=FAMILIES)

    def marks(self):
        return work.milestones(self.db, self.lot)

    def test_one_deepseek_verdict_opens_the_gate_and_the_train(self):
        self.verdict(self.head, "ds-r", "deepseek")
        # #11677 : la borne ne vaut que levée par la sortie tracée du pilote
        # sur cette tête ; sans elle, porte et train refusent (même calcul).
        gate = self.gate()
        self.assertFalse(gate["ok"], gate)
        self.assertIn(review_deltas.SHORT_FAMILIES, gate["why"])
        from ameesh import review_provenance_exit
        review_provenance_exit.record(
            self.cfg, self.db, self.lot, self.head, reason="delta mixte",
            target="current", actor="human:smichea")
        gate = self.gate()
        self.assertTrue(gate["ok"], gate)
        rows = {row["sha"]: row for row in gate["deltas"]}
        self.assertTrue(rows[self.head]["covered"])
        self.assertNotIn("missing", rows[self.head])
        # Le train lit la **même** tête avec ses familles historiques et
        # passe : pas de refus « 1 missing » sur le delta mixte.
        prepared = self.qualify()
        train_gate = prepared["reviews"]["gate"]
        self.assertTrue(train_gate["ok"], train_gate)
        rows = {row["sha"]: row for row in train_gate["deltas"]}
        self.assertEqual(rows[self.head]["families"], ["claude", "codex"])
        self.assertEqual(rows[self.head]["eligible"], ["deepseek"])
        self.assertTrue(rows[self.head]["covered"])

    def test_a_second_declared_eligible_family_is_still_due(self):
        # Quatre familles déclarées : pour le delta claude+codex, deepseek et
        # gemini sont éligibles ; un seul avis deepseek ne couvre pas.
        four = ("claude", "codex", "deepseek", "gemini")
        self.verdict(self.head, "ds-r", "deepseek")
        out = merge_queue.review_gate(
            self.db, self.marks(), self.head, repo=self.repo,
            klass=self.klass, item=work.get(self.db, self.lot),
            families=four)
        self.assertFalse(out["ok"], out)
        rows = {row["sha"]: row for row in out["deltas"]}
        self.assertEqual(rows[self.head]["eligible"], ["deepseek"])
        self.assertEqual(rows[self.head]["missing"], 1)

    def test_no_reduction_when_families_need_not_be_distinct(self):
        # distinct=False : deux avis deepseek sont permis par la politique ;
        # un seul ne suffit donc pas, même sur un delta mixte.
        self.verdict(self.head, "ds-r", "deepseek")
        out = merge_queue.review_gate(
            self.db, self.marks(), self.head, repo=self.repo,
            klass=self.klass, item=work.get(self.db, self.lot),
            families=FAMILIES, distinct_families=False)
        self.assertFalse(out["ok"], out)
        rows = {row["sha"]: row for row in out["deltas"]}
        self.assertEqual(rows[self.head]["missing"], 1)

    def test_no_eligible_family_is_an_explicit_refusal_everywhere(self):
        # Les seuls avis disponibles viennent des deux familles d'auteur :
        # aucune famille éligible, la porte refuse et nomme le delta.
        self.verdict(self.head, "r1", "claude")
        gate = self.gate()
        self.assertFalse(gate["ok"], gate)
        rows = {row["sha"]: row for row in gate["deltas"]}
        self.assertEqual(rows[self.head]["eligible"], [])
        # #11677 : le besoin reste entier (2) sans sortie tracée.
        self.assertEqual(rows[self.head]["missing"], 2)
        self.assertIn(self.head[:12], gate["why"])
        with self.assertRaisesRegex(Exception, "2 missing"):
            self.qualify()
