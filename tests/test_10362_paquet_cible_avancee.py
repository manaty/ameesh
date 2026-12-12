# SPDX-License-Identifier: AGPL-3.0-only
"""#10362 : un désarmement « target advanced » recompose de lui-même.

Constat h-20261212-07 (#10358) : la cible avance entre la composition et la
demande de ci-full ; l'auto-merge se désarme, le job « gel » refuse la CI, et
le porteur reste à l'arrêt jusqu'au geste du pilote. Le tic recompose
désormais les mêmes unités sur la nouvelle tête (§12), une fois par tête
désarmée ; un conflit réveille le pilote. Les atterrissages de coupure seuls
ne désarment pas (`packet_automerge._target_tested`, #173) : rien n'est relancé.
"""
from __future__ import annotations

import unittest

from tests.test_3845_paquet_horaire import HEAD, HEAD2, Base, carrier, ph

DISARM = ("auto-merge disarmed repo=manaty/ameesh pr=7460 sha=%s base=main target "
          "advanced since composition 403dc7c61420 → e24bdb7af85a — the target "
          "advanced since composition; the packet must be updated and its CI "
          "relaunched: `ameesh ci run 4000 --full` re-arms on the new head" % HEAD)


class TargetAdvancedTest(Base):
    def open_carrier(self, *notes):
        item = carrier(notes=(ph.MARK_CI + HEAD,) + notes)
        self.shell.items[4000] = item
        self.shell.lists["qa"] = [item]
        return item

    def autos(self):
        return [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)]

    def test_cible_avancee_sans_conflit_recompose_et_redemande_la_ci(self):
        self.open_carrier(DISARM)
        self.shell.recomposed_head = HEAD2
        self.shell.auto_out = "manifeste reviews/x.md : tête %s\n" % HEAD2
        ph.tick(self.ctx)
        autos = self.autos()
        self.assertEqual(len(autos), 1)
        self.assertIn("--keep-composition", autos[0])
        self.assertIn("--force", autos[0])
        marks = ph.marks(self.shell.items[4000])
        self.assertTrue(any(m.startswith(ph.MARK_ATTEMPT + "recomposition")
                            and "run=%s" % ph.TARGET_RUN in m for m in marks), marks)
        ci = self.shell.ran("ci", "run", "4000", "--full")
        self.assertTrue(ci, "ci-full non redemandée")
        self.assertEqual(ci[-1][ci[-1].index("--sha") + 1], HEAD2)
        self.assertFalse([m for _to, m in self.shell.mails
                          if "conflit" in str(m)])

    def test_une_seule_recomposition_par_tete_desarmee(self):
        self.open_carrier(
            DISARM,
            "paquet-horaire: tentative recomposition n=1 base=%s par=hote:1 "
            "run=%s sans=" % (HEAD, ph.TARGET_RUN))
        self.assertFalse(ph.target_disarmed(self.shell.items[4000], HEAD))

    def test_conflit_reveille_le_pilote(self):
        self.open_carrier(DISARM)
        self.shell.recomposed_head = HEAD2
        self.shell.auto_out = ("écarté #3807 : conflit, coupure suivante\n"
                               "manifeste reviews/x.md : tête %s\n" % HEAD2)
        ph.tick(self.ctx)
        mails = [(to, m) for to, m in self.shell.mails if "conflit" in str(m)]
        self.assertTrue(mails, self.shell.mails)
        self.assertEqual(mails[-1][0], "mesh-design")
        self.assertIn("#3807", mails[-1][1])
        self.assertIn("ameesh ci run 4000 --full", mails[-1][1])

    def test_sans_desarmement_cible_rien_n_est_recompose(self):
        # Les atterrissages de coupure seuls ne désarment pas ; un autre
        # désarmement (tête poussée) ne demande pas cette recomposition.
        other = DISARM.replace("target advanced since composition 403dc7c61420 "
                               "→ e24bdb7af85a — the target advanced since "
                               "composition; the packet must be updated and its "
                               "CI relaunched", "head=%s — the PR changed" % HEAD2)
        self.open_carrier(other)
        self.assertFalse(ph.target_disarmed(self.shell.items[4000], HEAD))
        ph.tick(self.ctx)
        self.assertEqual(self.autos(), [])

    def test_desarmement_d_une_autre_tete_ignore(self):
        self.open_carrier(DISARM.replace("sha=%s" % HEAD, "sha=%s" % HEAD2))
        self.assertFalse(ph.target_disarmed(self.shell.items[4000], HEAD))


if __name__ == "__main__":
    unittest.main()
