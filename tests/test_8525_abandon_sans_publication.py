# SPDX-License-Identifier: AGPL-3.0-only
"""#8525 : un retrait sans aucune publication est « rien composé ».

Le 29/11 (h-20261129-04), première composition (#8523, base « - ») : le seul
lot (#8511) est sorti rouge aux contrats et a été retiré avant toute poussée
(projet ameesh en ``publish: contracts-first``). ``paquet-auto`` a imprimé
« aucune unité après recomposition » et ``after_compose`` a refusé l'abandon
(#6561) : la branche était pourtant absente (``git ls-remote`` rc 2), aucune
tête n'avait été publiée. Le porteur est resté ouvert et a retenu le paquet
suivant.

Témoins : ``head == base == ""`` (lecture réussie, branche absente) permet la
clôture « rien composé », retrait compris ; une base non vide, une tête
différente ou une lecture impossible (``None``) gardent le refus de #6561.
"""
from __future__ import annotations

import unittest
from unittest import mock

from tests.test_3845_paquet_horaire import Base as TickBase
from tests.test_6561_recomposition_publiee import (
    HEAD2, NOW, REF, WITHDRAWN, Horaire, carrier, ph)


class PremierPaquetTest(TickBase):
    def test_retrait_du_seul_lot_aux_contrats_clot_le_porteur(self):
        """Le cas de #8523 : le tic compose, les contrats retirent tout."""
        self.shell.auto_out = WITHDRAWN
        self.shell.items[4000] = carrier()
        out = ph.tick(self.ctx)
        self.assertIn("rien composé", out)
        self.assertTrue(self.shell.ran("work", "close", "4000", "--abandoned"))
        self.assertEqual(self.shell.ran("ci", "run"), [])
        self.assertEqual(self.shell.ran("ci", "cancel"), [])


class SansPublicationTest(Horaire):
    def first(self) -> dict:
        """Une première composition : aucune tête de départ (base « »)."""
        item = carrier(created=NOW - 3600, sha=None)
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        return item

    def test_retrait_sans_publication_clot_rien_compose(self):
        item = self.first()
        self.shell.auto_out = WITHDRAWN
        got = ph.pilot_recompose(self.ctx, 4000, [], [])
        self.assertIn("rien composé", got)
        self.assertNotIn("abandon refusé", got)
        self.assertTrue(self.shell.ran("work", "close", "4000", "--abandoned"))
        self.assertEqual(self.shell.ran("ci", "cancel"), [])
        self.assertFalse(any(note.startswith(ph.MARK_PUBLISHED)
                             for note in ph.marks(item)))
        self.assertEqual(self.shell.mails[-1][0], "mesh-design")
        self.assertIn("rien composé", self.shell.mails[-1][1])

    def test_retrait_sans_publication_lecture_impossible_refuse(self):
        item = self.first()
        self.shell.auto_out = WITHDRAWN
        with mock.patch.object(ph, "remote_branch_head", return_value=None):
            got = ph.pilot_recompose(self.ctx, 4000, [], [])
        self.assertIn("abandon refusé", got)
        self.assertEqual(self.gestures(), [])
        self.assertTrue(any(note.startswith(ph.MARK_PUBLISHED)
                            for note in ph.marks(item)))

    def test_retrait_sans_publication_avec_tete_publiee_refuse(self):
        self.first()
        self.shell.heads[REF] = HEAD2
        self.shell.auto_out = WITHDRAWN
        got = ph.pilot_recompose(self.ctx, 4000, [], [])
        self.assertIn("abandon refusé", got)
        self.assertEqual(self.gestures(), [])

    def test_retrait_avec_base_publiee_et_branche_absente_refuse(self):
        item = self.item()  # base = HEAD (gel d'une composition precedente)
        self.shell.auto_out = WITHDRAWN
        got = ph.pilot_recompose(self.ctx, 4000, [], [])
        self.assertIn("abandon refusé", got)
        self.assertEqual(self.gestures(), [])
        self.assertTrue(any(note.startswith(ph.MARK_PUBLISHED)
                            for note in ph.marks(item)))


if __name__ == "__main__":
    unittest.main()
