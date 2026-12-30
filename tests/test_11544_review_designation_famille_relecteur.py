# SPDX-License-Identifier: AGPL-3.0-only
"""#11544 — la famille d'un relecteur est celle que sa relecture exécutera.

Un agent payé au jeton (DeepSeek) non critique emprunte un forfait pour sa
session de lot (#11298) : `agent_registry.session_harness` porte alors le
harnais emprunté (claude) pendant que sa famille propre reste deepseek. Une
relecture n'emprunte jamais : son avis sera rendu sous le harnais propre, et
la porte le compte ainsi (reçu exact, #1465). La désignation doit lire la
même famille exécutée : compter l'emprunteur comme claude asseyait un siège
claude à un agent qui rendra un avis deepseek, famille de l'auteur (#11542).
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from ameesh import review_designation as rd
from ameesh import review_lot

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture
from .test_4779_reviewer_profile import agent_row

FAMILIES = ("claude", "codex", "deepseek")


class ReviewFamilyTest(unittest.TestCase):
    """La lecture de famille, sans base : emprunt de forfait, repli, doute."""

    def test_emprunteur_de_forfait_est_designe_dans_sa_famille_propre(self):
        borrower = agent_row("mty-amh-impl-04", harness="deepseek",
                            roles=("implementation",))
        borrower["session_harness"] = "claude"
        codex = agent_row("reviewer-codex", harness="codex",
                          roles=("implementation",))
        candidates = rd.candidates_from_registry(
            [borrower, codex], project="ameesh", families=FAMILIES)
        families = {c.name: c.family for c in candidates}
        self.assertEqual(families["mty-amh-impl-04"], "deepseek")
        self.assertEqual(families["reviewer-codex"], "codex")
        # Auteur deepseek, deux avis requis : l'emprunteur ne couvre pas un
        # siège claude ; il est de la famille de l'auteur, donc écarté. Seul
        # codex est assis, la désignation attend le second avis.
        out = rd.select(required=2,
                        authors=[{"name": "author", "family": "deepseek"}],
                        candidates=candidates, families=FAMILIES)
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual([r["name"] for r in out["reviewers"]], ["reviewer-codex"])
        self.assertEqual(out["missing"], 1)
        self.assertEqual(out["families"], ["codex"])

    def test_siege_deepseek_de_l_auteur_n_est_jamais_assis(self):
        # Témoin direct : avec pour seul candidat un agent deepseek (membre
        # réel de la famille de l'auteur), aucun siège n'est assis.
        deepseek = agent_row("reviewer-deepseek", harness="deepseek",
                             roles=("implementation",))
        candidates = rd.candidates_from_registry(
            [deepseek], project="ameesh", families=FAMILIES)
        out = rd.select(required=1,
                        authors=[{"name": "author", "family": "deepseek"}],
                        candidates=candidates, families=FAMILIES)
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual(out["reviewers"], [])
        self.assertEqual(out["missing"], 1)

    def test_un_repli_critique_garde_la_famille_de_la_session_executee(self):
        # #10240 : déclaré codex, exécuté en repli deepseek : sa famille est
        # deepseek, et un siège codex ne lui est pas assis.
        fallback = agent_row("reviewer-fallback", harness="codex",
                             roles=("implementation",))
        fallback["session_harness"] = "deepseek"
        self.assertEqual(rd.live_family(fallback, families=FAMILIES), "deepseek")
        # Un critique deepseek en repli claude (L242b) reste de la famille
        # exécutée claude, jamais de son harnais propre déclaré.
        critical = agent_row("reviewer-critical", harness="deepseek",
                             roles=("auditeur",))
        critical["session_harness"] = "claude"
        self.assertEqual(rd.live_family(critical, families=FAMILIES), "claude")

    def test_roles_illisibles_le_doute_garde_la_famille_vivante(self):
        unknown = agent_row("reviewer-unknown", harness="deepseek",
                            roles=None)
        unknown.pop("role", None)
        unknown["session_harness"] = "claude"
        self.assertEqual(rd.live_family(unknown, families=FAMILIES), "claude")


class PriseDeRelectureTest(unittest.TestCase):
    """#2377/#11544 : la prise d'un lot de relecture suit la même famille."""

    def test_un_emprunteur_de_forfait_ne_prend_pas_la_relecture_de_sa_famille(self):
        borrower = agent_row("x", harness="deepseek",
                             roles=("implementation",))
        borrower["session_harness"] = "codex"
        item = {"issue_ref": "review-after-merge:#1"}
        with mock.patch.object(review_lot, "_required_family", return_value="codex"), \
                mock.patch.object(review_lot, "compiled_families",
                                  return_value=FAMILIES):
            # Auteur deepseek -> relecture attendue codex. L'emprunteur de
            # session codex rendra un avis deepseek : il ne prend pas.
            self.assertFalse(review_lot.may_take(None, item, borrower))
        with mock.patch.object(review_lot, "_required_family", return_value="claude"), \
                mock.patch.object(review_lot, "compiled_families",
                                  return_value=FAMILIES):
            self.assertFalse(review_lot.may_take(None, item, borrower))
        with mock.patch.object(review_lot, "_required_family", return_value="deepseek"), \
                mock.patch.object(review_lot, "compiled_families",
                                  return_value=FAMILIES):
            self.assertTrue(review_lot.may_take(None, item, borrower))


class DesignationFamilleRelecteurTest(_ActivationFixture, PgTestCase):
    """Le gel réel : le cas #11542 ne doit plus asseoir l'emprunteur."""

    def test_le_gel_ne_compte_pas_l_emprunteur_de_forfait_dans_la_famille_empruntee(self):
        # r1 est un agent payé au jeton (deepseek) non critique dont la
        # session de lot est empruntée à claude (#11298) : le cas exact de
        # mty-amh-impl-04 au gel de #11542.
        self.db.execute(
            "UPDATE agent_registry SET harness = 'deepseek',"
            " session_id = 's-r1', session_origin = 's-r1',"
            " session_harness = 'claude' WHERE name = 'r1'")
        # Le dépôt du lot de test est sous `self.tmp` : s'y placer évite que
        # la résolution du commit gelé interroge le clone partiel du checkout.
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.repo.root)
        _, out = self.freeze()
        self.assertEqual(out["state"], rd.WAITING, out)
        self.assertEqual([r["name"] for r in out["reviewers"]], ["r2"], out)
        self.assertEqual([r["family"] for r in out["reviewers"]], ["codex"])
        self.assertEqual(out["missing"], 1)
        self.assertNotIn("r1",
                         [r["name"] for r in out["reviewers"]])
        # La marque enregistrée ne porte ni r1 ni de siège deepseek/claude
        # attribué à l'emprunteur.
        self.assertNotIn("r1", self.db.query(
            "SELECT reviewers FROM work_items WHERE id = %s",
            (self.lot,))[0]["reviewers"] or [])
