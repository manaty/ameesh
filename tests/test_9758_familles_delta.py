# SPDX-License-Identifier: AGPL-3.0-only
"""#9758 — familles du delta, familles historiques de la référence.

Arbitrage mesh-design (#243142, 04/12) : sont exclues les familles des auteurs
du delta gelé (base..tête gelée, commits présents dans le contenu relu) et
celles des correcteurs dont le commit est dans ce delta ; un agent qui a écrit
sous plusieurs familles exclut celles qui sont prouvées sur ses commits du
delta (#3584).

Les avis B du gel (#50525 auditeur, #50526 cx2) bornent la lecture :

* un report à contenu identique (squash, re-signature) ne lave pas une
  provenance : la famille reportée reste globale (#2924, #3518). Témoin
  négatif : un correctif codex écrasé sous la signature de l'auteur garde
  codex interdit ;
* la famille **historique de la référence** (trace du gel antérieur, tour)
  n'est pas une preuve de commit : quand le commit courant porte sa propre
  famille, elle ne s'y attache pas (témoin cx2). Elle reste le repli d'un
  auteur attribué par Git sans reçu, et le nom reste exclu ;
* une famille dont le contenu est réellement réécrit (aucune ligne propre ne
  survit) n'est plus reportée : l'auteur n'exclut plus, son nom seul restait.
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

    def freeze_raw(self, sha: str, actor: str = "author"):
        """Un gel de contexte, sans hook : la désignation est lue à part."""
        return work.milestone(self.db, self.lot, "frozen", sha=sha,
                              actor=actor, repo=self.repo.root,
                              defer_designation=True)

    def reread(self, sha: str):
        """La lecture d'un nouveau gel : l'id suit les jalons déjà écrits.

        Un id synthétique égal au gel antérieur le ferait passer pour la tête
        lue (`prior = id < head_id`) : le report #2924 ne serait pas lu et le
        témoin ne prouverait rien.
        """
        rows = work.milestones(self.db, self.lot) or []
        head_id = max([int(row.get("id") or 0) for row in rows] + [0]) + 1
        return act.prepare(self.cfg, self.db, self.lot,
                           freeze={"id": head_id, "sha": sha}, fetch=False)

    def designation(self, inputs):
        deltas = review_deltas.delta_families(
            list(inputs.commit_families), inputs.commit_families,
            inputs.global_families)
        return rd.select(required=2, authors=inputs.authors,
                         candidates=inputs.candidates, families=list(FAMILIES),
                         already=list(inputs.manual_seats),
                         fixers=inputs.correctors, deltas=deltas,
                         global_families=inputs.global_families)

    def reviewer_names(self, out):
        return {row["name"] for row in out["reviewers"]}


class RewrittenContentTest(_FamiliesFixture, PgTestCase):
    """Le contenu de l'ancien auteur est réellement réécrit : sa famille sort."""

    def setUp(self):
        super().setUp()
        self.repo.write("src/ameesh/mail.py", "lot\nancienne ligne deepseek\n")
        self.first_head = self.repo.commit("author: ancienne tête", agent="author")
        self.receipts(commits=[self.first_head])
        self.freeze_raw(self.first_head)
        # La tête finale ne garde aucune ligne propre de l'ancien auteur.
        self.repo.write("src/ameesh/mail.py", "contenu entièrement différent\n")
        self.frozen = self.repo.commit("impl2: réécriture", agent="impl2")
        self.receipts(actor="impl2", harness="claude", commits=[self.frozen])

    def test_the_rewritten_author_family_does_not_exclude(self):
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        self.assertEqual(inputs.global_families, set())
        self.assertEqual(inputs.commit_families[self.frozen], {"claude"})
        out = self.designation(inputs)
        self.assertIn("ds-reviewer", self.reviewer_names(out))
        self.assertNotIn("author", self.reviewer_names(out))


class IdenticalRewriteTest(_FamiliesFixture, PgTestCase):
    """Un squash à contenu identique ne lave pas la famille du correcteur."""

    def setUp(self):
        super().setUp()
        self.repo.write("src/ameesh/mail.py", "lot\nauteur deepseek\n")
        self.first_head = self.repo.commit("author: tête gelée", agent="author")
        self.receipts(commits=[self.first_head])
        # cx-reviewer est le relecteur désigné : son commit est une
        # correction de premier tour, pas un auteur ordinaire de la tête.
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['cx-reviewer']"
                        " WHERE id = %s", (self.lot,))
        self.repo.write("src/ameesh/mail.py",
                        "lot\nauteur deepseek\ncorrectif codex\n")
        self.fix = self.repo.commit("cx-reviewer: correctif", agent="cx-reviewer")
        self.receipts(actor="cx-reviewer", harness="codex", commits=[self.fix])
        self.freeze_raw(self.fix)
        # Même arbre, signé claude : aucune ligne ne change.
        tree = self.repo.git("rev-parse", self.fix + "^{tree}")
        self.frozen = self.commit_as("impl2", "impl2: contenu repris",
                                     tree=tree, parent=self.base)
        self.receipts(actor="impl2", harness="claude", commits=[self.frozen])

    def test_the_carried_codex_family_stays_forbidden(self):
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        # le contenu du correctif codex survit : sa famille reste globale, donc
        # interdite à tous les deltas, et aucun relecteur codex n'est désigné.
        self.assertIn("codex", inputs.global_families)
        self.assertNotIn("codex", inputs.commit_families[self.frozen])
        out = self.designation(inputs)
        self.assertNotIn("cx-reviewer", self.reviewer_names(out))
        self.assertNotIn("codex",
                         {row["family"] for row in out["reviewers"]})


class CorrectorInDeltaTest(_FamiliesFixture, PgTestCase):
    """Un correcteur dont le commit est dans le delta garde sa famille exclue."""

    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE work_items SET reviewers = ARRAY['r2']"
                        " WHERE id = %s", (self.lot,))
        self.repo.write("src/ameesh/mail.py", "lot\nr2 correction\n")
        self.correction = self.repo.commit("r2: correctif", agent="r2")
        self.receipts(actor="r2", harness="codex", commits=[self.correction])
        self.frozen = self.correction

    def test_the_corrector_commit_keeps_its_family_in_its_delta(self):
        mark, out = self.freeze()
        self.assertEqual(out.get("state"), rd.DESIGNATED, out)
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        self.assertEqual(inputs.commit_families[self.correction], {"codex"})
        deltas = review_deltas.delta_families(
            list(inputs.commit_families), inputs.commit_families,
            inputs.global_families)
        index = list(inputs.commit_families).index(self.correction)
        eligible = review_deltas.eligible_families(
            deltas[index], [row["family"] for row in out["reviewers"]])
        self.assertEqual(eligible, ["claude", "deepseek"])
        self.assertNotIn("r2", self.reviewer_names(out))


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


class HistoricalReferenceFamilyTest(_FamiliesFixture, PgTestCase):
    """La famille historique de la référence ne s'attache pas au commit courant."""

    def setUp(self):
        super().setUp()
        self.repo.write("src/ameesh/mail.py", "lot\nauteur deepseek\n")
        self.first_head = self.repo.commit("author: deepseek", agent="author")
        self.receipts(commits=[self.first_head])
        self.turn("author", "deepseek", self.first_head)
        self.freeze_raw(self.first_head)
        # Le même agent écrit la nouvelle tête sous une autre famille.
        self.repo.write("src/ameesh/mail.py",
                        "lot\nauteur deepseek\nauteur codex\n")
        self.frozen = self.repo.commit("author: codex", agent="author")
        self.receipts(actor="author", harness="codex", commits=[self.frozen])

    def test_the_historical_family_is_not_attached_to_the_delta_commit(self):
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        # #9758 (avis cx2/auditeur) : deux commits de la référence, l'un reçu
        # deepseek, l'autre reçu codex, avec la trace historique deepseek. La
        # soustraction par valeur retirait deepseek du commit qui le porte.
        self.assertEqual(inputs.commit_families[self.first_head], {"deepseek"})
        self.assertEqual(inputs.commit_families[self.frozen], {"codex"})
        deltas = review_deltas.delta_families(
            list(inputs.commit_families), inputs.commit_families,
            inputs.global_families)
        index = list(inputs.commit_families).index(self.first_head)
        self.assertNotIn(
            "deepseek",
            review_deltas.eligible_families(deltas[index], list(FAMILIES)))
        self.assertEqual(inputs.global_families, set())
        out = self.designation(inputs)
        self.assertIn("ds-reviewer", self.reviewer_names(out))
