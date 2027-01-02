# SPDX-License-Identifier: AGPL-3.0-only
"""#11828 — un gel à diff vide (base == tête) ne désigne pas de relecteurs.

Cas #11799, gel #61764 : base et tête identiques (`c6074b73b82e`), diff vide,
aucune branche, pourtant deux relecteurs désignés par le plancher de production
(ils ont bloqué faute de contenu). Un gel dont la base égale la tête est refusé
avec un motif clair ; pour un lot de production ou de livraison, le motif
renvoie vers la preuve de livraison (`ameesh work close --delivered`). Une
désignation rejouée sur un gel déjà écrit (gel distant `unverified`) conclut
NONE avec la même route, sans relecteur ni courrier.
"""
from __future__ import annotations

from unittest import mock

from ameesh import review_designation as rd
from ameesh import review_designation_activation as act
from ameesh import review_floor, storage, work

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture


class EmptyDiffFreezeTest(_ActivationFixture, PgTestCase):
    def test_freeze_base_equal_head_refused_with_delivery_route(self):
        # Le dépôt lisible refuse le gel : base == tête (aucun commit propre),
        # le motif nomme le diff vide et renvoie vers la preuve de livraison.
        with self.assertRaises(work.WorkError) as caught:
            work.milestone(self.db, self.lot, "frozen", sha=self.base,
                           actor="author", repo=self.repo.root,
                           on_frozen=lambda *args: {})
        text = str(caught.exception)
        self.assertIn("already-in-target", text)
        self.assertIn("empty-diff", text)
        self.assertIn("base == head", text)
        self.assertIn("--delivered", text)
        self.assertIn("work close %d" % self.lot, text)
        self.assertFalse([mark for mark in work.milestones(self.db, self.lot)
                          if mark["kind"] == "frozen"])

    def test_unverified_empty_freeze_designation_routes_to_delivery(self):
        # Reproduction du cas #11799 : le gel distant est déjà écrit
        # `unverified` (aucun dépôt de l'auteur lisible au gel), puis la
        # désignation lit un dépôt et trouve base == tête. Même avec un
        # plancher de production signé, aucun relecteur n'est désigné.
        storage.of(self.db).work.add_milestone(
            self.lot, "frozen", sha=self.base, actor="author", verdict=None,
            note="%s no repository of the author is readable from this host"
                 % work.FREEZE_UNVERIFIED_MARK)
        with mock.patch.object(review_floor, "production_decision_floor",
                               return_value="decision #7"):
            out = act.designate(self.cfg, self.db, self.lot)
        self.assertEqual(out["state"], rd.NONE, out)
        self.assertEqual(out["required"], 0, out)
        self.assertEqual(out["reviewers"], [], out)
        self.assertIn("empty-diff", out["why"])
        self.assertIn("base == head", out["why"])
        self.assertIn("--delivered", out["why"])
        self.assertIn("work close %d" % self.lot, out["why"])
        item = work.get(self.db, self.lot)
        self.assertFalse([name for name in (item.get("reviewers") or [])
                          if str(name or "").strip() not in ("", "-none")])
        self.assertEqual(self.mailbox(), [])
        notes = self.notes(act.NONE_PREFIX)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("empty-diff", notes[0])
        # Un rejeu ne compose personne et ne double pas la note.
        with mock.patch.object(review_floor, "production_decision_floor",
                               return_value="decision #7"):
            replay = act.designate(self.cfg, self.db, self.lot)
        self.assertEqual(replay["state"], rd.NONE, replay)
        self.assertEqual(replay["reviewers"], [], replay)
        self.assertEqual(self.notes(act.NONE_PREFIX), notes)
        self.assertEqual(self.mailbox(), [])

    def test_non_empty_diff_with_production_floor_is_unchanged(self):
        # Un diff non vide garde la désignation de production (deux familles).
        with mock.patch.object(review_floor, "production_decision_floor",
                               return_value="decision #7"):
            _, out = self.freeze()
        self.assertEqual(out["state"], rd.DESIGNATED, out)
        self.assertEqual(out["required"], 2, out)
        self.assertEqual(len({seat["family"] for seat in out["reviewers"]}), 2,
                         out)
