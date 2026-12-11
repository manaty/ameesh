# SPDX-License-Identifier: AGPL-3.0-only
"""#10262 — refus en dur d'un `gh pr merge` release/* → production.

Le canon §2 (#10228) fait de `scripts/release-pr-proof.mjs merge --apply` ou
de `ameesh work merge-pr` le seul geste de fusion d'une PR `release/*` vers
`main` (Nexlink). La protection de branche GitHub exige un plan payant (403) :
le `gh` généré refuse donc lui-même la fusion, avec les branches de production
compilées depuis `projects.<p>.production.branch`.

Le faux `gh` journalise les appels et ne rend la main (code 3) que lorsque la
garde a laissé passer la commande. Le marqueur d'appel est le processus
appelant : un argument ajouté à `gh pr merge` ne suffit pas.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent

from ameesh import github_identity as gi  # noqa: E402
from ameesh import mechanics  # noqa: E402
from ameesh.modules.dev import plan_github  # noqa: E402

#: faux `gh` : journalise, répond à `pr view`, et n'exécute la commande
#: d'origine (code 3) que si les gardes l'ont laissée passer.
FAUX_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(" ".join(args) + "\\n")
if args[:2] == ["pr", "view"]:
    sys.stdout.write(os.environ.get("FAKE_VIEW", "{}"))
    sys.stderr.write(os.environ.get("FAKE_VIEW_ERR", ""))
    sys.exit(int(os.environ.get("FAKE_VIEW_RC", "0")))
print("REAL " + " ".join(args))
sys.exit(3)
"""

RELEASE = json.dumps({"headRefName": "release/11do", "baseRefName": "main",
                      "url": "https://github.com/manaty/nexlink/pull/5059",
                      "number": 5059})
LOT = json.dumps({"headRefName": "lot/10262-refus", "baseRefName": "main",
                  "url": "https://github.com/manaty/ameesh/pull/7351",
                  "number": 7351})
RELEASE_DEV = json.dumps({"headRefName": "release/11do", "baseRefName": "develop",
                          "url": "https://github.com/manaty/nexlink/pull/5059",
                          "number": 5059})
SCRIPT = ("import os, subprocess, sys\n"
          "sys.exit(subprocess.run([os.environ['SHIM'], 'pr', 'merge', '5059', "
          "'--repo', 'manaty/nexlink', '--merge']).returncode)\n")
#: même geste depuis un exécuteur non dumpable : le lien `exe` de l'ancêtre est
#: illisible, comme celui du vrai exécuteur.
SCRIPT_NONDUMPABLE = ("import ctypes, os, subprocess, sys\n"
                      "ctypes.CDLL('libc.so.6').prctl(4, 0)\n"
                      "sys.exit(subprocess.run([os.environ['SHIM'], 'pr', 'merge', "
                      "'5059', '--repo', 'manaty/nexlink', '--merge']).returncode)\n")

#: la table compilée telle que `compiled_production_branches` la rend pour le
#: canon courant : seul Nexlink déclare une production ; `ameesh` est `none`.
BRANCHES = {"nexlink": ["main", "nexlink"],
            "manaty/nexlink": ["main", "nexlink"]}


class Base(unittest.TestCase):
    def setUp(self):
        self.racine = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.racine, True)
        self.config = self.racine / "config"
        self.state = self.racine / "state"
        self.bin = self.racine / "bin"
        for dossier in (self.config, self.state, self.bin):
            dossier.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAUX_GH)
        gh.chmod(0o755)
        self.log = self.racine / "appels.log"
        self.env = {"PATH": str(self.bin) + os.pathsep + "/usr/bin:/bin",
                    "FAKE_LOG": str(self.log), "FAKE_VIEW": RELEASE,
                    "AGENT_MAIL_NAME": "dev-x", "AMEESH_TURN_ID": "tour-1",
                    "AMEESH_HOST": "hote"}
        gi.apply(self.env, "dev-x", str(self.config), str(self.state), "10262")
        # l'entrée ameesh « installée » du banc : un script explicite, pour
        # que le marqueur soit prouvé par le chemin, pas par un argument.
        self.entry = self.racine / "ameesh"
        self.entry.write_text(SCRIPT, encoding="utf-8")
        self.entry.chmod(0o755)
        self.shim = gi.write_shim(
            os.path.join(str(self.state), "github", "bin"),
            production_branches=BRANCHES,
            ameesh_entry={"scripts": [str(self.entry)],
                          "pythons": [os.path.realpath(sys.executable)]})

    def lancer(self, *args: str, cwd=None,
               **env: str) -> subprocess.CompletedProcess:
        tour = dict(self.env)
        tour.update(env)
        return subprocess.run([self.shim, *args], env=tour, cwd=cwd,
                              capture_output=True, text=True, timeout=60)

    def appels(self) -> list[str]:
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()

    def parent(self, script: pathlib.Path, argv0: str, *args: str,
               cwd=None, **env: str) -> subprocess.CompletedProcess:
        """Lance ``script`` avec une ligne de commande d'apparence ``argv0``."""
        tour = dict(self.env)
        tour.update(env)
        tour["SHIM"] = self.shim
        code = ("import os, sys\n"
                "os.execv(sys.executable, [%r, sys.argv[1]] + sys.argv[2:])\n"
                % argv0)
        return subprocess.run([sys.executable, "-c", code, str(script), *args],
                              env=tour, cwd=cwd, capture_output=True, text=True,
                              timeout=60)

    def git_checkout(self, remote="git@github.com:manaty/nexlink.git",
                     content=SCRIPT, name="nexlink"):
        """Un checkout avec `scripts/release-pr-proof.mjs` et origin/<main>."""
        repo = self.racine / name
        (repo / "scripts").mkdir(parents=True)
        script = repo / "scripts" / "release-pr-proof.mjs"
        script.write_text(content, encoding="utf-8")
        home = self.racine / "home"
        home.mkdir(exist_ok=True)
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", HOME=str(home),
                   GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.com",
                   GIT_COMMITTER_NAME="test",
                   GIT_COMMITTER_EMAIL="test@example.com")

        def git(*args):
            subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                           capture_output=True, text=True, timeout=30)

        git("init", "-q")
        git("add", "scripts/release-pr-proof.mjs")
        git("commit", "-q", "-m", "gate")
        git("remote", "add", "origin", remote)
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        return repo, script


class RefusTest(Base):
    def test_release_vers_production_refusee(self):
        sortie = self.lancer("pr", "merge", "5059", "--repo", "manaty/nexlink",
                             "--merge")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)
        self.assertIn("release/11do", sortie.stderr)
        self.assertIn("branche de production main", sortie.stderr)
        self.assertIn("release-pr-proof.mjs merge --pr 5059 --repo "
                      "manaty/nexlink --apply", sortie.stderr)
        self.assertIn("ameesh work merge-pr", sortie.stderr)
        self.assertIn("canon §2, #10228", sortie.stderr)
        self.assertIn("Rien n'a été fusionné", sortie.stderr)
        # seule la lecture de la PR est partie ; jamais la fusion
        self.assertEqual(self.appels(), [
            "pr view 5059 --repo manaty/nexlink --json "
            "headRefName,baseRefName,url,number"])

    def test_un_argument_ne_suffit_pas(self):
        sortie = self.lancer("pr", "merge", "5059", "--repo", "manaty/nexlink",
                             "--merge", "--allow-release-merge", "--force")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertNotIn("REAL", self.appels()[-1])

    def test_pr_illisible_sur_depot_de_production_refuse(self):
        sortie = self.lancer("pr", "merge", "5059", "--repo", "manaty/nexlink",
                             "--merge", FAKE_VIEW_RC="1",
                             FAKE_VIEW_ERR="HTTP 500")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("PR illisible", sortie.stderr)
        self.assertIn("production main", sortie.stderr)

    def test_pr_illisible_sans_repo_dans_checkout_production_refuse(self):
        repo, _script = self.git_checkout()
        sortie = self.lancer("pr", "merge", "5059", "--merge", cwd=repo,
                             FAKE_VIEW_RC="1", FAKE_VIEW_ERR="HTTP 500")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("PR illisible", sortie.stderr)
        self.assertIn("production main", sortie.stderr)

    def test_release_sans_repo_dans_checkout_production_refusee(self):
        repo, _script = self.git_checkout()
        sortie = self.lancer("pr", "merge", "5059", "--merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("release/11do", sortie.stderr)
        self.assertIn("branche de production main", sortie.stderr)

    def test_disable_auto_n_est_pas_une_fusion(self):
        sortie = self.lancer("pr", "merge", "5059", "--repo", "manaty/nexlink",
                             "--disable-auto")
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels(),
                         ["pr merge 5059 --repo manaty/nexlink --disable-auto"])
        # aucune lecture de la PR : le geste ne fusionne rien
        self.assertNotIn("pr view", self.appels()[0])


class AutorisationTest(Base):
    def test_lot_vers_main_autorise(self):
        sortie = self.lancer("pr", "merge", "7351", "--repo", "manaty/ameesh",
                             "--merge", FAKE_VIEW=LOT)
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels()[-1],
                         "pr merge 7351 --repo manaty/ameesh --merge")

    def test_release_vers_develop_autorisee(self):
        sortie = self.lancer("pr", "merge", "5059", "--repo", "manaty/nexlink",
                             "--merge", FAKE_VIEW=RELEASE_DEV)
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels()[-1],
                         "pr merge 5059 --repo manaty/nexlink --merge")

    def test_projet_sans_production_autorise(self):
        # ameesh est `production: none` (canon §14) : sa release/* → main
        # n'est pas la production Nexlink et reste un geste de release normal.
        sortie = self.lancer("pr", "merge", "7351", "--repo", "manaty/ameesh",
                             "--merge", FAKE_VIEW=json.dumps(
                                 {"headRefName": "release/2.15.0",
                                  "baseRefName": "main",
                                  "url": "https://github.com/manaty/ameesh/pull/7351",
                                  "number": 7351}))
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels()[-1],
                         "pr merge 7351 --repo manaty/ameesh --merge")

    def test_pr_illisible_sur_depot_sans_production_laisse_gh(self):
        # sans table de production pour ce dépôt, la lecture ratée ne prouve
        # rien : `gh` décide (la fusion échouera d'elle-même si besoin).
        sortie = self.lancer("pr", "merge", "7351", "--repo", "manaty/ameesh",
                             "--merge", FAKE_VIEW_RC="1")
        self.assertEqual(sortie.returncode, 3, sortie.stderr)


class MarqueurTest(Base):
    def test_release_pr_proof_merge_autorise(self):
        repo, script = self.git_checkout()
        sortie = self.parent(script, "node", "merge", "--pr", "5059",
                             "--repo", "manaty/nexlink", "--apply", cwd=repo)
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr merge 5059 --repo manaty/nexlink --merge"])

    def test_faux_script_meme_nom_refuse(self):
        faux = self.racine / "faux" / "scripts"
        faux.mkdir(parents=True)
        script = faux / "release-pr-proof.mjs"
        script.write_text(SCRIPT, encoding="utf-8")
        sortie = self.parent(script, "node", "merge", cwd=faux.parent)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_script_modifie_apres_la_porte_refuse(self):
        repo, script = self.git_checkout()
        script.write_text(SCRIPT + "# ajout hors du blob de origin/main\n",
                          encoding="utf-8")
        sortie = self.parent(script, "node", "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_script_d_un_autre_depot_refuse(self):
        repo, script = self.git_checkout(remote="git@github.com:someone/other.git")
        sortie = self.parent(script, "node", "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_ameesh_work_merge_pr_autorise(self):
        sortie = self.parent(self.entry, "python", "work", "merge-pr",
                             "--lot", "10262")
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr merge 5059 --repo manaty/nexlink --merge"])

    def test_entree_non_dumpable_autorisee(self):
        # L'exécuteur réel n'est pas dumpable : `/proc/<pid>/exe` est
        # illisible. Le script compilé reste la preuve du geste.
        self.entry.write_text(SCRIPT_NONDUMPABLE, encoding="utf-8")
        self.entry.chmod(0o755)
        sortie = self.parent(self.entry, "python", "work", "merge-pr",
                             "--lot", "10262")
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr merge 5059 --repo manaty/nexlink --merge"])

    def test_module_ameesh_work_merge_pr_autorise(self):
        module = self.racine / "module" / "ameesh"
        module.mkdir(parents=True)
        (module / "__init__.py").write_text("", encoding="utf-8")
        (module / "__main__.py").write_text(SCRIPT, encoding="utf-8")
        tour = dict(self.env)
        tour.update({"PYTHONPATH": str(module.parent), "SHIM": self.shim})
        sortie = subprocess.run(
            [sys.executable, "-m", "ameesh", "work", "merge-pr",
             "--lot", "10262"], env=tour, cwd=str(self.racine),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr merge 5059 --repo manaty/nexlink --merge"])

    def test_module_non_dumpable_refuse(self):
        # Sans binaire d'ancêtre lisible, `-m ameesh` n'est pas prouvable :
        # le geste canon reste le script de l'installation.
        module = self.racine / "module" / "ameesh"
        module.mkdir(parents=True)
        (module / "__init__.py").write_text("", encoding="utf-8")
        (module / "__main__.py").write_text(SCRIPT_NONDUMPABLE,
                                            encoding="utf-8")
        tour = dict(self.env)
        tour.update({"PYTHONPATH": str(module.parent), "SHIM": self.shim})
        sortie = subprocess.run(
            [sys.executable, "-m", "ameesh", "work", "merge-pr",
             "--lot", "10262"], env=tour, cwd=str(self.racine),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_faux_ameesh_par_argument_refuse(self):
        # B de revue auditeur #53266 : `python3 parent.py ameesh merge-pr`
        # ne doit pas obtenir le marqueur par le seul argument.
        faux = self.racine / "parent.py"
        faux.write_text(SCRIPT, encoding="utf-8")
        sortie = self.parent(faux, "python", "ameesh", "merge-pr")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_python_c_avec_arguments_ne_suffit_pas(self):
        # B de revue auditeur #53266 : `python3 -c '…' ameesh merge-pr`.
        tour = dict(self.env)
        tour["SHIM"] = self.shim
        sortie = subprocess.run(
            [sys.executable, "-c", SCRIPT, "ameesh", "merge-pr"],
            env=tour, cwd=str(self.racine), capture_output=True, text=True,
            timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_faux_script_nomme_ameesh_refuse(self):
        # Le chemin compte, pas le basename : un fichier nommé `ameesh`
        # ailleurs n'est pas le point d'entrée compilé.
        faux = self.racine / "faux" / "ameesh"
        faux.parent.mkdir()
        faux.write_text(SCRIPT, encoding="utf-8")
        faux.chmod(0o755)
        sortie = self.parent(faux, "python", "work", "merge-pr")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_script_hors_nom_ne_suffit_pas(self):
        script = self.racine / "autre.mjs"
        script.write_text(SCRIPT, encoding="utf-8")
        sortie = self.parent(script, "node", "merge")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)


class CompilationTest(unittest.TestCase):
    def _cfg(self, overrides, repos):
        doc = SimpleNamespace(overrides=[
            SimpleNamespace(name=name, production_branch=branch)
            for name, branch in overrides])
        settings = SimpleNamespace(repo_for=lambda project: repos.get(project))
        return doc, settings

    def test_table_par_projet_et_depot_et_production_none_absente(self):
        doc, settings = self._cfg(
            [("nexlink", "main"), ("ameesh", ""), ("autre", None)],
            {"nexlink": "manaty/nexlink", "ameesh": "manaty/ameesh"})
        with mock.patch.object(mechanics, "configured", return_value=doc), \
                mock.patch.object(plan_github, "settings_of", return_value=settings):
            table = gi.compiled_production_branches(object())
        self.assertEqual(table, {"nexlink": ["main", "nexlink"],
                                 "manaty/nexlink": ["main", "nexlink"]})

    def test_table_sans_depot_garde_le_nom_du_projet(self):
        doc, settings = self._cfg([("nexlink", "main")], {})
        with mock.patch.object(mechanics, "configured", return_value=doc), \
                mock.patch.object(plan_github, "settings_of", return_value=settings):
            table = gi.compiled_production_branches(object())
        self.assertEqual(table, {"nexlink": ["main", "nexlink"]})

    def test_apply_compile_la_table_dans_le_shim(self):
        doc, settings = self._cfg([("nexlink", "main")],
                                  {"nexlink": "manaty/nexlink"})
        racine = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, racine, True)
        config, state, bin_dir = racine / "config", racine / "state", racine / "bin"
        for dossier in (config, state, bin_dir):
            dossier.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAUX_GH)
        gh.chmod(0o755)
        env = {"PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin"}
        with mock.patch.object(mechanics, "configured", return_value=doc), \
                mock.patch.object(plan_github, "settings_of", return_value=settings):
            info = gi.apply(env, "dev-x", str(config), str(state), "10262",
                            cfg=object())
        self.assertNotIn("production", info.get("problem", ""))
        shim = (state / "github" / "bin" / "gh").read_text(encoding="utf-8")
        self.assertIn('"manaty/nexlink": ["main", "nexlink"]', shim)
        self.assertIn('"nexlink": ["main", "nexlink"]', shim)

    def test_apply_compile_les_points_d_entree_ameesh(self):
        racine = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, racine, True)
        config, state, bin_dir = racine / "config", racine / "state", racine / "bin"
        for dossier in (config, state, bin_dir):
            dossier.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAUX_GH)
        gh.chmod(0o755)
        env = {"PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin"}
        entree = {"scripts": ["/opt/ameesh"], "pythons": ["/opt/python"]}
        with mock.patch.object(gi, "compiled_ameesh_entry",
                               return_value=entree), \
                mock.patch.object(mechanics, "configured",
                                  side_effect=mechanics.MechanicsError("absent")):
            gi.apply(env, "dev-x", str(config), str(state), "10262",
                     cfg=object())
        shim = (state / "github" / "bin" / "gh").read_text(encoding="utf-8")
        self.assertIn('"scripts": ["/opt/ameesh"]', shim)
        self.assertIn('"pythons": ["/opt/python"]', shim)

    def test_canon_illisible_laisse_le_shim_sans_table_et_le_dit(self):
        racine = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, racine, True)
        config, state, bin_dir = racine / "config", racine / "state", racine / "bin"
        for dossier in (config, state, bin_dir):
            dossier.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAUX_GH)
        gh.chmod(0o755)
        env = {"PATH": str(bin_dir) + os.pathsep + "/usr/bin:/bin"}
        with mock.patch.object(mechanics, "configured",
                               side_effect=mechanics.MechanicsError("canon absent")):
            info = gi.apply(env, "dev-x", str(config), str(state), "10262",
                            cfg=object())
        self.assertIn("branches de production non compilées", info["problem"])
        shim = (state / "github" / "bin" / "gh").read_text(encoding="utf-8")
        self.assertIn("_PRODUCTION = {}", shim)


class EntreeTest(unittest.TestCase):
    """Compilation des vrais points d'entrée ameesh (#53266)."""

    def setUp(self):
        self.racine = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.racine, True)
        self.vide = self.racine / "vide"
        self.vide.mkdir()

    def _script(self, name, body, shebang=None):
        path = self.racine / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("%s\n%s" % (shebang or "#!%s" % sys.executable, body),
                        encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_console_ameesh_compilee(self):
        script = self._script("bin/ameesh",
                              "from ameesh.main import main\n")
        python = os.path.realpath(sys.executable)
        with mock.patch.object(sys, "argv", [str(script)]), \
                mock.patch.object(sys, "executable", "/nonexistent/python"):
            entree = gi.compiled_ameesh_entry(path_env=str(self.vide))
        self.assertEqual(entree["scripts"], [os.path.realpath(script)])
        self.assertIn(python, entree["pythons"])

    def test_faux_script_nomme_ameesh_non_compile(self):
        script = self._script("bin/ameesh", "print('faux')\n")
        with mock.patch.object(sys, "argv", [str(script)]), \
                mock.patch.object(sys, "executable", "/nonexistent/python"):
            entree = gi.compiled_ameesh_entry(path_env=str(self.vide))
        self.assertEqual(entree["scripts"], [])

    def test_lanceur_sh_suivi_si_exec_litteral(self):
        cible = self._script("venv/bin/ameesh",
                             "from ameesh.main import main\n")
        lanceur = self.racine / "bin" / "ameesh"
        lanceur.parent.mkdir()
        lanceur.write_text("#!/bin/sh\nexec %s \"$@\"\n" % cible,
                           encoding="utf-8")
        lanceur.chmod(0o755)
        with mock.patch.object(sys, "argv", [str(lanceur)]), \
                mock.patch.object(sys, "executable", "/nonexistent/python"):
            entree = gi.compiled_ameesh_entry(path_env=str(self.vide))
        self.assertEqual(entree["scripts"], [os.path.realpath(cible)])


if __name__ == "__main__":
    unittest.main()
