# SPDX-License-Identifier: AGPL-3.0-only
"""#10450 : les contrats du cœur générique passent au gel, sur le diff gelé.

Le 13/12, trois paquets rouges sur 23 pour un défaut que la prévalidation du
lot ne voyait pas : import d'une implémentation de module dans le cœur
(#10398 `repair_proof.py`, #10438 `component_drift.py`, `test_generic_core`)
et nom de rôle en dur (#10400 `repair_sweep.py`, `test_7660`).
`scripts/garde-coeur-generique.py` applique les scanners de ces deux tests aux
seuls fichiers du cœur que le diff touche. Rejouée sur les trois têtes rouges
réelles (379803fca, 33dc11f13204, 0fd170747653), elle les refuse en ~2,5 s
avec les lignes de la CI. Témoins ici, sur un cœur fictif (`SOURCE` remplacé) :
les deux sens de chaque contrat, le périmètre (hors `modules/`, hors cœur), le
choix des fichiers selon la variable du gel, et l'inscription au gel.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from . import test_7660_coeur_sans_noms_manaty as names
from . import test_generic_core as generic

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = "scripts/garde-coeur-generique.py"


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load("garde_coeur_generique_10450", SCRIPT)
freeze_script = _load("freeze_checks_script_10450", "scripts/freeze-checks.py")


class FakeCoreCase(unittest.TestCase):
    """Un cœur fictif : chaque test y écrit ses fichiers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="t10450-")
        self.addCleanup(self.tmp.cleanup)
        self.source = pathlib.Path(self.tmp.name)
        for module in (generic, names):
            patcher = mock.patch.object(module, "SOURCE", self.source)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, relative: str, text: str) -> None:
        path = self.source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class GenericCoreTest(FakeCoreCase):
    def test_import_d_une_implementation_de_module_refuse(self):
        # le cas #10398/#10438 : `from .modules.dev import plan_git`
        self.write("repair_proof.py", "from .modules.dev import plan_git\n")
        found = guard.generic_findings(generic, ["repair_proof.py"])
        self.assertEqual(len(found), 1)
        self.assertIn("repair_proof.py", found[0])
        self.assertIn("test_generic_core", found[0])

    def test_import_par_le_registre_reste_vert(self):
        self.write("ok.py", "from .modules import registry\nimport json\n")
        self.assertEqual(guard.generic_findings(generic, ["ok.py"]), [])

    def test_alias_declare_qui_n_importe_plus_est_obsolete(self):
        alias = sorted(generic.COMPATIBILITY_ALIASES)[0]
        self.write(alias, "VALUE = 1\n")
        found = guard.generic_findings(generic, [alias])
        self.assertEqual(len(found), 1)
        self.assertIn("obsolète", found[0])

    def test_un_fichier_non_python_n_est_pas_lu(self):
        self.write("page.html", "from .modules.dev import x\n")
        self.assertEqual(guard.generic_findings(generic, ["page.html"]), [])


class ManatyNamesTest(FakeCoreCase):
    def test_nom_de_role_en_dur_refuse_avec_ses_lignes(self):
        # le cas #10400 : « auditeur » en dur dans repair_sweep.py
        self.write("repair_sweep.py",
                   '"""auditeur dans une docstring : une note."""\n'
                   'ROLE = "auditeur"\n')
        found = guard.names_findings(names, ["repair_sweep.py"])
        self.assertEqual(len(found), 1)
        self.assertIn("auditeur", found[0])
        self.assertIn("2:", found[0])

    def test_exception_au_dela_de_l_usage_est_obsolete(self):
        (path, name), count = sorted(names.EXCEPTIONS.items())[0]
        self.write(path, "-- rien\n")
        found = guard.names_findings(names, [path])
        self.assertEqual(len(found), 1)
        self.assertIn("obsolète", found[0])

    def test_consigne_lue_entiere(self):
        self.write("consignes/x.md", "Écrire au bureau.\n")
        found = guard.names_findings(names, ["consignes/x.md"])
        self.assertEqual(len(found), 1)
        self.assertIn("bureau", found[0])

    def test_fichier_supprime_sans_exception_reste_vert(self):
        self.assertEqual(guard.names_findings(names, ["disparu.py"]), [])


class SelectionTest(FakeCoreCase):
    def test_chemins_du_coeur_seuls_hors_modules(self):
        self.assertEqual(guard.core_files([
            "src/ameesh/a.py", "src/ameesh/modules/dev/b.py",
            "tests/test_x.py", "scripts/y.py", "src/ameesh/a.py"]), ["a.py"])

    def test_sans_variable_la_garde_s_inactive(self):
        files, why = guard.selected(None, generic, names)
        self.assertIsNone(files)
        self.assertIn("inactive", why)

    def test_variable_illisible_relit_tout_le_coeur(self):
        self.write("a.py", "")
        self.write("modules/dev/b.py", "")
        files, why = guard.selected("pas du json", generic, names)
        self.assertEqual(files, ["a.py"])
        self.assertIn("whole core", why)

    def test_listes_d_exceptions_changees_relisent_leurs_fichiers(self):
        files, _ = guard.selected(json.dumps([guard.NAMES_TEST]), generic, names)
        self.assertTrue({path for path, _ in names.EXCEPTIONS} <= set(files))
        files, _ = guard.selected(json.dumps([guard.GENERIC_TEST]), generic, names)
        self.assertTrue(set(generic.COMPATIBILITY_ALIASES) <= set(files))


class ScriptTest(unittest.TestCase):
    def run_script(self, env_paths):
        env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
        env.pop(guard.PATHS_ENV, None)
        if env_paths is not None:
            env[guard.PATHS_ENV] = json.dumps(env_paths)
        return subprocess.run([sys.executable, SCRIPT, "--root", "."],
                              cwd=REPO, env=env, capture_output=True, text=True,
                              timeout=120)

    def test_hors_gel_inactive_et_verte(self):
        proc = self.run_script(None)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("inactive", proc.stdout)

    def test_diff_sans_fichier_du_coeur_vert(self):
        proc = self.run_script(["docs/x.md", "tests/test_x.py"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("0 core file(s)", proc.stdout)

    def test_inscrite_au_gel(self):
        args = [args for name, args in freeze_script.CHECKS
                if SCRIPT in args]
        self.assertEqual(args, [[SCRIPT, "--root", "."]])
        self.assertTrue((REPO / SCRIPT).is_file())


if __name__ == "__main__":
    unittest.main()
