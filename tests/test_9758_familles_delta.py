# SPDX-License-Identifier: AGPL-3.0-only
"""#9758 — les familles exclues viennent des auteurs du delta gelé.

Arbitrage mesh-design (#243142, 04/12) : sont exclues les familles des auteurs
du delta gelé (base..tête gelée, commits présents dans le contenu relu) et
celles des correcteurs dont le commit est dans ce delta. Un auteur — ou un gel
abandonné — dont aucun commit ne reste dans le delta n'exclut **rien**. Un
agent qui a écrit sous plusieurs familles exclut toutes celles qui sont
prouvées sur ses commits du delta (#3584), pas celles de tout son historique.

Reproduction #9737 : le re-gel d'une tête rebasée où le commit d'un auteur
antérieur (deepseek) a disparu laissait sa famille globale, interdite pour
tous les deltas. La tête n'avait plus que deux familles éligibles et le gel
était refusé (« impasse des familles »). Le commit n'est plus dans le delta :
sa famille redevient éligible, seul son nom reste exclu.

Témoins :

(1) #9737 : auteur deepseek reporté sans commit dans le delta final ->
    deepseek admise comme relectrice, le gel passe ;
(2) un correcteur dont le commit **est** dans le delta garde sa famille
    interdite pour ce delta ;
(3) un auteur multi-famille, prouvé sur ses commits du delta, interdit
    chacune de ces familles (et pas celles de son historique) ;
(4) une famille portée seulement par un commit antérieur réécrit n'interdit
    rien.
"""
from __future__ import annotations

import os

from ameesh import review_deltas
from ameesh import review_designation as rd
from ameesh import review_designation_activation as act
from ameesh import work

from .support import PgTestCase
from .test_2447_review_designation_activation import (
    _ActivationFixture, register_agent)

FAMILIES = ("claude", "codex", "deepseek")


class _FamiliesFixture(_ActivationFixture):
    """Le fixture d'activation, plus des relecteurs des trois familles."""

    def setUp(self):
        super().setUp()
        for name, harness in (("impl2", "claude"), ("cx-reviewer", "codex"),
                              ("ds-reviewer", "deepseek")):
            register_agent(self.db, name, harness=harness, host=self.cfg.host,
                           cwd=self.repo.root, status="idle")
            self.db.execute("UPDATE agent_registry SET team = 'ameesh'"
                            " WHERE name = %s", (name,))

    def commit_as(self, agent: str, message: str, *, tree: str = "",
                  parent: str = "") -> str:
        """Un commit signé par `agent` (et son reçu exact s'il en faut un)."""
        address = "%s@ameesh.invalid" % agent
        env = dict(self.repo.dry, GIT_AUTHOR_NAME=agent,
                   GIT_AUTHOR_EMAIL=address, GIT_COMMITTER_NAME=agent,
                   GIT_COMMITTER_EMAIL=address)
        if tree:
            args = ["commit-tree", tree, "-p", parent, "-m", message]
            sha = self.repo.git(*args, env=env)
        else:
            sha = self.repo.commit(message, agent=agent)
        self.repo.git("reset", "--hard", sha)
        return sha

    def reread(self, freeze=None):
        return act.prepare(self.cfg, self.db, self.lot,
                           freeze=freeze, fetch=False)

    def freeze(self, *, cfg=None, hook=None):
        """Le gel du fixture, en nommant le dépôt de la tête.

        Le clone de l'agent est partiel (`blob:none`) : sans le dépôt exact,
        la preuve du jalon résout le SHA dans le répertoire courant et le
        clone partiel tente une récupération distante (le témoin se bloque).
        """
        threads: list = []
        outcome: dict = {}
        hook = hook if hook is not None else act.hook(cfg or self.cfg, outcome)
        row = work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                             actor="author", repo=self.repo.root,
                             on_frozen=hook, after_commit=threads)
        for record in threads:
            record(self.db.cfg, self.db)
        return row, outcome

    def deltas_of(self, inputs):
        return review_deltas.delta_families(
            list(inputs.commit_families), inputs.commit_families,
            inputs.global_families)

    def reviewer_families(self, out):
        return [row["family"] for row in out["reviewers"]]


class RewrittenAuthorFamilyTest(_FamiliesFixture, PgTestCase):
    """#9737 : un auteur antérieur réécrit n'interdit plus sa famille."""

    def setUp(self):
        super().setUp()
        self.repo.write("src/ameesh/mail.py", "lot\nif not admitted:\n"
                        "    return deferred  # auteur deepseek\n")
        self.first_head = self.repo.commit("author: première tête", agent="author")
        self.receipts(commits=[self.first_head])
        self.frozen = self.first_head
        self.first_freeze, first_out = self.freeze()
        self.assertEqual(first_out.get("state"), rd.DESIGNATED, first_out)
        # La tête finale réécrit le contenu sur une nouvelle signature claude :
        # le commit deepseek n'est pas dans le delta, son contenu subsiste.
        tree = self.repo.git("rev-parse", self.first_head + "^{tree}")
        self.frozen = self.commit_as("impl2", "impl2: contenu repris",
                                     tree=tree, parent=self.base)
        self.receipts(actor="impl2", harness="claude", commits=[self.frozen])
        self.rewritten = self.first_head

    def test_the_rewritten_author_family_is_not_global(self):
        mark, out = self.freeze()
        self.assertEqual(out.get("state"), rd.DESIGNATED, out)
        self.assertIn(mark["id"], [row["id"] for row in
                                   work.milestones(self.db, self.lot)])
        inputs = self.reread()
        self.assertIsInstance(inputs, act.Inputs, inputs)
        # l'auteur reste connu par son nom (il ne relit pas son propre travail)
        self.assertIn("author", {row["name"] for row in inputs.authors})
        self.assertEqual(inputs.global_families, set())
        self.assertEqual(inputs.commit_families[self.frozen], {"claude"})
        # sa famille reste lue sur son nom ; elle n'interdit que son nom
        self.assertEqual({row["family"] for row in inputs.authors
                          if row["name"] == "author"}, {"deepseek"})

    def test_a_deepseek_reviewer_is_designated(self):
        _mark, out = self.freeze()
        self.assertEqual(out.get("state"), rd.DESIGNATED, out)
        self.assertEqual(set(self.reviewer_families(out)),
                         {"codex", "deepseek"})
        self.assertIn("ds-reviewer",
                      {row["name"] for row in out["reviewers"]})
        self.assertNotIn("author", {row["name"] for row in out["reviewers"]})


class CorrectorInDeltaTest(_FamiliesFixture, PgTestCase):
    """Un correcteur dont le commit est dans le delta garde sa famille exclue."""

    def setUp(self):
        super().setUp()
        # r2 est désigné relecteur : son commit est une correction de la tête.
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['r2']"
                        " WHERE id = %s", (self.lot,))
        self.repo.write("src/ameesh/mail.py", "lot\nr2 correction\n")
        self.correction = self.repo.commit("r2: correctif", agent="r2")
        self.receipts(actor="r2", harness="codex", commits=[self.correction])
        self.frozen = self.correction

    def test_the_corrector_commit_keeps_its_family_in_its_delta(self):
        _mark, out = self.freeze()
        self.assertEqual(out.get("state"), rd.DESIGNATED, out)
        inputs = self.reread()
        self.assertIsInstance(inputs, act.Inputs, inputs)
        self.assertEqual(inputs.commit_families[self.correction], {"codex"})
        deltas = self.deltas_of(inputs)
        index = list(inputs.commit_families).index(self.correction)
        eligible = review_deltas.eligible_families(
            deltas[index], self.reviewer_families(out))
        self.assertEqual(eligible, ["claude", "deepseek"])
        self.assertNotIn("r2", {row["name"] for row in out["reviewers"]})


class MultiFamilyAuthorDeltaTest(_FamiliesFixture, PgTestCase):
    """Les familles d'un auteur sont celles prouvées sur ses commits du delta."""

    def setUp(self):
        super().setUp()
        self.repo.write("src/ameesh/mail.py", "lot\nmulti codex\n")
        self.m_codex = self.repo.commit("multi: sous codex", agent="multi")
        self.receipts(actor="multi", harness="codex", commits=[self.m_codex])
        self.repo.write("src/ameesh/mail.py",
                        "lot\nmulti codex\nmulti deepseek\n")
        self.m_deepseek = self.repo.commit("multi: sous deepseek", agent="multi")
        self.receipts(actor="multi", harness="deepseek",
                      commits=[self.m_deepseek])
        self.frozen = self.m_deepseek

    def test_both_proven_families_are_attached_to_its_commits(self):
        inputs = act.prepare(self.cfg, self.db, self.lot,
                             freeze={"id": 1, "sha": self.frozen}, fetch=False)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        self.assertEqual(inputs.commit_families[self.m_codex],
                         {"codex", "deepseek"})
        self.assertEqual(inputs.commit_families[self.m_deepseek],
                         {"codex", "deepseek"})
        self.assertEqual(inputs.global_families, set())

    def test_the_freeze_refuses_a_head_its_two_families_leave_unreviewable(self):
        # codex et deepseek ont écrit ces commits : chaque delta n'a plus que
        # claude pour le relire, et il en faut deux. La règle de #3584 est
        # appliquée : les deux familles prouvées ferment leurs commits.
        with self.assertRaises(work.WorkError) as caught:
            self.freeze()
        text = str(caught.exception)
        self.assertIn("freeze refused (author-families)", text)
        self.assertIn("multi (codex, deepseek)", text)
        self.assertIn("forbidden for every delta: deepseek", text)


class HistoricalFamilyOnlyTest(_FamiliesFixture, PgTestCase):
    """Une famille d'un gel antérieur, réécrite, n'interdit plus rien."""

    def setUp(self):
        super().setUp()
        # Gel antérieur : multi écrit sous deepseek.
        self.repo.write("src/ameesh/mail.py", "lot\nmulti ancien deepseek\n")
        self.old = self.repo.commit("multi: ancien deepseek", agent="multi")
        self.receipts(actor="multi", harness="deepseek", commits=[self.old])
        self.frozen = self.old
        self.freeze()
        # Tête finale : le contenu est repris sous la signature codex de multi,
        # le commit deepseek n'est plus dans le delta.
        tree = self.repo.git("rev-parse", self.old + "^{tree}")
        self.frozen = self.commit_as("multi", "multi: contenu repris",
                                     tree=tree, parent=self.base)
        self.receipts(actor="multi", harness="codex", commits=[self.frozen])

    def test_the_historical_family_is_not_attached_to_the_delta_commit(self):
        mark, out = self.freeze()
        self.assertEqual(out.get("state"), rd.DESIGNATED, out)
        inputs = self.reread()
        self.assertIsInstance(inputs, act.Inputs, inputs)
        self.assertEqual(inputs.commit_families[self.frozen], {"codex"})
        self.assertEqual(inputs.global_families, set())
        deltas = self.deltas_of(inputs)
        index = list(inputs.commit_families).index(self.frozen)
        self.assertEqual(
            review_deltas.eligible_families(
                deltas[index], ["claude", "codex", "deepseek"]),
            ["claude", "deepseek"])
