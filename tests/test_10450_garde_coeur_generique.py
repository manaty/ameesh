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
    """Tout le cœur fictif est relu ; les exceptions réelles sont vidées pour
    que seul le fichier du test compte, sauf quand le test les nomme."""

    def setUp(self):
        super().setUp()
        for name in ("COMPATIBILITY_ALIASES", "DECLARED_IMPORTS"):
            patcher = mock.patch.object(generic, name, {})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_import_d_une_implementation_de_module_refuse(self):
        # le cas #10398/#10438 : `from .modules.dev import plan_git`
        self.write("repair_proof.py", "from .modules.dev import plan_git\n")
        found = guard.generic_findings(generic)
        self.assertEqual(len(found), 1)
        self.assertIn("repair_proof.py", found[0])
        self.assertIn("test_generic_core", found[0])

    def test_import_par_le_registre_reste_vert(self):
        self.write("ok.py", "from .modules import registry\nimport json\n")
        self.assertEqual(guard.generic_findings(generic), [])

    def test_alias_declare_qui_n_importe_plus_est_obsolete(self):
        self.write("alias.py", "VALUE = 1\n")
        with mock.patch.dict(generic.COMPATIBILITY_ALIASES,
                             {"alias.py": ("#1", "2026-01-01", "r", "x")}):
            found = guard.generic_findings(generic)
        self.assertEqual(len(found), 1)
        self.assertIn("obsolète", found[0])

    def test_exception_retiree_rougit_un_fichier_inchange(self):
        # B P2 cx2 : le lot retire l'entrée sans toucher le fichier ; la garde
        # relit tout le cœur, le fichier inchangé est vu.
        self.write("ancien_alias.py", "from .modules.dev import plan_git\n")
        self.assertEqual(len(guard.generic_findings(generic)), 1)
        with mock.patch.dict(generic.DECLARED_IMPORTS,
                             {"ancien_alias.py": ("#1", "2026-01-01", "r")}):
            self.assertEqual(guard.generic_findings(generic), [])

    def test_nouveau_module_rougit_un_import_inchange(self):
        # B P2 cx2 : MODULE_PACKAGES vient de src/ameesh/modules ; un module
        # ajouté rend interdit `from .modules import neuf` dans un fichier
        # que le lot ne touche pas.
        self.write("lecteur.py", "from .modules import neuf\n")
        self.assertEqual(guard.generic_findings(generic), [])
        with mock.patch.object(generic, "MODULE_PACKAGES",
                               set(generic.MODULE_PACKAGES) | {"neuf"}):
            found = guard.generic_findings(generic)
        self.assertEqual(len(found), 1)
        self.assertIn("lecteur.py", found[0])

    def test_imports_imbriques_comptes_comme_le_scan_entier(self):
        # #10771 : le compte seul, sans motifs ni expressions, égale celui de
        # `scan_python`, imports dans les corps de fonction, try, match compris
        source = (
            "import ameesh.modules.dev.x\n"
            "class C:\n"
            "    def f(self):\n"
            "        lambda: [y for y in ()]\n"
            "        from ..modules.dev import a, b\n"
            "if X:\n    pass\nelse:\n    from ameesh.modules import dev\n"
            "try:\n    pass\nexcept E:\n    import ameesh.modules.dev.y\n"
            "finally:\n    from .modules import registry\n"
            "match X:\n    case 1:\n        from ..modules.dev import c\n"
            "with X:\n    for i in ():\n        while 1:\n"
            "            import ameesh.modules.dev.z\n")
        full = generic.scan_python(source, "sub/f.py")["module-import"]
        self.assertEqual(full, 7)
        self.assertEqual(generic.scan_module_imports(source, "sub/f.py"), full)

    def test_garde_sans_scan_lexical(self):
        # #10771 : les motifs lexicaux de `scan_python` coûtaient 10 s en
        # local, plus de 120 s en CI chargée ; la garde ne les calcule pas
        self.write("repair_proof.py", "from .modules.dev import plan_git\n")
        with mock.patch.object(generic, "scan_python",
                               side_effect=AssertionError("scan lexical")):
            self.assertEqual(len(guard.generic_findings(generic)), 1)

    def test_fichiers_des_modules_et_non_python_ignores(self):
        self.write("modules/dev/x.py", "from ameesh.modules.dev import y\n")
        self.write("page.html", "from .modules.dev import x\n")
        self.assertEqual(guard.generic_findings(generic), [])


    def test_identifiant_non_ascii_normalise_est_lu(self):
        # NFKC : `ｍodules` (pleine chasse) est `modules` pour Python ; le
        # préfiltre relit le fichier non ASCII dont la forme NFKC le porte.
        self.write("large.py", "from .\uff4dodules.dev import plan_git\n")
        found = guard.generic_findings(generic)
        self.assertEqual(len(found), 1, found)
        self.assertIn("large.py", found[0])

    def test_non_ascii_sans_modules_non_relu(self):
        # #10468 : presque tout le cœur porte des accents ; relire chaque
        # fichier non ASCII dépassait 120 s sur un runner CI chargé.
        self.write("accents.py", "# relecture du cœur\nx = 'été'\n")
        self.write("large.py", "from .\uff4dodules.dev import plan_git\n")
        with mock.patch.object(generic, "scan_module_imports",
                               wraps=generic.scan_module_imports) as scan:
            found = guard.generic_findings(generic)
        self.assertEqual([call.args[1] for call in scan.call_args_list],
                         ["large.py"])
        self.assertEqual(len(found), 1, found)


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
        files, why = guard.selected(None)
        self.assertIs(files, False)
        self.assertIn("inactive", why)

    def test_variable_illisible_relit_tout_le_coeur(self):
        files, why = guard.selected("pas du json")
        self.assertIsNone(files)
        self.assertIn("whole core", why)

    def test_diff_ordinaire_ne_relit_que_ses_fichiers(self):
        files, why = guard.selected(json.dumps(["src/ameesh/b.py"]))
        self.assertEqual(files, ["b.py"])

    def test_test_change_relit_tout_le_coeur(self):
        files, why = guard.selected(json.dumps([guard.NAMES_TEST]))
        self.assertIsNone(files)
        self.assertIn(guard.NAMES_TEST, why)


class WholeCoreNamesTest(FakeCoreCase):
    """Tout le cœur, par les fonctions de test_7660, quand le test change :
    les cas des relecteurs (B cx2 #255206, mty-amh-docs-01 #255213). Les
    exceptions réelles sont vidées : seul le cœur fictif compte."""

    def setUp(self):
        super().setUp()
        for name in ("EXCEPTIONS", "INSTRUCTION_EXCEPTIONS"):
            patcher = mock.patch.object(names, name, {})
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_seen(self, relative, text):
        self.write(relative, text)
        found = guard.names_findings(names, None)
        self.assertTrue(any(relative in line for line in found), found)

    def test_fichier_inchange_apres_retrait_d_exception(self):
        self.write("x.py", 'ROLE = "bureau"\n')
        with mock.patch.dict(names.EXCEPTIONS, {("x.py", "bureau"): 1}):
            self.assertEqual(guard.names_findings(names, None), [])
        self.assert_seen("x.py", 'ROLE = "bureau"\n')

    def test_litteraux_adjacents_concatenes(self):
        self.assert_seen("concat.py", 'ROLE = ("a" "uditeur")\n')

    def test_litteral_echappe(self):
        self.assert_seen("echappe.py", 'ROLE = "\\x61uditeur"\n')

    def test_consigne_imbriquee_hors_perimetre(self):
        # le test ne lit que consignes/*.md : un .md imbriqué ne bloque pas
        self.write("consignes/sous/x.md", "Écrire au bureau.\n")
        self.assertEqual(guard.names_findings(names, None), [])
        self.assertEqual(guard.names_findings(names, ["consignes/sous/x.md"]), [])
        self.assert_seen("consignes/y.md", "Écrire au bureau.\n")

    def test_meme_constat_que_le_test_entier(self):
        self.write("a.py", 'X = "nexlink"\n')
        self.write("b.sql", "SELECT 'manaty';\n")
        self.write("modules/dev/c.py", 'X = "bureau"\n')
        expected = {(row[0], row[2]) for row in
                    names.occurrences.__wrapped__()}
        found = guard.names_findings(names, None)
        self.assertEqual(expected, {("a.py", "nexlink"), ("b.sql", "manaty")})
        self.assertEqual(len(found), 2, found)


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

    def test_diff_sans_fichier_du_coeur_vert_et_coeur_reel_relu(self):
        # le contrat des imports relit tout le cœur réel, vert sur la tête
        proc = self.run_script(["docs/x.md", "tests/test_x.py"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("test_generic_core: whole core", proc.stdout)
        self.assertIn("0 core file(s)", proc.stdout)

    def test_inscrite_au_gel(self):
        args = [args for name, args in freeze_script.CHECKS
                if SCRIPT in args]
        self.assertEqual(args, [[SCRIPT, "--root", "."]])
        self.assertTrue((REPO / SCRIPT).is_file())


if __name__ == "__main__":
    unittest.main()
