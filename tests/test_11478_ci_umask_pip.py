# SPDX-License-Identifier: AGPL-3.0-only
"""#11478 — gardes génériques des runners CI auto-hébergés.

Le 29/12, deux rouges croisés : test_patroni_4 (un pip install hors venv avait
pollué le Python 3.12.15 du toolcache partagé) et test_653 (umask 077 laissé
par l'import de `patroni.config` à un module suivant de la même part). Ici :
`scripts/test-parts.py` rétablit l'umask du lanceur entre deux modules, avec
un témoin, et `tests.yml` fait refuser à pip toute installation hors venv
(`PIP_REQUIRE_VIRTUALENV`), sauf sur les jobs hébergés qui le disent.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import pathlib
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"


def _parts():
    spec = importlib.util.spec_from_file_location("test_parts_11478",
                                                  ROOT / "scripts" / "test-parts.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GardeUmaskTest(unittest.TestCase):
    """L'umask laissé par un module ne parvient pas au module suivant."""

    def setUp(self):
        self.parts = _parts()
        self.addCleanup(os.umask, os.umask(0o022))
        # sous scripts/test-parts.py, la garde du lanceur est déjà posée : les
        # suites imbriquées d'ici jouent le tearDown d'origine
        origine = unittest.suite.TestSuite._handleModuleTearDown
        while hasattr(origine, "origine_11478"):
            origine = origine.origine_11478
        patch = mock.patch.object(unittest.suite.TestSuite, "_handleModuleTearDown", origine)
        patch.start()
        self.addCleanup(patch.stop)
        self.dossier = tempfile.TemporaryDirectory()
        self.addCleanup(self.dossier.cleanup)
        pkg = pathlib.Path(self.dossier.name) / "pkg11478"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("")
        # le premier module pose 077 dans setUpModule, comme un import de
        # patroni.config, et ne le rend pas
        (pkg / "mod_a.py").write_text(textwrap.dedent("""
            import os, unittest
            def setUpModule():
                os.umask(0o077)
            class A(unittest.TestCase):
                def test_a(self):
                    pass
            """))
        (pkg / "mod_b.py").write_text(textwrap.dedent("""
            import os, unittest
            VU = []
            def setUpModule():
                VU.append(os.umask(0o022))
                os.umask(VU[0])
            class B(unittest.TestCase):
                def test_b(self):
                    pass
            """))
        sys.path.insert(0, self.dossier.name)
        self.addCleanup(sys.path.remove, self.dossier.name)
        for nom in ("pkg11478", "pkg11478.mod_a", "pkg11478.mod_b"):
            self.addCleanup(sys.modules.pop, nom, None)

    def _jouer(self, garde):
        suite = unittest.TestLoader().loadTestsFromNames(
            ["pkg11478.mod_a", "pkg11478.mod_b"])
        garde.installer()
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        finally:
            garde.retirer()
        return sys.modules["pkg11478.mod_b"].VU[0], err.getvalue()

    def test_umask_retabli_avant_le_module_suivant(self):
        garde = self.parts._GardeUmask()
        self.assertEqual(garde.base, 0o022)
        vu, err = self._jouer(garde)
        self.assertEqual(vu, 0o022)
        self.assertEqual(garde.temoins, [("pkg11478.mod_a", 0o077)])
        self.assertIn("#11478 : umask 0077 laissé par pkg11478.mod_a, rétabli à 0022", err)

    def test_sans_garde_le_module_suivant_herite(self):
        """Le témoin rouge avant le correctif : sans garde, 077 passe."""
        suite = unittest.TestLoader().loadTestsFromNames(
            ["pkg11478.mod_a", "pkg11478.mod_b"])
        unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertEqual(sys.modules["pkg11478.mod_b"].VU[0], 0o077)

    def test_retirer_rend_le_teardown_d_origine(self):
        origine = unittest.suite.TestSuite._handleModuleTearDown
        garde = self.parts._GardeUmask()
        garde.installer()
        self.assertIsNot(unittest.suite.TestSuite._handleModuleTearDown, origine)
        garde.retirer()
        self.assertIs(unittest.suite.TestSuite._handleModuleTearDown, origine)

    def test_retablir_apres_l_import(self):
        garde = self.parts._GardeUmask()
        os.umask(0o077)
        with contextlib.redirect_stderr(io.StringIO()):
            garde.retablir("l'import de la part")
        self.assertEqual(os.umask(0o022), 0o022)
        self.assertEqual(garde.temoins, [("l'import de la part", 0o077)])


class PipHorsVenvTest(unittest.TestCase):
    """`tests.yml` : pip refuse d'installer hors venv sur les runners du mesh."""

    def setUp(self):
        self.flux = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def test_refus_au_niveau_du_workflow(self):
        self.assertEqual(self.flux["env"].get("PIP_REQUIRE_VIRTUALENV"), "1")

    def test_seuls_les_jobs_heberges_le_levent(self):
        for nom, job in self.flux["jobs"].items():
            valeur = (job.get("env") or {}).get("PIP_REQUIRE_VIRTUALENV")
            if valeur is None:
                continue
            with self.subTest(job=nom):
                runs_on = str(job.get("runs-on", ""))
                self.assertNotIn("self-hosted", runs_on)
                self.assertNotIn("${{", runs_on)

    def test_pas_de_pip_hors_venv_dans_un_job_auto_heberge(self):
        """Un `python -m pip install` (le Python de setup-python) n'apparaît
        que dans un job hébergé qui a levé le refus."""
        for nom, job in self.flux["jobs"].items():
            env = job.get("env") or {}
            for etape in job.get("steps") or []:
                script = etape.get("run") or ""
                if "python -m pip install" not in script.replace('"', " "):
                    continue
                lignes = [ligne for ligne in script.splitlines()
                          if "pip install" in ligne and "/bin/p" not in ligne]
                if not lignes:
                    continue
                with self.subTest(job=nom, etape=etape.get("name")):
                    self.assertEqual(env.get("PIP_REQUIRE_VIRTUALENV"), "0", lignes)


if __name__ == "__main__":
    unittest.main()
