# SPDX-License-Identifier: AGPL-3.0-only
"""#9758 — familles du delta, familles historiques de la référence.

Arbitrage mesh-design (#243142, 04/12) : sont exclues les familles des auteurs
du delta gelé (base..tête gelée, commits présents dans le contenu relu) et
celles des correcteurs dont le commit est dans ce delta ; un agent qui a écrit
sous plusieurs familles exclut celles qui sont prouvées sur ses commits du
delta (#3584).

Les avis B du gel (#50525 auditeur, #50526 cx2, #50543 cx2) bornent la
lecture :

* un report à contenu identique (squash, re-signature) ne lave pas une
  provenance : la famille reportée reste globale (#2924, #3518). Témoin
  négatif : un correctif codex écrasé sous la signature de l'auteur garde
  codex interdit ;
* la famille **historique de la référence** (trace du gel antérieur, tour)
  n'est pas une preuve de commit : quand le commit courant porte sa propre
  famille, elle ne s'y attache pas (témoin cx2). Elle reste le repli d'un
  auteur attribué par Git sans reçu, et le nom reste exclu ;
* la règle de #3584 s'applique **par acteur**, référence comprise : toutes
  les familles prouvées sur les commits du delta d'un acteur s'attachent à
  chacun de ses commits (avis cx2 #50543) ; seule la trace historique ne
  compte pas parmi ces preuves ;
* une famille dont le contenu est réellement réécrit (aucune ligne propre ne
  survit) n'est plus reportée : l'auteur n'exclut plus, son nom seul restait.
"""
from __future__ import annotations

import dataclasses
import os

from ameesh import review_deltas
from ameesh import review_deltas as rdl
from ameesh import review_provenance_exit as rpe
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
                         global_families=inputs.global_families,
                         provenance_exit=act.exit_applies(inputs))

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

    def test_the_carried_codex_family_stays_global_and_its_reviewer_excluded(self):
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        # le contenu du correctif codex survit : sa famille reste globale
        # (#2924), ajoutée au delta de commit claude et formant son propre
        # delta (#10671). Le delta de commit mixte claude+codex n'a plus que
        # deepseek d'éligible : deux avis y sont impossibles, la désignation
        # attend avec la raison explicite au lieu de désigner trois familles.
        self.assertIn("codex", inputs.global_families)
        self.assertNotIn("codex", inputs.commit_families[self.frozen])
        out = self.designation(inputs)
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertGreater(out["missing"], 0)
        self.assertIn(review_deltas.IMPOSSIBLE_PROVENANCE, out["why"])
        self.assertNotIn("cx-reviewer", self.reviewer_names(out))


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

    def test_the_freeze_designates_the_families_left_by_the_two_authors(self):
        # codex et deepseek ont écrit les deux commits du haut : chacun de ces
        # deltas n'a plus que claude pour le relire. #10062 : un delta à
        # plusieurs familles d'auteurs n'exige qu'un avis quand la politique
        # n'en laisse qu'une éligible ; le gel ne bloque plus sur un second
        # avis impossible. Le delta du bas, écrit sous deepseek seul, garde
        # deux avis : codex y reste recevable et complète claude. La règle de
        # #3584 reste appliquée : les deux familles prouvées ferment les
        # commits de multi.
        # #11677 : la borne #10062 ne vaut que sous la sortie tracée ; sans
        # elle, le gel refuse en le disant.
        with self.assertRaisesRegex(work.WorkError, "#11677"):
            self.freeze()
        rpe.record(self.cfg, self.db, self.lot, self.frozen,
                   reason="auteur codex + deepseek", target="next",
                   actor="human:smichea")
        _mark, out = self.freeze()
        self.assertEqual(out.get("state"), rd.DESIGNATED, out)
        families = [row["family"] for row in out["reviewers"]]
        self.assertEqual(sorted(families), ["claude", "codex"])
        self.assertNotIn("deepseek", families)


class HistoricalReferenceFamilyTest(_FamiliesFixture, PgTestCase):
    """La référence multi-famille : chaque commit porte toutes ses familles."""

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

    def test_the_reference_actor_unions_the_families_of_its_delta_commits(self):
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        # #9758 (avis cx2 #50543) : la règle de #3584 s'applique par acteur,
        # comme pour un tiers. Deux commits de la référence, reçus deepseek
        # puis codex : chacun porte les deux familles prouvées. La lecture
        # par commit laissait deepseek relire le commit codex du même auteur.
        self.assertEqual(inputs.commit_families[self.first_head],
                         {"deepseek", "codex"})
        self.assertEqual(inputs.commit_families[self.frozen],
                         {"deepseek", "codex"})
        self.assertEqual(inputs.global_families, set())
        out = self.designation(inputs)
        # Les deux deltas portent les deux familles prouvées : ni deepseek ni
        # codex ne peut les relire. #10062 : il ne reste que claude, et un
        # seul avis suffit par delta mixte ; la désignation aboutit au lieu
        # d'attendre un second avis impossible — #11677 : sous la sortie
        # tracée seulement ; sans elle, elle attend et dit pourquoi.
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertIn(rdl.SHORT_FAMILIES, out["why"])
        out = self.designation(dataclasses.replace(
            inputs, provenance_exit={"applies": True}))
        self.assertNotIn("ds-reviewer", self.reviewer_names(out))
        self.assertNotIn("cx-reviewer", self.reviewer_names(out))
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(self.reviewer_names(out), {"impl2"})


class HistoricalReferenceOnlyTest(_FamiliesFixture, PgTestCase):
    """La famille historique seule ne s'attache pas aux commits du delta."""

    def setUp(self):
        super().setUp()
        # Gel antérieur : la référence écrit sous deepseek.
        self.repo.write("src/ameesh/mail.py", "lot\nancienne ligne deepseek\n")
        self.old = self.repo.commit("author: deepseek", agent="author")
        self.receipts(commits=[self.old])
        self.turn("author", "deepseek", self.old)
        self.freeze_raw(self.old)
        # La cible avance au-delà de ce commit : il n'est plus dans le delta.
        self.repo.write("src/ameesh/mail.py", "lot\nancienne ligne deepseek\n"
                        "base suivante\n")
        self.base = self.repo.commit("base après gel")
        self.db.execute("UPDATE work_items SET branch_target = %s"
                        " WHERE id = %s", (self.base, self.lot))
        # Le même agent écrit la tête sous codex, avec un contenu
        # entièrement différent : le contenu deepseek ne survit pas (#2924).
        self.repo.write("src/ameesh/mail.py",
                        "contenu entièrement différent sous codex\n")
        self.frozen = self.repo.commit("author: codex", agent="author")
        self.receipts(actor="author", harness="codex", commits=[self.frozen])

    def test_the_historical_family_does_not_exclude(self):
        inputs = self.reread(self.frozen)
        self.assertIsInstance(inputs, act.Inputs, inputs)
        # Le commit de la plage prouve codex ; la trace historique deepseek
        # du gel antérieur ne s'y ajoute pas (avis cx2 #50526) et ne devient
        # pas globale.
        self.assertEqual(inputs.commit_families[self.frozen], {"codex"})
        self.assertEqual(inputs.global_families, set())
        out = self.designation(inputs)
        self.assertIn("ds-reviewer", self.reviewer_names(out))
