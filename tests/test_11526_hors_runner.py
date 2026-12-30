# SPDX-License-Identifier: AGPL-3.0-only
"""#11526 — paquet-horaire lancé hors de `ameesh role run`.

Deux témoins : `paquet-compose` fusionne dans un HOME sans identité git (ni
`GIT_*` ni `user.*`), et le `gh` généré trouve le vrai gh par le PATH quand
`AMEESH_GH_REAL` est vide, sans se rappeler lui-même. Aucune base, aucun réseau.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

from ameesh import github_identity

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "paquet-compose.py"


def bare_env(home: pathlib.Path) -> dict:
    """Un environnement sans aucune identité git : HOME vide, config globale
    et système neutralisées, aucune variable `GIT_*`."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") and k != "AGENT_MAIL_NAME"}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return env


class ComposeSansIdentiteTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="compose-11526-")
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        (root / "home").mkdir()
        self.env = bare_env(root / "home")
        self.repo = root / "paquet"
        self.repo.mkdir()
        # le banc pose ses propres commits par l'environnement, jamais par
        # `user.*` : le dépôt reste sans identité configurée
        seed = dict(self.env, GIT_AUTHOR_NAME="banc", GIT_COMMITTER_NAME="banc",
                    GIT_AUTHOR_EMAIL="banc@example.invalid",
                    GIT_COMMITTER_EMAIL="banc@example.invalid")
        for args in (("init", "-q", "-b", "main"),
                     ("config", "commit.gpgsign", "false"),
                     ("commit", "-q", "--allow-empty", "-m", "base"),
                     ("switch", "-q", "-c", "lot/7"),
                     ("commit", "-q", "--allow-empty", "-m", "#7"),
                     ("switch", "-q", "main")):
            subprocess.run(["git", "-C", str(self.repo), *args], env=seed,
                           check=True, capture_output=True)

    def compose(self, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo),
             "--lot", "7", "--source", "lot/7"],
            env=env, capture_output=True, text=True)

    def committer(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), "show", "-s", "--format=%cn <%ce>"],
            env=self.env, capture_output=True, text=True).stdout.strip()

    def test_fusion_dans_un_home_sans_identite(self) -> None:
        proc = self.compose(dict(self.env, AGENT_MAIL_NAME="pilote-x"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("identity unknown", proc.stderr)
        self.assertEqual(self.committer(), "pilote-x <pilote-x@ameesh.invalid>")

    def test_identite_de_session_prime(self) -> None:
        env = dict(self.env, GIT_COMMITTER_NAME="session",
                   GIT_COMMITTER_EMAIL="session@ameesh.invalid",
                   GIT_AUTHOR_NAME="session",
                   GIT_AUTHOR_EMAIL="session@ameesh.invalid")
        proc = self.compose(env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.committer(), "session <session@ameesh.invalid>")


class ShimSansReelTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="shim-11526-")
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        real = self.bin / "gh"
        real.write_text("#!/bin/sh\necho vrai \"$@\"\n")
        real.chmod(0o755)
        self.shim_dir = root / "shim"
        self.shim = github_identity.write_shim(str(self.shim_dir),
                                               python=sys.executable)
        self.env = dict(os.environ, AMEESH_GITHUB_STATE=str(root / "state"),
                        PYTHONPATH=str(REPO / "src"),
                        AMEESH_GITHUB_PRIORITY="gate")
        self.env.pop(github_identity.ENV_JOURNAL, None)

    def run_shim(self, path: str, cwd: str | None = None,
                 **extra) -> subprocess.CompletedProcess:
        env = dict(self.env, PATH=path, **extra)
        return subprocess.run([self.shim, "--version"], env=env, cwd=cwd,
                              capture_output=True, text=True, timeout=30)

    def test_reel_vide_resolu_par_le_path(self) -> None:
        path = os.pathsep.join([str(self.shim_dir), str(self.bin),
                                os.environ.get("PATH", os.defpath)])
        proc = self.run_shim(path, **{github_identity.ENV_REAL: ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "vrai --version")

    def test_reel_absent_resolu_par_le_path(self) -> None:
        self.env.pop(github_identity.ENV_REAL, None)
        path = os.pathsep.join([str(self.shim_dir), str(self.bin),
                                os.environ.get("PATH", os.defpath)])
        proc = self.run_shim(path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "vrai --version")

    def test_seul_le_shim_au_path_refuse_sans_boucle(self) -> None:
        proc = self.run_shim(str(self.shim_dir), **{github_identity.ENV_REAL: ""})
        self.assertEqual(proc.returncode, 127)
        self.assertIn("vrai gh introuvable", proc.stderr)

    def test_seul_le_shim_au_path_depuis_son_dossier(self) -> None:
        # relecture mty-amh-impl-11 : `which(path="")` cherchait dans le
        # dossier courant et relançait le shim sans fin
        proc = self.run_shim(str(self.shim_dir), cwd=str(self.shim_dir),
                             **{github_identity.ENV_REAL: ""})
        self.assertEqual(proc.returncode, 127)
        self.assertIn("vrai gh introuvable", proc.stderr)

    def test_lien_vers_le_shim_ecarte(self) -> None:
        alias = self.shim_dir.parent / "alias"
        alias.mkdir()
        (alias / "gh").symlink_to(self.shim)
        path = os.pathsep.join([str(alias), str(self.bin)])
        proc = self.run_shim(path, **{github_identity.ENV_REAL: ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "vrai --version")


if __name__ == "__main__":
    unittest.main()
