# SPDX-License-Identifier: AGPL-3.0-only
"""#10788 : le build de l'image du runner tient le verrou de ménage de l'hôte.

Le 18/12/2026, v2.41.6 (ameesh-ci-3) et v2.41.8 (ameesh-ci-2) ont échoué à
l'export d'une couche (`CreateDiff … rename content/ingest/…/data … no such
file or directory`) sans aucun autre job ameesh sur la VM. Le timer
`ameesh-ci-disque` élague le démon docker partagé hors de tout job ; tenu
par le build, le même verrou par hôte que `ci-disque.py menage` fait sauter
ce ménage sans rien supprimer.
"""
from __future__ import annotations

import fcntl
import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "ci-disque.py"
WORKFLOW = REPO / ".github" / "workflows" / "image-runner.yml"
_spec = importlib.util.spec_from_file_location("ci_disque_10788", SCRIPT)
disque = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(disque)


class CheminVerrouTest(unittest.TestCase):
    def test_un_seul_fichier_pour_tous_les_runners_de_l_hote(self):
        # Le timer pose RUNNER_WORKSPACE sur r1, le build tourne sur r7 :
        # même fichier, sinon le verrou n'isole rien.
        chemins = set()
        for runner in ("r1", "r7"):
            with mock.patch.dict(os.environ, {
                    "RUNNER_WORKSPACE": "/home/runner/%s/_work/ameesh" % runner}):
                chemins.add(disque.chemin_verrou())
        self.assertEqual(chemins, {pathlib.Path(
            "/home/runner/.ameesh-ci-disque-%s.lock" % os.getuid())})

    def test_menage_saute_quand_le_build_tient_le_verrou(self):
        with tempfile.TemporaryDirectory() as racine:
            espace = pathlib.Path(racine) / "r7" / "_work" / "ameesh"
            env = dict(os.environ, RUNNER_WORKSPACE=str(espace))
            sortie = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "chemin-verrou"],
                env=env, capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(pathlib.Path(sortie).parent, pathlib.Path(racine))
            # le build : `exec 9>>"$verrou"; flock 9`
            with open(sortie, "a") as tenu:
                fcntl.flock(tenu.fileno(), fcntl.LOCK_EX)
                with mock.patch.dict(os.environ, {"RUNNER_WORKSPACE": str(espace)}):
                    self.assertIsNone(disque._verrou())
            with mock.patch.dict(os.environ, {"RUNNER_WORKSPACE": str(espace)}):
                libre = disque._verrou()
                self.assertIsNotNone(libre)
                libre.close()

    def test_sans_dossier_persistant_code_non_nul(self):
        with mock.patch.object(disque, "_dossier_verrou", return_value=None):
            self.assertIsNone(disque.chemin_verrou())
            self.assertEqual(disque.main(["chemin-verrou"]), 1)


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_verrou_pris_avant_le_build(self):
        prise = self.text.index("flock -w")
        self.assertLess(self.text.index("scripts/ci-disque.py chemin-verrou"), prise)
        self.assertLess(self.text.index('exec 9>>"$verrou"'), prise)
        self.assertLess(prise, self.text.index("docker build"))

    def test_attente_au_dela_du_plafond_du_service(self):
        service = (REPO / "deploy" / "ci-flotte" / "ameesh-ci-disque.service").read_text()
        self.assertIn("TimeoutStartSec=15min", service)
        attente = int(self.text.split("flock -w ", 1)[1].split()[0])
        self.assertGreater(attente, 15 * 60)

    def test_le_build_ne_purge_rien(self):
        code = "\n".join(ligne for ligne in self.text.splitlines()
                         if not ligne.lstrip().startswith("#"))
        for interdit in ("prune", "docker rmi", "docker image rm", "--no-cache"):
            self.assertNotIn(interdit, code)


if __name__ == "__main__":
    unittest.main()
