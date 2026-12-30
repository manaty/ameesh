"""#11492 : un titre refusé (nom d'hôte) est signalé une fois par (lot, titre),
d'un passage `notify --once` à l'autre, avec un titre nettoyé proposé en note.

#11414 : le même refus avait été journalisé au moins 15 fois en 3 h, chaque
passage démarrant un processus neuf (mémoire `said` vide)."""
from __future__ import annotations

import dataclasses
import os
import unittest

from ameesh import work
from ameesh.modules.dev import plan_github
from tests import test_l126_issues as l126


class ScrubTest(unittest.TestCase):
    def setUp(self):
        self.guard = l126._guard(hosts=["atelier-7", "db"], forge_hosts=["github.com"])

    def test_nom_d_hote_remplace(self):
        self.assertEqual(self.guard.scrub("relancer atelier-7 après la bascule"),
                         "relancer un hôte après la bascule")

    def test_lien_hors_forge_retire_lien_de_forge_garde(self):
        self.assertEqual(self.guard.scrub("voir https://grafana.acme.internal/d/1 et "
                                          "https://github.com/a/b"),
                         "voir (lien retiré) et https://github.com/a/b")

    def test_rien_propose_si_le_reste_est_refuse(self):
        self.assertIsNone(self.guard.scrub("atelier-7 : purger /home/bob/cache"))


class RefusUneFoisTest(l126._Base):
    def configured(self, **github):
        return dataclasses.replace(self.cfg, github=dict(l126.SETTINGS, **github),
                                   host="atelier")

    def setUp(self):
        super().setUp()
        path = os.path.join(self.cfg.state_dir, "github-title-refusals.json")
        if os.path.exists(path):
            os.unlink(path)

    def tick(self, logs, now):
        """Un passage `--once` : un Projector neuf à chaque fois."""
        plan_github.Projector(self.configured(), log=logs.append, gh=self.gh).tick(
            self.db, now=now)

    def notes(self, lot):
        return [e["note"] for e in work.events(self.db, lot["id"])
                if "titre refusé à la publication GitHub" in (e.get("note") or "")]

    def test_refus_dit_une_fois_d_un_processus_a_l_autre(self):
        lot = work.add(self.db, title="Relancer atelier-7 après la bascule", app="web")
        logs: list = []
        for now in (1000.0, 1400.0, 1800.0):
            self.tick(logs, now)
        self.assertEqual(sum("title refused (host name)" in line for line in logs), 1, logs)
        notes = self.notes(lot)
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("« Relancer un hôte après la bascule »", notes[0])
        self.assertIn("ameesh work set-title %d -" % lot["id"], notes[0])
        # nouveau titre toujours refusé : une nouvelle trace, une seule
        work.set_title(self.db, lot["id"], "Relancer atelier-7 encore", reason="essai", actor="human:test")
        for now in (2200.0, 2600.0):
            self.tick(logs, now)
        self.assertEqual(sum("title refused (host name)" in line for line in logs), 2, logs)
        self.assertEqual(len(self.notes(lot)), 2)

    def test_titre_corrige_oublie_puis_refus_de_nouveau_dit(self):
        lot = work.add(self.db, title="Relancer atelier-7", app="web")
        logs: list = []
        self.tick(logs, 1000.0)
        work.set_title(self.db, lot["id"], "Relancer un hôte", reason="essai", actor="human:test")
        self.tick(logs, 1400.0)
        self.assertEqual(len(self.gh.repo("acme/web")["issues"]), 1)
        work.set_title(self.db, lot["id"], "Relancer atelier-7", reason="essai", actor="human:test")
        self.tick(logs, 1800.0)
        self.assertEqual(sum("title refused (host name)" in line for line in logs), 2, logs)


if __name__ == "__main__":
    unittest.main()
