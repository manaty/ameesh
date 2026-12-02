# SPDX-License-Identifier: AGPL-3.0-only
"""#9679 : l'image du runner se construit sur un checkout propre de release.

Deux défauts laissaient `docker build .` en échec sur l'arbre d'un tag
(#6877) : le `COPY` du template du pourvoyeur pointait un chemin exclu par
`.dockerignore`, et l'étage roue ne recevait pas les sources de
`[tool.setuptools.data-files]`. Aucune CI ne construisait l'image, donc rien
ne le signalait.

Ces tests ne lancent pas Docker : ils verrouillent la garde statique
(`scripts/garde-dockerfile.py`, qui rejoue `.dockerignore` et les `COPY`),
son passage sur le dépôt réel, et le workflow de construction par release.
Le build réel est fait par `.github/workflows/image-runner.yml` sur le tag.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
GARDE = ROOT / "scripts" / "garde-dockerfile.py"
WORKFLOW = ROOT / ".github" / "workflows" / "image-runner.yml"

SPEC = importlib.util.spec_from_file_location("garde_dockerfile_9679", GARDE)
garde = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = garde
SPEC.loader.exec_module(garde)

#: Dockerfile minimal qui rejoue l'étage roue du vrai Dockerfile.
DOCKERFILE_BASE = """\
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .
"""


def _ecrire(base: pathlib.Path, contenu: dict) -> None:
    for nom, texte in contenu.items():
        chemin = base / nom
        chemin.parent.mkdir(parents=True, exist_ok=True)
        chemin.write_text(texte, encoding="utf-8")


def _pyproject(data_files=()) -> str:
    texte = ('[build-system]\nrequires = ["setuptools>=77"]\n\n'
             '[project]\nname = "ameesh"\nversion = "0.0.0"\n')
    if data_files:
        texte += "\n[tool.setuptools.data-files]\n"
        for destination, motifs in data_files:
            texte += '"%s" = [%s]\n' % (
                destination, ", ".join('"%s"' % motif for motif in motifs))
    return texte


def _depot(base: pathlib.Path, dockerfile: str, dockerignore: str = "",
           data_files=(), fichiers=None) -> pathlib.Path:
    contenu = {
        "Dockerfile": dockerfile,
        ".dockerignore": dockerignore,
        "pyproject.toml": _pyproject(data_files),
        "src/ameesh/__init__.py": "__version__ = '0.0.0'\n",
    }
    contenu.update(fichiers or {})
    _ecrire(base, contenu)
    return base


class GardeCopiesTest(unittest.TestCase):
    """Un COPY ne peut pas pointer un chemin que le contexte n'aura pas."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def verifier(self, dockerfile: str = DOCKERFILE_BASE,
                 dockerignore: str = "", fichiers=None) -> list:
        _depot(self.base, dockerfile, dockerignore, fichiers=fichiers)
        return garde.verifier(self.base, self.base / "Dockerfile")

    def test_copie_d_un_fichier_exclu(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE + "COPY deploy/a.txt /a.txt\n",
            "deploy\n", {"deploy/a.txt": "a\n"})
        self.assertTrue(any("deploy/a.txt" in e and "exclue" in e for e in erreurs),
                        erreurs)

    def test_un_repertoire_parent_exclu_suffit_a_refuser(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE + "COPY deploy/sql/a.sql /a.sql\n",
            "deploy\n", {"deploy/sql/a.sql": "select 1;\n"})
        self.assertTrue(any("deploy/sql/a.sql" in e and "exclue" in e
                            for e in erreurs), erreurs)

    def test_une_exception_reintegre_le_fichier(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE + "COPY deploy/a.txt /a.txt\n",
            "deploy\n!deploy/a.txt\n", {"deploy/a.txt": "a\n"})
        self.assertEqual(erreurs, [])

    def test_source_absente_du_contexte(self):
        erreurs = self.verifier(DOCKERFILE_BASE + "COPY deploy/absente.txt /a\n")
        self.assertTrue(any("introuvable" in e for e in erreurs), erreurs)

    def test_forme_json_et_etage_from(self):
        dockerfile = DOCKERFILE_BASE + (
            'COPY ["deploy/a.txt", "/a.txt"]\n'
            "COPY --from=build /src/pyproject.toml /temoin.toml\n")
        erreurs = self.verifier(dockerfile, "", {"deploy/a.txt": "a\n"})
        self.assertEqual(erreurs, [])


class GardeDataFilesTest(unittest.TestCase):
    """Tout data-file de pyproject.toml arrive dans l'étage qui fait la roue."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def verifier(self, dockerfile: str, dockerignore: str = "",
                 data_files=(), fichiers=None) -> list:
        _depot(self.base, dockerfile, dockerignore, data_files=data_files,
               fichiers=fichiers)
        return garde.verifier(self.base, self.base / "Dockerfile")

    def test_data_file_absent_de_letage_build(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE,
            data_files=[("share/ameesh/sql", ["deploy/sql/a.sql"])],
            fichiers={"deploy/sql/a.sql": "select 1;\n"})
        self.assertTrue(any("deploy/sql/a.sql" in e and "n'est pas copié" in e
                            for e in erreurs), erreurs)

    def test_data_file_copie_avec_son_dossier(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE + "COPY deploy/sql ./deploy/sql\n",
            data_files=[("share/ameesh/sql", ["deploy/sql/a.sql"])],
            fichiers={"deploy/sql/a.sql": "select 1;\n"})
        self.assertEqual(erreurs, [])

    def test_glob_des_data_files(self):
        dockerfile = DOCKERFILE_BASE + "COPY deploy/mise-a-jour ./deploy/mise-a-jour\n"
        erreurs = self.verifier(
            dockerfile,
            data_files=[("share/ameesh/mise-a-jour", ["deploy/mise-a-jour/*.py"])],
            fichiers={"deploy/mise-a-jour/a.py": "a\n",
                      "deploy/mise-a-jour/b.py": "b\n",
                      "deploy/mise-a-jour/notes.md": "pas un data-file\n"})
        self.assertEqual(erreurs, [])

    def test_data_file_exclu_dans_un_dossier_copie(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE + "COPY deploy/sql ./deploy/sql\n",
            "deploy\n!deploy/sql\ndeploy/sql/a.sql\n",
            data_files=[("share/ameesh/sql", ["deploy/sql/a.sql"])],
            fichiers={"deploy/sql/a.sql": "select 1;\n"})
        self.assertTrue(any("deploy/sql/a.sql" in e and "n'est pas copié" in e
                            for e in erreurs), erreurs)

    def test_motif_sans_fichier_est_signale(self):
        erreurs = self.verifier(
            DOCKERFILE_BASE + "COPY deploy/sql ./deploy/sql\n",
            data_files=[("share/ameesh/sql", ["deploy/sql/*.sql"])])
        self.assertTrue(any("ne résout aucun fichier" in e for e in erreurs),
                        erreurs)

    def test_etage_sans_pyproject(self):
        dockerfile = ("FROM python:3.12-slim AS build\n"
                      "WORKDIR /src\nRUN pip wheel .\n")
        erreurs = self.verifier(
            dockerfile,
            data_files=[("share/ameesh/sql", ["deploy/sql/a.sql"])],
            fichiers={"deploy/sql/a.sql": "select 1;\n"})
        self.assertTrue(any("pyproject.toml" in e for e in erreurs), erreurs)


class SemantiqueDockerignoreTest(unittest.TestCase):
    """Les motifs se comportent comme ceux du démon (vérifié sur `docker build`)."""

    def est_ignore(self, texte: str, chemin: str) -> bool:
        motifs = []
        for ligne in texte.splitlines():
            ligne = ligne.strip()
            if not ligne or ligne.startswith("#"):
                continue
            exclut = not ligne.startswith("!")
            if not exclut:
                ligne = ligne[1:]
            motifs.append(garde.Motif(garde._nettoyer(ligne), exclut))
        return garde.est_ignore(chemin, motifs)

    def test_jokers_et_repertoires_parents(self):
        cas = [
            # `*.pyc` ne traverse pas les répertoires ; `**/` oui.
            ("*.pyc", "sub/deep/d.pyc", False),
            ("**/*.pyc", "sub/deep/d.pyc", True),
            # un répertoire exclu emporte son contenu, une exception le rouvre.
            ("sub", "sub/deep/d.pyc", True),
            ("sub\n!sub/c.txt", "sub/c.txt", False),
            ("sub\n!sub/c.txt", "sub/deep/d.pyc", True),
            # une exception de répertoire ne réintroduit pas un secret placé après.
            ("deploy\n!deploy/sql\n**/.env", "deploy/sql/.env", True),
        ]
        for texte, chemin, attendu in cas:
            with self.subTest(texte=texte, chemin=chemin):
                self.assertEqual(self.est_ignore(texte, chemin), attendu)


class DepotReelTest(unittest.TestCase):
    """Le vrai Dockerfile et le vrai pyproject.toml passent la garde."""

    def test_dockerfile_du_depot_coherent(self):
        self.assertEqual(garde.verifier(ROOT, ROOT / "Dockerfile"), [])

    def test_la_garde_echoue_et_le_dit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            _depot(base, DOCKERFILE_BASE + "COPY deploy/a.txt /a\n",
                   "deploy\n", fichiers={"deploy/a.txt": "a\n"})
            resultat = subprocess.run(
                [sys.executable, str(GARDE), "--repo", str(base)],
                text=True, capture_output=True)
        self.assertEqual(resultat.returncode, 1, resultat)
        self.assertIn("garde Dockerfile :", resultat.stderr)
        self.assertIn("deploy/a.txt", resultat.stderr)


class WorkflowReleaseTest(unittest.TestCase):
    """La construction de release est automatique, étroite et sans publication."""

    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_declenche_sur_release_publiee_et_a_la_main(self):
        self.assertIn("on:\n  release:\n    types: [published]\n", self.text)
        self.assertIn("  workflow_dispatch:\n", self.text)
        self.assertNotIn("pull_request", self.text)
        self.assertNotIn("\n  push:", self.text)

    def test_garde_avant_le_build(self):
        self.assertIn("run: python3 scripts/garde-dockerfile.py", self.text)
        self.assertLess(self.text.index("scripts/garde-dockerfile.py"),
                        self.text.index("docker build"))

    def test_construit_le_dockerfile_racine(self):
        self.assertIn("docker build --platform linux/amd64 -t \"$image\" .",
                      self.text)
        self.assertIn("-s /etc/ameesh/pod-provisioner/template.yaml",
                      self.text)
        self.assertIn("share/ameesh", self.text)

    def test_refs_autorisees(self):
        self.assertIn("refs/tags/v*)", self.text)
        self.assertIn("refs/heads/main)", self.text)
        self.assertIn('git status --porcelain', self.text)

    def test_fourche_ignoree_et_runner_auto_heberge(self):
        self.assertIn("github.repository == 'manaty/ameesh'", self.text)
        self.assertIn("runs-on: [self-hosted, linux, ameesh-ci]", self.text)
        self.assertIn("timeout-minutes: 45", self.text)

    def test_aucune_publication(self):
        for interdit in ("docker push", "packages: write", "registry",
                         "secrets.GITHUB_TOKEN", "GHCR"):
            self.assertNotIn(interdit, self.text)


if __name__ == "__main__":
    unittest.main()
