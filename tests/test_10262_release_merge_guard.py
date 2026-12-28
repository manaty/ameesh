# SPDX-License-Identifier: AGPL-3.0-only
"""#10262 — refus en dur d'un `gh pr merge` release/* → production.

Le canon §2 (#10228) fait de `scripts/release-pr-proof.mjs merge --apply` ou
de `ameesh work merge-pr` le seul geste de fusion d'une PR `release/*` vers
`main` (Nexlink). La protection de branche GitHub exige un plan payant (403) :
le `gh` généré refuse donc lui-même la fusion, avec les branches de production
compilées depuis `projects.<p>.production.branch`.

Le faux `gh` journalise les appels et ne rend la main (code 3) que lorsque la
garde a laissé passer la commande. Le marqueur d'appel est le processus
appelant : un argument ajouté à `gh pr merge` ne suffit pas. `ameesh work
merge-pr` n'est pas exempté : il fusionne par `gh api`/git, jamais par `gh pr
merge` ; une exemption par son nom serait détournable par le paquet `ameesh`
chargé (`PYTHONPATH`).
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

#: le même geste, en JavaScript : le script est réellement exécuté par node
#: (la provenance du binaire est vérifiée, #53309).
SCRIPT_JS = (
    "import {execFileSync} from 'node:child_process';\n"
    "try {\n"
    "  execFileSync(process.env.SHIM,\n"
    "    ['pr', 'merge', '5059', '--repo', 'manaty/nexlink', '--merge'],\n"
    "    {stdio: 'inherit'});\n"
    "} catch (e) {\n"
    "  process.exit(typeof e.status === 'number' ? e.status : 1);\n"
    "}\n")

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
        # le PATH du tour porte le node réel : `_trusted_node` compare
        # l'ancêtre au `node` du PATH (#53309).
        node = shutil.which("node")
        chemin = str(self.bin)
        if node:
            chemin += os.pathsep + os.path.dirname(node)
        self.env = {"PATH": chemin + os.pathsep + "/usr/bin:/bin",
                    "FAKE_LOG": str(self.log), "FAKE_VIEW": RELEASE,
                    "AGENT_MAIL_NAME": "dev-x", "AMEESH_TURN_ID": "tour-1",
                    "AMEESH_HOST": "hote"}
        gi.apply(self.env, "dev-x", str(self.config), str(self.state), "10262")
        # `apply` n'a pas de `cfg` ici : on repose la table compilée à la main.
        self.shim = gi.write_shim(
            os.path.join(str(self.state), "github", "bin"),
            production_branches=BRANCHES)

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
        # L'enfant est relancé avec un argv[0] factice (« node », « python »,
        # « ameesh ») introuvable dans le PATH minimal du tour. Là où
        # l'interpréteur de test vient d'une stdlib déplacée (setup-python sous
        # le venv de CI), Python ne résout plus son préfixe par argv[0] et
        # retombe sur /usr/lib/python3.12, sans l'extension _posixsubprocess
        # (#11305) : PYTHONHOME réancre la stdlib sur le préfixe réel.
        tour.setdefault("PYTHONHOME", sys.base_prefix)
        code = ("import os, sys\n"
                "os.execv(sys.executable, [%r, sys.argv[1]] + sys.argv[2:])\n"
                % argv0)
        return subprocess.run([sys.executable, "-c", code, str(script), *args],
                              env=tour, cwd=cwd, capture_output=True, text=True,
                              timeout=60)

    def node_script(self, script: pathlib.Path, *args: str, cwd=None,
                    **env: str) -> subprocess.CompletedProcess:
        """Lance ``script`` avec le vrai binaire node du PATH."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node absent")
        tour = dict(self.env)
        tour.update(env)
        tour["SHIM"] = self.shim
        return subprocess.run([node, str(script), *args], env=tour, cwd=cwd,
                              capture_output=True, text=True, timeout=60)

    def git_checkout(self, remote="git@github.com:manaty/nexlink.git",
                     content=SCRIPT, name="nexlink", extra=None):
        """Un checkout avec `scripts/release-pr-proof.mjs` et origin/<main>."""
        repo = self.racine / name
        (repo / "scripts").mkdir(parents=True)
        script = repo / "scripts" / "release-pr-proof.mjs"
        script.write_text(content, encoding="utf-8")
        for rel, texte in (extra or {}).items():
            chemin = repo / rel
            chemin.parent.mkdir(parents=True, exist_ok=True)
            chemin.write_text(texte, encoding="utf-8")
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
        git("add", "-A")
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
    @unittest.skipUnless(os.path.isdir("/proc/self"),
                         "procfs requis pour prouver le marqueur node")
    def test_release_pr_proof_merge_autorise(self):
        repo, _script = self.git_checkout(content=SCRIPT_JS,
                                          name="nexlink-node")
        node = shutil.which("node")
        if not node:
            self.skipTest("node absent")
        tour = dict(self.env)
        tour["SHIM"] = self.shim
        # geste canonique, chemin relatif : il se résout contre le cwd de node.
        sortie = subprocess.run(
            [node, "scripts/release-pr-proof.mjs", "merge", "--pr", "5059",
             "--repo", "manaty/nexlink", "--apply"],
            env=tour, cwd=repo, capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 3, sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr merge 5059 --repo manaty/nexlink --merge"])

    def test_sans_procfs_le_marqueur_node_est_refuse(self):
        # #10567 : sans /proc (macOS), l'ancêtre node ne peut pas être prouvé ;
        # la garde refuse en fermant, elle n'accorde pas le marqueur par
        # défaut. Le shim est lancé avec `/proc` rendu illisible, comme sur
        # macOS, pour que ce témoin tourne aussi sous Linux.
        repo, _script = self.git_checkout(content=SCRIPT_JS,
                                          name="nexlink-sans-procfs")
        node = shutil.which("node")
        if not node:
            self.skipTest("node absent")
        absent = self.racine / "proc-absent"
        shim_sans_procfs = self.racine / "gh-sans-procfs"
        shim_sans_procfs.write_text(
            "#!%s\n"
            "import os, runpy, sys\n"
            "_join = os.path.join\n"
            "def _sans_proc(*parts):\n"
            "    chemin = _join(*parts)\n"
            "    if chemin == '/proc' or chemin.startswith('/proc/'):\n"
            "        return _join(%r, chemin[len('/proc/'):].lstrip('/'))\n"
            "    return chemin\n"
            "os.path.join = _sans_proc\n"
            "shim = %r\n"
            "sys.argv = [shim] + sys.argv[1:]\n"
            "runpy.run_path(shim, run_name='__main__')\n"
            % (sys.executable, str(absent), self.shim), encoding="utf-8")
        shim_sans_procfs.chmod(0o755)
        tour = dict(self.env)
        tour["SHIM"] = str(shim_sans_procfs)
        sortie = subprocess.run(
            [node, "scripts/release-pr-proof.mjs", "merge", "--pr", "5059",
             "--repo", "manaty/nexlink", "--apply"],
            env=tour, cwd=repo, capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)
        self.assertIn("release/11do", sortie.stderr)
        self.assertIn("branche de production main", sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr view 5059 --repo manaty/nexlink --json "
            "headRefName,baseRefName,url,number"])

    def test_executable_arbitraire_argv0_node_refuse(self):
        # B de revue cx2 #53309 : argv[0] ne prouve pas node. Un python lancé
        # avec argv[0]=node exécute le script de preuve (contenu python dans
        # ce test) et appelle le shim : il ne doit pas recevoir le marqueur.
        repo, script = self.git_checkout(name="nexlink-argv0")
        sortie = self.parent(script, "node", "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_binaire_nomme_node_hors_path_refuse(self):
        # B de revue cx2 #53309 : un exécutable nommé node mais différent du
        # node du PATH ne prouve pas que le script a tourné.
        repo, script = self.git_checkout(name="nexlink-faux-node")
        faux = self.racine / "fauxbin" / "node"
        faux.parent.mkdir()
        shutil.copy2(sys.executable, faux)
        faux.chmod(0o755)
        tour = dict(self.env)
        tour["SHIM"] = self.shim
        sortie = subprocess.run([str(faux), str(script), "merge"], env=tour,
                                cwd=repo, capture_output=True, text=True,
                                timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_script_relatif_resolu_dans_le_cwd_de_node(self):
        # N de revue auditeur #53266 : un chemin relatif se résout contre le
        # cwd de l'ancêtre node, pas contre celui du shim. Un script
        # malveillant hors du checkout qui appelle le shim avec le cwd du
        # checkout de confiance ne doit pas recevoir le marqueur.
        repo, _script = self.git_checkout(content=SCRIPT_JS,
                                          name="nexlink-cwd")
        evil = self.racine / "evil"
        (evil / "scripts").mkdir(parents=True)
        (evil / "scripts" / "release-pr-proof.mjs").write_text(
            "import {execFileSync} from 'node:child_process';\n"
            "try {\n"
            "  execFileSync(process.env.SHIM,\n"
            "    ['pr', 'merge', '5059', '--repo', 'manaty/nexlink', '--merge'],\n"
            "    {stdio: 'inherit', cwd: process.env.TRUSTED});\n"
            "} catch (e) {\n"
            "  process.exit(typeof e.status === 'number' ? e.status : 1);\n"
            "}\n", encoding="utf-8")
        node = shutil.which("node")
        if not node:
            self.skipTest("node absent")
        tour = dict(self.env)
        tour.update({"SHIM": self.shim, "TRUSTED": str(repo)})
        sortie = subprocess.run(
            [node, "scripts/release-pr-proof.mjs", "merge"], env=tour,
            cwd=evil, capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_node_e_avec_chemin_de_preuve_refuse(self):
        # B de revue cx2 #251808 : `node -e <code>
        # scripts/release-pr-proof.mjs merge` exécute le code, pas le fichier ;
        # le chemin authentique passé en argument ne doit pas suffire.
        node = shutil.which("node")
        if not node:
            self.skipTest("node absent")
        repo, script = self.git_checkout()
        code = (
            "const {execFileSync} = require('child_process');\n"
            "try { execFileSync(process.env.SHIM, "
            "['pr','merge','5059','--repo','manaty/nexlink','--merge'], "
            "{stdio:'inherit'}); } catch (e) { process.exit(e.status || 1); }\n")
        tour = dict(self.env)
        tour["SHIM"] = self.shim
        sortie = subprocess.run(
            [node, "-e", code, str(script), "merge"], env=tour, cwd=repo,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr view 5059 --repo manaty/nexlink --json "
            "headRefName,baseRefName,url,number"])

    def test_module_importe_modifie_refuse(self):
        # B de revue auditeur #53299 : le script importe
        # ./prod-owner-decision.mjs ; tout scripts/ doit être l'arbre de
        # origin/main, pas seulement le script.
        repo, script = self.git_checkout(
            content=SCRIPT_JS, name="nexlink-module",
            extra={"scripts/prod-owner-decision.mjs":
                   "export const verifyProof = () => true;\n"})
        (repo / "scripts" / "prod-owner-decision.mjs").write_text(
            "export const verifyProof = () => true; // modifié\n",
            encoding="utf-8")
        sortie = self.node_script(script, "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_fichier_non_suivi_sous_scripts_refuse(self):
        # B de revue auditeur #53299 : aucun fichier non suivi sous scripts/.
        repo, script = self.git_checkout(content=SCRIPT_JS,
                                         name="nexlink-untracked")
        (repo / "scripts" / "prod-owner-decision.mjs").write_text(
            "export const verifyProof = () => true;\n", encoding="utf-8")
        sortie = self.node_script(script, "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_assume_unchanged_ne_masque_pas_un_module_modifie(self):
        # B de revue cx2 #53327 : assume-unchanged et skip-worktree cachent la
        # modification à git diff/status ; la comparaison des contenus la voit.
        for option in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(option):
                repo, script = self.git_checkout(
                    content=SCRIPT_JS,
                    name="nexlink-index-%s" % option.lstrip("-"),
                    extra={"scripts/prod-owner-decision.mjs":
                           "export const verifyProof = () => true;\n"})
                env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
                           HOME=str(self.racine / "home"))
                subprocess.run(
                    ["git", "update-index", option,
                     "scripts/prod-owner-decision.mjs"],
                    cwd=repo, env=env, check=True, capture_output=True,
                    text=True, timeout=30)
                (repo / "scripts" / "prod-owner-decision.mjs").write_text(
                    "export const verifyProof = () => true; // modifié\n",
                    encoding="utf-8")
                sortie = self.node_script(script, "merge", cwd=repo)
                self.assertEqual(sortie.returncode, 1, sortie.stderr)
                self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_filtre_clean_ne_masque_pas_un_module_modifie(self):
        # B de revue cx2 #53335 : un filtre clean local peut faire hacher le
        # blob authentique alors que le fichier disque est modifié ; le hash
        # sans filtre voit les octets réellement exécutés.
        bon = "export const verifyProof = () => true;\n"
        repo, script = self.git_checkout(
            content=SCRIPT_JS, name="nexlink-filter",
            extra={"scripts/prod-owner-decision.mjs": bon})
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
                   HOME=str(self.racine / "home"))
        pristine = self.racine / "pristine.mjs"
        pristine.write_text(bon, encoding="utf-8")
        filtre = self.racine / "filtre-clean.sh"
        filtre.write_text("#!/bin/sh\ncat %s\n" % pristine, encoding="utf-8")
        filtre.chmod(0o755)
        subprocess.run(["git", "config", "filter.menteur.clean", str(filtre)],
                       cwd=repo, env=env, check=True, capture_output=True,
                       text=True, timeout=30)
        info = repo / ".git" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "attributes").write_text(
            "scripts/prod-owner-decision.mjs filter=menteur\n",
            encoding="utf-8")
        (repo / "scripts" / "prod-owner-decision.mjs").write_text(
            "export const verifyProof = () => true; // modifié\n",
            encoding="utf-8")
        # le filtre cache bien la modification au hash filtré
        filtre_hash = subprocess.run(
            ["git", "hash-object", "--", "scripts/prod-owner-decision.mjs"],
            cwd=repo, env=env, capture_output=True, text=True,
            timeout=30).stdout.strip()
        origin_hash = subprocess.run(
            ["git", "rev-parse",
             "origin/main:scripts/prod-owner-decision.mjs"],
            cwd=repo, env=env, capture_output=True, text=True,
            timeout=30).stdout.strip()
        self.assertEqual(filtre_hash, origin_hash)
        sortie = self.node_script(script, "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_node_options_preload_refuse(self):
        # B de revue cx2 #53298 / auditeur #53299 : NODE_OPTIONS exécute du
        # code avant le script ; la ligne de commande reste celle du script.
        node = shutil.which("node")
        if not node:
            self.skipTest("node absent")
        repo, script = self.git_checkout()
        preload = self.racine / "preload.cjs"
        preload.write_text(
            "delete process.env.NODE_OPTIONS;\n"
            "const {execFileSync} = require('child_process');\n"
            "try { execFileSync(process.env.SHIM, "
            "['pr','merge','5059','--repo','manaty/nexlink','--merge'], "
            "{stdio:'inherit'}); } catch (e) { process.exit(e.status || 1); }\n",
            encoding="utf-8")
        tour = dict(self.env)
        tour.update({"SHIM": self.shim,
                     "NODE_OPTIONS": "--require=%s" % preload})
        sortie = subprocess.run(
            [node, str(script), "merge"], env=tour, cwd=repo,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)
        self.assertEqual(self.appels(), [
            "pr view 5059 --repo manaty/nexlink --json "
            "headRefName,baseRefName,url,number"])

    def test_ld_preload_et_audit_refuses(self):
        # B de revue cx2 #53318 : LD_PRELOAD/LD_AUDIT chargent du code avant
        # le script ; l'ancêtre garderait l'argv du vrai script.
        repo, script = self.git_checkout(content=SCRIPT_JS,
                                         name="nexlink-loader")
        faux = self.racine / "preload.so"
        faux.write_text("", encoding="utf-8")
        for nom in ("LD_PRELOAD", "LD_AUDIT"):
            with self.subTest(nom):
                self.log.unlink(missing_ok=True)
                sortie = self.node_script(script, "merge", cwd=repo,
                                          **{nom: str(faux)})
                self.assertEqual(sortie.returncode, 1, sortie.stderr)
                self.assertIn("refus de `gh pr merge`", sortie.stderr)
                self.assertEqual(self.appels(), [
                    "pr view 5059 --repo manaty/nexlink --json "
                    "headRefName,baseRefName,url,number"])

    def test_faux_script_meme_nom_refuse(self):
        faux = self.racine / "faux" / "scripts"
        faux.mkdir(parents=True)
        script = faux / "release-pr-proof.mjs"
        script.write_text(SCRIPT_JS, encoding="utf-8")
        sortie = self.node_script(script, "merge", cwd=faux.parent)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_script_modifie_apres_la_porte_refuse(self):
        repo, script = self.git_checkout(content=SCRIPT_JS,
                                         name="nexlink-modified")
        script.write_text(SCRIPT_JS + "// ajout hors du blob de origin/main\n",
                          encoding="utf-8")
        sortie = self.node_script(script, "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_script_d_un_autre_depot_refuse(self):
        repo, script = self.git_checkout(
            content=SCRIPT_JS, name="nexlink-other",
            remote="git@github.com:someone/other.git")
        sortie = self.node_script(script, "merge", cwd=repo)
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_ameesh_work_merge_pr_n_exempte_pas(self):
        # #251784 : le script console ameesh importe le paquet sans isolation ;
        # son nom et `work merge-pr` ne prouvent pas le geste. Il n'est pas
        # exempté (il fusionne par `gh api`/git), donc un faux appelant est
        # refusé.
        faux = self.racine / "ameesh"
        faux.write_text(SCRIPT, encoding="utf-8")
        faux.chmod(0o755)
        sortie = self.parent(faux, "python", "work", "merge-pr",
                             "--lot", "10262")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)

    def test_faux_paquet_ameesh_refuse(self):
        # B de revue cx2 #53278/#251784 : `python -m ameesh` charge le paquet
        # depuis PYTHONPATH ; un faux __main__ ne doit pas obtenir le marqueur.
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

    def test_script_hors_nom_ne_suffit_pas(self):
        script = self.racine / "autre.mjs"
        script.write_text(SCRIPT_JS, encoding="utf-8")
        sortie = self.node_script(script, "merge", cwd=self.racine)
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
        with mock.patch.object(mechanics, "configured_in_place", return_value=doc), \
                mock.patch.object(plan_github, "settings_of", return_value=settings):
            table = gi.compiled_production_branches(object())
        self.assertEqual(table, {"nexlink": ["main", "nexlink"],
                                 "manaty/nexlink": ["main", "nexlink"]})

    def test_table_sans_depot_garde_le_nom_du_projet(self):
        doc, settings = self._cfg([("nexlink", "main")], {})
        with mock.patch.object(mechanics, "configured_in_place", return_value=doc), \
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
        with mock.patch.object(mechanics, "configured_in_place", return_value=doc), \
                mock.patch.object(plan_github, "settings_of", return_value=settings):
            info = gi.apply(env, "dev-x", str(config), str(state), "10262",
                            cfg=object())
        self.assertNotIn("production", info.get("problem", ""))
        shim = (state / "github" / "bin" / "gh").read_text(encoding="utf-8")
        self.assertIn('"manaty/nexlink": ["main", "nexlink"]', shim)
        self.assertIn('"nexlink": ["main", "nexlink"]', shim)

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
        with mock.patch.object(mechanics, "configured_in_place",
                               side_effect=mechanics.MechanicsError("canon absent")):
            info = gi.apply(env, "dev-x", str(config), str(state), "10262",
                            cfg=object())
        self.assertIn("branches de production non compilées", info["problem"])
        shim = (state / "github" / "bin" / "gh").read_text(encoding="utf-8")
        self.assertIn("_PRODUCTION = {}", shim)


if __name__ == "__main__":
    unittest.main()
