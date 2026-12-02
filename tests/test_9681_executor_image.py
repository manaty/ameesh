# SPDX-License-Identifier: AGPL-3.0-only
"""#9681 : l'image exécuteur se construit sur un checkout propre de release.

L'étage roue de `deploy/executor-image/Containerfile` ne recevait pas les
sources de `[tool.setuptools.data-files]` de pyproject.toml : sur un checkout
propre, `pip wheel .` échoue (« can't copy ... doesn't exist or not a regular
file ») et l'image ne peut plus être publiée. Le défaut était latent parce que
l'arbre de travail local contient ces fichiers, que le contexte de construction
n'envoie pas.

Ces tests ne lancent pas Docker : ils verrouillent la garde statique de #9679
étendue au Containerfile, son passage par défaut sur les deux fichiers de
construction publiés, et le fait que le workflow de publication la lance avant
le build. Le build réel est fait par `.github/workflows/image-executor.yml`.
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
CONTAINERFILE = ROOT / "deploy" / "executor-image" / "Containerfile"
WORKFLOW = ROOT / ".github" / "workflows" / "image-executor.yml"

SPEC = importlib.util.spec_from_file_location("garde_dockerfile_9681", GARDE)
garde = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = garde
SPEC.loader.exec_module(garde)

#: L'étage roue du Containerfile avant #9681 : il ne copie que pyproject.toml,
#: README.md, LICENSE et src/. C'est l'arbre que la garde doit refuser.
ETAGE_ROUE_AVANT = """\
FROM node:22-bookworm-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN set -eux; \\
    python3 -m venv /opt/build; \\
    /opt/build/bin/pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .
"""

#: Même étage, corrigé : les trois répertoires de data-files sont copiés.
ETAGE_ROUE_CORRIGE = ETAGE_ROUE_AVANT.replace(
    "COPY src ./src\n",
    "COPY src ./src\n"
    "COPY deploy/mise-a-jour ./deploy/mise-a-jour\n"
    "COPY deploy/postgres ./deploy/postgres\n"
    "COPY deploy/sql ./deploy/sql\n")

PYPROJECT = """\
[build-system]
requires = ["setuptools>=77"]

[project]
name = "ameesh"
version = "0.0.0"

[tool.setuptools.data-files]
"share/ameesh/mise-a-jour" = ["deploy/mise-a-jour/*.py"]
"share/ameesh/sql" = ["deploy/sql/a.sql"]
"""


def _ecrire_depot(base: pathlib.Path, dockerfile: str,
                  containerfile: str | None = None) -> None:
    contenu = {
        "Dockerfile": dockerfile,
        "pyproject.toml": PYPROJECT,
        "README.md": "readme\n",
        "LICENSE": "license\n",
        "src/ameesh/__init__.py": "__version__ = '0.0.0'\n",
        "deploy/mise-a-jour/a.py": "a\n",
        "deploy/postgres/enroler-identites.py": "a\n",
        "deploy/sql/a.sql": "select 1;\n",
    }
    if containerfile is not None:
        contenu["deploy/executor-image/Containerfile"] = containerfile
    for nom, texte in contenu.items():
        chemin = base / nom
        chemin.parent.mkdir(parents=True, exist_ok=True)
        chemin.write_text(texte, encoding="utf-8")


class GardeContainerfileTest(unittest.TestCase):
    """La garde couvre l'étage roue de l'image exécuteur, rouge avant #9681."""

    def test_les_deux_fichiers_de_construction_du_depot_sont_coherents(self):
        for fichier in (ROOT / "Dockerfile", CONTAINERFILE):
            with self.subTest(fichier=str(fichier)):
                self.assertEqual(garde.verifier(ROOT, fichier), [])

    def test_etage_roue_non_corrige_est_rouge(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            _ecrire_depot(base, ETAGE_ROUE_AVANT)
            erreurs = garde.verifier(base, base / "Dockerfile")
        self.assertTrue(any("deploy/mise-a-jour/a.py" in e
                            and "n'est pas copié" in e for e in erreurs),
                        erreurs)
        self.assertTrue(any("deploy/sql/a.sql" in e
                            and "n'est pas copié" in e for e in erreurs),
                        erreurs)

    def test_etage_roue_corrige_est_vert(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            _ecrire_depot(base, ETAGE_ROUE_CORRIGE)
            erreurs = garde.verifier(base, base / "Dockerfile")
        self.assertEqual(erreurs, [])


class GardeParDefautTest(unittest.TestCase):
    """Sans --dockerfile, la garde vérifie le Dockerfile ET le Containerfile."""

    def _executer(self, base: pathlib.Path) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(GARDE), "--repo", str(base)],
                              text=True, capture_output=True)

    def test_rouge_sur_un_containerfile_non_corrige(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            _ecrire_depot(base, ETAGE_ROUE_CORRIGE, ETAGE_ROUE_AVANT)
            resultat = self._executer(base)
        self.assertEqual(resultat.returncode, 1, resultat)
        self.assertIn("garde deploy/executor-image/Containerfile :",
                      resultat.stderr)
        self.assertIn("deploy/sql/a.sql", resultat.stderr)
        self.assertNotIn("garde Dockerfile :", resultat.stderr)

    def test_vert_quand_les_deux_sont_corriges(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            _ecrire_depot(base, ETAGE_ROUE_CORRIGE, ETAGE_ROUE_CORRIGE)
            resultat = self._executer(base)
        self.assertEqual(resultat.returncode, 0, resultat)
        self.assertIn("Dockerfile", resultat.stdout)
        self.assertIn("deploy/executor-image/Containerfile", resultat.stdout)


class WorkflowPublicationTest(unittest.TestCase):
    """La publication de l'image exécuteur garde le contexte avant de bâtir."""

    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_garde_avant_le_build(self):
        self.assertIn("run: python3 scripts/garde-dockerfile.py", self.text)
        self.assertLess(self.text.index("scripts/garde-dockerfile.py"),
                        self.text.index("docker build"))

    def test_construit_toujours_le_containerfile_executeur(self):
        self.assertIn("-f deploy/executor-image/Containerfile", self.text)

    def test_atteste_les_data_files_dans_l_image(self):
        self.assertIn("data-files présents", self.text)
        self.assertLess(self.text.index("docker build"),
                        self.text.index("data-files présents"))

    def test_publication_toujours_apres_fusion(self):
        self.assertIn("refs/heads/main)", self.text)
        self.assertNotIn("pull_request", self.text)

    def test_garde_du_containerfile_aussi_sur_limage_du_runner(self):
        # Le Dockerfile du runner lance la même garde par défaut (#9679) :
        # l'extension au Containerfile y est donc déjà active.
        runner = (ROOT / ".github" / "workflows" / "image-runner.yml").read_text(
            encoding="utf-8")
        self.assertIn("run: python3 scripts/garde-dockerfile.py", runner)


if __name__ == "__main__":
    unittest.main()
