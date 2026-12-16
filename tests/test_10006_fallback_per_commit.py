# SPDX-License-Identifier: AGPL-3.0-only
"""#10006 — la provenance du repli reste par commit, jamais globale.

Constat #6625 (gel #52069) : le repli `fallback_commits` du journal des tours
attachait la famille de l'acteur du gel à **tous** les deltas. Une tête à deux
auteurs de familles distinctes (codex1 pour l'essentiel, claude2 pour #9948)
devenait impossible à relire : les 292 deltas étaient claude+codex, donc seule
DeepSeek restait éligible.

Deux témoins sur une vraie plage gelée et une vraie lecture de provenance :

(1) un commit sans reçu attribué par le journal (claude) et un commit reçu de
    codex : le doute du gel #7324 ne ferme que le delta qu'il porte ; les deux
    relecteurs croisés (claude sur le delta codex, codex sur le delta claude)
    sont acceptés, et un troisième avis rétablit le plancher de deux familles.
(2) la réémission d'un commit claude dont l'objet d'origine a été forcé hors
    de toute ref : son reçu exact, relu dans le registre de provenance, rend
    le commit claude seul — sans le repli committer+auteur qui le rendait
    claude+codex.
"""
from __future__ import annotations

from ameesh import work

from .test_7745_delta_gate import CRITICAL, _Fixture


class _CrossFixture(_Fixture):
    """Deux deltas de familles distinctes, gelés par orchestrateur (claude)."""

    def prep(self):
        self.repo.write(CRITICAL, "codex\n")
        self.first = self.repo.commit("codex delta", agent="codex-author")
        self.repo.write(CRITICAL, "claude\n")
        self.original = self.repo.commit("claude delta", agent="claude-author")
        for name, harness in (("codex-author", "codex"),
                              ("claude-author", "claude"),
                              ("claude-r", "claude"), ("codex-r", "codex"),
                              ("deepseek-r", "deepseek")):
            self.agent(name, harness)
        self.open_lot("codex-author")
        self.receipt("commit:" + self.first, sha=self.first,
                     actor="codex-author", harness="codex")

    def freeze(self, sha):
        mark = work.milestone(self.db, self.lot, "frozen", sha=sha,
                              actor="orchestrateur")
        self.receipt("milestone:%d" % int(mark["id"]), sha=sha,
                     actor="orchestrateur", harness="claude")
        self.frozen = sha
        return mark

    def families(self, out):
        return {row["sha"]: row["families"] for row in out["deltas"]}

    def cross_verdicts(self):
        self.verdict("claude-r", "claude")
        self.verdict("codex-r", "codex")


class FallbackStaysOnItsCommitTest(_CrossFixture):
    """(1) #6625 : le doute du gel ne contamine pas les autres deltas."""

    def setUp(self):
        super().setUp()
        self.prep()
        self.freeze(self.original)
        stamp = float(self.repo.git("log", "-1", "--format=%ct", self.frozen))
        # Le commit claude n'a aucun reçu : le journal des tours le prouve.
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES ('claude-author', 'claude', 's', to_timestamp(%s))",
            (stamp + 60,))

    def test_the_freezer_family_covers_only_the_fallback_commit(self):
        self.cross_verdicts()
        out = self.gate()
        self.assertEqual(
            self.families(out),
            {self.frozen: ["claude"], self.first: ["codex"]}, out)

    def test_two_cross_reviewers_are_accepted(self):
        self.cross_verdicts()
        out = self.gate()
        self.assertFalse(out["ok"], out)     # une seule autre famille par delta
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"claude-r", "codex-r"}, out)
        rows = {row["sha"]: row for row in out["deltas"]}
        self.assertEqual(rows[self.frozen]["eligible"], ["codex"])
        self.assertEqual(rows[self.first]["eligible"], ["claude"])

    def test_a_third_family_makes_the_head_valid(self):
        self.cross_verdicts()
        self.verdict("deepseek-r", "deepseek")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"claude-r", "codex-r", "deepseek-r"})


class DanglingReemissionKeepsItsAuthorTest(_CrossFixture):
    """(2) le reçu exact d'un objet forcé hors des refs reste la provenance."""

    def setUp(self):
        super().setUp()
        self.prep()
        self.receipt("commit:" + self.original, sha=self.original,
                     actor="claude-author", harness="claude")
        author_stamp = self.repo.git("log", "-1", "--format=%at", self.original)
        env = dict(
            self.repo.dry,
            GIT_AUTHOR_NAME="claude-author",
            GIT_AUTHOR_EMAIL="claude-author@ameesh.invalid",
            GIT_AUTHOR_DATE="%s +0000" % author_stamp,
            GIT_COMMITTER_NAME="codex-author",
            GIT_COMMITTER_EMAIL="codex-author@ameesh.invalid")
        # Même arbre et même parent : patch-id identique, mais l'objet
        # d'origine n'est plus atteignable par aucune ref. Aucun gel antérieur
        # ne le nomme : seul le registre de provenance le retrouve.
        self.repo.git("commit", "--amend", "-qm", "claude delta", env=env)
        self.frozen = self.repo.git("rev-parse", "HEAD")
        self.assertNotEqual(self.frozen, self.original)
        self.assertEqual(
            self.repo.git("branch", "-a", "--contains", self.original), "")
        self.freeze(self.frozen)

    def test_the_dangling_receipt_is_read_before_the_git_identity(self):
        self.cross_verdicts()
        out = self.gate()
        self.assertEqual(
            self.families(out),
            {self.frozen: ["claude"], self.first: ["codex"]}, out)

    def test_two_cross_reviewers_are_accepted(self):
        self.cross_verdicts()
        out = self.gate()
        self.assertFalse(out["ok"], out)     # une seule autre famille par delta
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"claude-r", "codex-r"}, out)
        rows = {row["sha"]: row for row in out["deltas"]}
        self.assertEqual(rows[self.frozen]["eligible"], ["codex"])
        self.assertEqual(rows[self.first]["eligible"], ["claude"])

    def test_a_third_family_makes_the_head_valid(self):
        self.cross_verdicts()
        self.verdict("deepseek-r", "deepseek")
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"claude-r", "codex-r", "deepseek-r"})


class CarriedFreezerFamilyStaysGlobalTest(_Fixture):
    """B (#52103) : la famille reportée de l'acteur du gel reste globale.

    L'acteur du gel claude est aussi l'auteur d'un gel antérieur dont le
    contenu survit à l'identique, sans commit à lui dans la plage courante.
    Sa famille reportée ne se lave pas en la rattachant aux seuls commits de
    repli : #2924 la garde globale. #10671 : elle forme son propre delta
    d'auteur, distinct des commits de la plage, et garde ses deux avis hors de
    sa famille.
    """

    def setUp(self):
        super().setUp()
        for name, harness in (("claude-author", "claude"),
                              ("codex-author", "codex"),
                              ("claude-r", "claude"),
                              ("codex-r", "codex"),
                              ("deepseek-r", "deepseek")):
            self.agent(name, harness)
        self.open_lot("codex-author")
        # Gel antérieur : un contenu claude qui survit à l'identique.
        self.repo.write(CRITICAL, "claude carried line\n")
        self.carried = self.repo.commit("claude carried", agent="claude-author")
        self.receipt("commit:" + self.carried, sha=self.carried,
                     actor="claude-author", harness="claude")
        self.prior = work.milestone(self.db, self.lot, "frozen",
                                    sha=self.carried, actor="claude-author",
                                    defer_designation=True)
        self.receipt("milestone:%d" % int(self.prior["id"]),
                     sha=self.carried, actor="claude-author", harness="claude")
        # Tête courante : un delta codex reçu, puis la reprise du contenu
        # claude, sans reçu, sous la signature de codex (#2924).
        self.repo.git("reset", "--hard", self.base)
        self.repo.write(CRITICAL, "codex delta line\n")
        self.codex = self.repo.commit("codex delta", agent="codex-author")
        self.receipt("commit:" + self.codex, sha=self.codex,
                     actor="codex-author", harness="codex")
        tree = self.repo.git("rev-parse", self.carried + "^{tree}")
        env = dict(self.repo.dry,
                   GIT_AUTHOR_NAME="codex-author",
                   GIT_AUTHOR_EMAIL="codex-author@ameesh.invalid",
                   GIT_COMMITTER_NAME="codex-author",
                   GIT_COMMITTER_EMAIL="codex-author@ameesh.invalid")
        self.frozen = self.repo.git("commit-tree", tree, "-p", self.codex,
                                    "-m", "codex: reprise identique", env=env)
        self.repo.git("reset", "--hard", self.frozen)
        # Le gel est signé par claude-author : l'acteur du gel est aussi
        # l'auteur reporté, sans commit à lui dans la plage courante.
        mark = work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                              actor="claude-author", defer_designation=True)
        self.receipt("milestone:%d" % int(mark["id"]), sha=self.frozen,
                     actor="claude-author", harness="claude")

    def families(self, out):
        return {row["sha"]: row["families"] for row in out["deltas"]}

    def test_the_carried_family_of_the_freezer_stays_global(self):
        self.verdict("claude-r", "claude")
        self.verdict("codex-r", "codex")
        self.verdict("deepseek-r", "deepseek")
        out = self.gate()
        self.assertIn("deltas", out, out)
        self.assertFalse(out["ok"], out)
        self.assertIn("deux familles impossibles : provenance #2924",
                      out["why"])
        rows = {row["sha"]: row for row in out["deltas"] if row["sha"]}
        # #10671 : la famille reportée claude reste ajoutée à chaque delta de
        # commit (son contenu y survit, provenance #2924) et forme en outre
        # son propre delta. Les deltas de commit claude+codex ne laissent que
        # deepseek éligible : deux avis y sont impossibles, la porte échoue
        # fermé.
        self.assertEqual(rows[self.codex]["families"], ["claude", "codex"],
                         out)
        self.assertEqual(rows[self.frozen]["families"], ["claude", "codex"],
                         out)
        self.assertEqual(rows[self.codex]["eligible"], ["deepseek"], out)
        self.assertEqual(rows[self.frozen]["eligible"], ["deepseek"], out)
        self.assertEqual(rows[self.codex]["missing"], 1)
        self.assertEqual(rows[self.codex].get("impossible_provenance"),
                         "deux familles impossibles : provenance #2924")
        carried = [row for row in out["deltas"] if row.get("carried")]
        self.assertEqual([row["families"] for row in carried], [["claude"]],
                         out)
        self.assertEqual(carried[0]["eligible"], ["codex", "deepseek"], out)
        self.assertTrue(carried[0]["covered"], out)
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"codex-r", "deepseek-r"}, out)
        rejected = {row["actor"]: row["reason"] for row in out["rejected"]}
        self.assertEqual(rejected.get("claude-r"), "author-family")
