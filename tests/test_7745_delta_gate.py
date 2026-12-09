# SPDX-License-Identifier: AGPL-3.0-only
"""#7745 — la porte de fusion lit l'indépendance par delta d'auteur.

Témoins du lot, sur une vraie plage gelée et une vraie lecture de provenance :

(1) une tête à deux familles d'auteurs (codex puis deepseek) est validable avec
    les trois familles : claude+deepseek couvrent le delta codex, claude+codex
    couvrent le delta deepseek (#7678) ;
(2) si un delta n'a qu'un avis d'une autre famille, la porte refuse et nomme
    le commit fautif — un avis d'une famille d'auteur d'un **autre** delta est
    retenu, jamais écarté en bloc ;
(3) un commit réattribué (#7324) porte la famille prouvée du gel sur son delta
    de repli (#10006) : elle ne couvre **aucun** de ses avis ; les deux
    familles d'auteur exclues, la seule famille restante couvre le delta à
    elle seule (#10062).
"""
from __future__ import annotations

import os

from ameesh import merge_queue, registry, review_deltas, work

from .support import PgTestCase
from .test_2447_review_designation_activation import _Repo

FAMILIES = ("claude", "codex", "deepseek")
CRITICAL = "src/ameesh/merge_queue.py"


class _Fixture(PgTestCase):
    """Un lot gelé sur un vrai commit, avec des reçus de provenance exacts."""

    def setUp(self):
        super().setUp()
        for table in ("turn_costs", "provenance_receipts", "canon_state",
                      "quota_gauge_readings"):
            self.db.execute("DELETE FROM %s" % table)
        self.repo = _Repo(os.path.join(self.tmp, "depot"))
        self.repo.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.repo.write(CRITICAL, "base\n")
        self.base = self.repo.commit("base")
        self.repo.git("checkout", "-q", "-b", "lot/7745-delta")

    def agent(self, name, harness):
        registry.upsert(self.db, name, harness=harness, host=self.cfg.host,
                        cwd=self.repo.root, status="idle")
        self.db.execute("UPDATE agent_registry SET team = 'ameesh'"
                        " WHERE name = %s", (name,))

    def receipt(self, subject, *, sha=None, actor, harness):
        self.db.execute(
            "INSERT INTO provenance_receipts"
            " (subject, sha, actor, session, turn, harness, work_item_id)"
            " VALUES (%s, %s, %s, %s, 't', %s, %s)"
            " ON CONFLICT (subject) DO NOTHING",
            (subject, self.frozen if sha is None else sha, actor,
             "s-" + harness, harness, self.lot))

    def open_lot(self, assignee):
        self.item = work.add(self.db, title="porte par delta #7745",
                             app="ameesh", assignee=assignee,
                             branch="lot/7745-delta", branch_target=self.base)
        self.lot = int(self.item["id"])
        work.move(self.db, self.lot, "build")
        work.move(self.db, self.lot, "qa")

    def verdict(self, actor, harness):
        mark = work.milestone(self.db, self.lot, "verdict", sha=self.frozen,
                              actor=actor, verdict="ok")
        self.receipt("milestone:%d" % int(mark["id"]), actor=actor,
                     harness=harness)
        return mark

    def marks(self):
        return work.milestones(self.db, self.lot)

    def klass(self):
        cls = "sensitive"
        return {"class": cls, "project": "ameesh", "repo": self.repo.root,
                "target": self.base, "base_sha": self.base,
                "files": [{"path": CRITICAL, "class": cls, "rule": [CRITICAL]}]}

    def gate(self):
        return merge_queue.review_gate(
            self.db, self.marks(), self.frozen, repo=self.repo.root,
            klass=self.klass(), item=work.get(self.db, self.lot),
            families=FAMILIES)


class TwoAuthorFamiliesTest(_Fixture):
    """Témoin (1) : #7678, la tête codex+deepseek relue par les trois familles."""

    def setUp(self):
        super().setUp()
        self.repo.write(CRITICAL, "codex\n")
        self.first = self.repo.commit("codex delta", agent="codex-author")
        self.repo.write(CRITICAL, "deepseek\n")
        self.frozen = self.repo.commit("deepseek delta", agent="ds-author")
        for name, harness in (("codex-author", "codex"), ("ds-author", "deepseek"),
                              ("claude-r", "claude"), ("codex-r", "codex"),
                              ("deepseek-r", "deepseek")):
            self.agent(name, harness)
        self.open_lot("ds-author")
        self.receipt("commit:" + self.first, sha=self.first,
                     actor="codex-author", harness="codex")
        self.receipt("commit:" + self.frozen, actor="ds-author",
                     harness="deepseek")
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                       actor="ds-author")

    def test_no_verdict_and_one_verdict_never_satisfy_two_review_floor(self):
        no_verdict = self.gate()
        self.assertEqual(no_verdict["required"], 2)
        self.assertFalse(no_verdict["ok"], no_verdict)
        self.verdict("claude-r", "claude")
        one_verdict = self.gate()
        self.assertFalse(one_verdict["ok"], one_verdict)

    def test_the_head_is_valid_with_the_three_families(self):
        for actor, harness in (("claude-r", "claude"), ("codex-r", "codex"),
                               ("deepseek-r", "deepseek")):
            self.verdict(actor, harness)
        out = self.gate()
        self.assertTrue(out["ok"], out)
        rows = {row["sha"]: row for row in out["deltas"]}
        self.assertEqual(set(rows), {self.first, self.frozen})
        self.assertEqual(rows[self.first]["families"], ["codex"])
        self.assertEqual(rows[self.frozen]["families"], ["deepseek"])
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"claude-r", "codex-r", "deepseek-r"})
        # Chaque delta est couvert par les deux familles qu'il n'a pas écrites.
        self.assertEqual(rows[self.first]["eligible"], ["claude", "deepseek"])
        self.assertEqual(rows[self.frozen]["eligible"], ["claude", "codex"])

    def test_one_delta_with_only_one_other_family_is_refused(self):
        # codex+claude : le delta codex n'a que claude, il lui manque deepseek.
        self.verdict("claude-r", "claude")
        self.verdict("codex-r", "codex")
        out = self.gate()
        self.assertFalse(out["ok"], out)
        # L'avis codex n'est plus écarté en bloc : il compte pour le delta
        # deepseek, et la porte le montre.
        self.assertIn("codex-r", {row["actor"] for row in out["accepted"]})
        self.assertIn(self.first[:12], out["why"])
        rows = {row["sha"]: row for row in out["deltas"]}
        self.assertTrue(rows[self.frozen]["covered"])
        self.assertFalse(rows[self.first]["covered"])
        self.assertEqual(rows[self.first]["missing"], 1)
        self.assertEqual(rows[self.first]["eligible"], ["claude"])


class ReassignedCommitTest(_Fixture):
    """Témoin (3) : la famille du gel ne relit pas le delta de repli (#10006)."""

    def setUp(self):
        super().setUp()
        self.repo.write(CRITICAL, "signed ds\n")
        self.frozen = self.repo.commit("signed deepseek", agent="ds-author")
        stamp = float(self.repo.git("log", "-1", "--format=%ct", self.frozen))
        for name, harness in (("ds-author", "deepseek"),
                              ("codex-author", "codex"),
                              ("claude-r", "claude"), ("codex-r", "codex"),
                              ("deepseek-r", "deepseek")):
            self.agent(name, harness)
        # Le commit n'a aucun reçu : son identité Git (ds-author) est prouvée
        # par le tour qui le couvre ; le gel, lui, est prouvé de codex-author.
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES ('ds-author', 'deepseek', 's', to_timestamp(%s))",
            (stamp + 60,))
        self.open_lot("ds-author")
        frozen = work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                                actor="codex-author")
        self.receipt("milestone:%d" % int(frozen["id"]), actor="codex-author",
                     harness="codex")

    def test_the_freezer_family_covers_no_delta(self):
        for actor, harness in (("claude-r", "claude"), ("codex-r", "codex"),
                               ("deepseek-r", "deepseek")):
            self.verdict(actor, harness)
        out = self.gate()
        # deepseek (identité du commit) + codex (reçu du gel) ferment le
        # delta : aucun de leurs avis ne le couvre. #10062 : seule claude
        # reste éligible dans la politique, et un delta à plusieurs familles
        # d'auteurs n'exige alors qu'un avis ; le plancher est conforme au §2
        # (« avis d'une autre famille »).
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["deltas"][0]["families"], ["codex", "deepseek"])
        self.assertEqual(out["deltas"][0]["eligible"], ["claude"])
        self.assertTrue(out["deltas"][0]["covered"])
        # Besoin effectif du delta, calcul partagé par la porte et le train :
        # la politique ne laisse qu'une famille éligible, un avis suffit.
        self.assertEqual(review_deltas.needed_verdicts(
            frozenset(out["deltas"][0]["families"]), FAMILIES, 2), 1)
        self.assertEqual([row["actor"] for row in out["accepted"]],
                         ["claude-r"])
        self.assertEqual({(row["actor"], row["reason"]) for row in out["rejected"]},
                         {("codex-r", "author-family"),
                          ("deepseek-r", "author-family")})
