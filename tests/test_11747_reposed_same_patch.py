# SPDX-License-Identifier: AGPL-3.0-only
"""#11747 — un commit reposé sans changement garde la provenance de l'original.

Constat #11725 nexlink (gel #61436) : claude2 écrit un commit sans reçu
(famille prouvée par le journal des tours) ; codex3 le repose à l'identique
(committer codex3, auteur Git et date d'auteur conservés) et gèle ; claude2 le
repose à son tour et gèle. La lecture du gel antérieur de codex3 attribuait la
copie à codex3 **et** à claude2, et le report #2924 ajoutait codex à tous les
deltas : « deux familles impossibles ».

Témoins, sur une vraie plage gelée et une vraie lecture de provenance :

(1) le cas #11725 rejoué : le delta reste claude seul, codex et deepseek le
    couvrent et la tête est valide ;
(2) un cherry-pick à l'identique par une autre famille, gelé tel quel : les
    familles sont inchangées (claude seul) ;
(3) un rebase avec conflit résolu (une ligne changée) : le patch diffère, la
    famille du résolveur s'ajoute (règle #3805 inchangée).
"""
from __future__ import annotations

import time

from ameesh import work

from .test_7745_delta_gate import CRITICAL, _Fixture

T0 = int(time.time()) - 6000


class _RepostFixture(_Fixture):
    """Un commit claude sans reçu, puis ses copies par d'autres committers."""

    def setUp(self):
        super().setUp()
        for name, harness in (("claude-author", "claude"),
                              ("codex-author", "codex"),
                              ("claude-r", "claude"), ("codex-r", "codex"),
                              ("deepseek-r", "deepseek")):
            self.agent(name, harness)
        self.repo.write(CRITICAL, "claude content\n")
        self.original = self.copy(self.tree(), "claude-author", T0)
        self.repo.git("reset", "-q", "--hard", self.original)
        self.open_lot("claude-author")
        self.turn("claude-author", "claude", T0)
        self.prior = self.freeze(self.original, "claude-author", "claude")

    def tree(self):
        self.repo.git("add", "-A")
        return self.repo.git("write-tree")

    def copy(self, tree, committer, when):
        """Un commit sur la base, auteur claude-author daté T0."""
        env = dict(self.repo.dry,
                   GIT_AUTHOR_NAME="claude-author",
                   GIT_AUTHOR_EMAIL="claude-author@ameesh.invalid",
                   GIT_AUTHOR_DATE="%d +0000" % T0,
                   GIT_COMMITTER_NAME=committer,
                   GIT_COMMITTER_EMAIL="%s@ameesh.invalid" % committer,
                   GIT_COMMITTER_DATE="%d +0000" % when)
        return self.repo.git("commit-tree", tree, "-p", self.base,
                             "-m", "claude delta", env=env)

    def turn(self, agent, harness, when):
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES (%s, %s, 's', to_timestamp(%s))",
            (agent, harness, when + 60))

    def freeze(self, sha, actor, harness):
        mark = work.milestone(self.db, self.lot, "frozen", sha=sha,
                              actor=actor, defer_designation=True)
        self.receipt("milestone:%d" % int(mark["id"]), sha=sha,
                     actor=actor, harness=harness)
        self.frozen = sha
        return mark

    def repost(self, committer, harness, when, tree=None):
        # Comme #11725 : le lot est réattribué à celui qui repose et gèle.
        work.assign(self.db, self.lot, committer, actor="orchestrateur")
        sha = self.copy(tree or self.tree(), committer, when)
        self.repo.git("reset", "-q", "--hard", sha)
        self.turn(committer, harness, when)
        self.freeze(sha, committer, harness)
        return sha

    def verdicts(self):
        self.verdict("codex-r", "codex")
        self.verdict("deepseek-r", "deepseek")

    def families(self, out):
        self.assertIn("deltas", out, out)
        return {row["sha"]: row["families"] for row in out["deltas"]}


class Case11725ReplayTest(_RepostFixture):
    """(1) codex repose, puis claude repose : codex n'est pas auteur."""

    def setUp(self):
        super().setUp()
        self.by_codex = self.repost("codex-author", "codex", T0 + 1000)
        self.head = self.repost("claude-author", "claude", T0 + 2000)
        self.assertEqual(len({self.original, self.by_codex, self.head}), 3)

    def test_the_delta_stays_claude_only(self):
        self.verdicts()
        out = self.gate()
        self.assertEqual(self.families(out), {self.head: ["claude"]}, out)
        self.assertNotIn("deux familles impossibles", out.get("why") or "")

    def test_codex_and_deepseek_make_the_head_valid(self):
        self.verdicts()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual({row["actor"] for row in out["accepted"]},
                         {"codex-r", "deepseek-r"}, out)


class IdenticalCherryPickTest(_RepostFixture):
    """(2) la copie identique d'une autre famille ne change pas les familles."""

    def setUp(self):
        super().setUp()
        self.head = self.repost("codex-author", "codex", T0 + 1000)

    def test_the_families_are_unchanged(self):
        self.verdicts()
        out = self.gate()
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.families(out), {self.head: ["claude"]}, out)


class ResolvedConflictTest(_RepostFixture):
    """(3) une ligne changée au repos : le résolveur est auteur (#3805)."""

    def setUp(self):
        super().setUp()
        self.repo.write(CRITICAL, "claude content, conflict resolved\n")
        self.head = self.repost("codex-author", "codex", T0 + 1000)

    def test_the_resolver_family_is_added(self):
        self.verdicts()
        out = self.gate()
        self.assertFalse(out["ok"], out)
        self.assertEqual(self.families(out),
                         {self.head: ["claude", "codex"]}, out)
