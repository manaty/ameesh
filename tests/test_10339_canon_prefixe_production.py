# SPDX-License-Identifier: AGPL-3.0-only
"""#10339 — la table des branches de production lit un canon en sous-répertoire.

Constat Contoso (manaty/ameesh#7426, 2026-12-12) : quand le canon appliqué vit sous
un sous-répertoire Git (`Source.prefix`, cas `home` → `ameesh/`),
`mechanics.configured` refuse et `github_identity.apply` laissait le `gh`
généré avec une table de production vide : le refus `release/*` vers la
production était silencieusement inactif.

La table lit donc le document du préfixe par `mechanics.configured_in_place` ;
les autres consommateurs gardent le refus de `configured` (leur échec est le
refus, celui de la garde de fusion serait une autorisation silencieuse). Un
document absent sous le préfixe laisse la table vide **et** le dit dans
`problem` : jamais le document voisin de la racine, jamais une branche devinée.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import canon, github_identity as gi, mechanics
from ameesh.modules.dev import plan_github

from .test_10262_release_merge_guard import FAUX_GH, RELEASE
from .test_l1616_mechanics import MECHANICS, _Repo

#: le cas Contoso : le canon est sous `ameesh/`, `nexlink` déclare sa production,
#: `ameesh` déclare `production: none` (canon §14).
PRODUCTION = """projects:
  nexlink:
    production:
      branch: main
  ameesh:
    production: none
"""
DOC = MECHANICS.replace("projects: {}", PRODUCTION)
REPOS = {"nexlink": "manaty/nexlink", "ameesh": "manaty/ameesh"}


def _settings():
    return SimpleNamespace(repo_for=lambda project: REPOS.get(project))


def _source(repo: str, commit: str, prefix: str):
    return SimpleNamespace(mode="git", repo=repo, commit=commit, prefix=prefix)


def _canon(repo: str, commit: str, prefix: str):
    return SimpleNamespace(sources=[_source(repo, commit, prefix)])


class Base(unittest.TestCase):
    def setUp(self):
        self.racine = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.racine, True)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mechanics._CONFIGURED.clear()
        self.addCleanup(mechanics._CONFIGURED.clear)
        self.config = self.racine / "config"
        self.state = self.racine / "state"
        self.bin = self.racine / "bin"
        for dossier in (self.config, self.state, self.bin):
            dossier.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAUX_GH, encoding="utf-8")
        gh.chmod(0o755)
        self.env = {"PATH": str(self.bin) + ":/usr/bin:/bin"}
        self.shim = self.state / "github" / "bin" / "gh"

    def repo(self, path: str | None = "ameesh/processus/mecanique.yaml",
             text: str = DOC) -> tuple[_Repo, str]:
        """Un dépôt minimal : le document du canon, à `path` seulement."""
        repo = _Repo(self.tmp.name, mechanics_text=None)
        if path is not None:
            repo.write(path, text)
        return repo, repo.commit("canon")

    def applied(self, *canons):
        patch = mock.patch.object(canon, "load_configured",
                                  return_value=list(canons))
        patch.start()
        self.addCleanup(patch.stop)

    def apply(self) -> dict:
        with mock.patch.object(plan_github, "settings_of",
                               return_value=_settings()):
            return gi.apply(self.env, "dev-x", str(self.config),
                            str(self.state), "10339", cfg=object())

    def run_shim(self, *args: str) -> subprocess.CompletedProcess:
        tour = dict(self.env, FAKE_LOG=str(self.racine / "appels.log"),
                    FAKE_VIEW=RELEASE, FAKE_VIEW_RC="0", FAKE_VIEW_ERR="")
        return subprocess.run([str(self.shim), *args], env=tour,
                              capture_output=True, text=True, timeout=60)


class ReaderTest(Base):
    def test_load_global_lit_le_document_du_prefixe(self):
        repo, head = self.repo()
        document = mechanics.load_global(repo.root, head, prefix="ameesh")
        self.assertEqual({item.name for item in document.overrides},
                         {"ameesh", "nexlink"})
        # rien à la racine : le lecteur sans préfixe ne lit pas un voisin
        with self.assertRaises(mechanics.MechanicsAbsent):
            mechanics.load_global(repo.root, head)

    def test_configured_refuse_toujours_le_prefixe(self):
        repo, head = self.repo()
        self.applied(_canon(repo.root, head, "ameesh"))
        with self.assertRaises(mechanics.MechanicsError) as caught:
            mechanics.configured(object())
        self.assertIn("sub-directory", str(caught.exception))

    def test_prefixe_invalide_refuse(self):
        repo, head = self.repo()
        for prefix in ("/ameesh", "ameesh/../autre", "ameesh//canon", "ameesh/"):
            with self.subTest(prefix), self.assertRaises(mechanics.MechanicsError):
                mechanics.load_global(repo.root, head, prefix=prefix)

    def test_prefixe_avec_espaces_lit_le_document_exact(self):
        # B de revue ameesh-cx2 #53849 : `ameesh ` et `ameesh` sont deux
        # répertoires ; un préfixe réduit lirait le voisin sans le dire.
        voisin = DOC.replace("branch: main", "branch: prod-voisin")
        espace = DOC.replace("branch: main", "branch: prod-espace")
        repo = _Repo(self.tmp.name, mechanics_text=None)
        repo.write("ameesh /processus/mecanique.yaml", DOC)
        repo.write("ameesh/processus/mecanique.yaml", voisin)
        repo.write(" /processus/mecanique.yaml", espace)
        head = repo.commit("canon")

        def production(prefix):
            document = mechanics.load_global(repo.root, head, prefix=prefix)
            return next(item.production_branch for item in document.overrides
                        if item.name == "nexlink")

        self.assertEqual(production("ameesh "), "main")
        self.assertEqual(production("ameesh"), "prod-voisin")
        self.assertEqual(production(" "), "prod-espace")


class TableTest(Base):
    def test_table_compilee_sous_prefixe(self):
        repo, head = self.repo()
        self.applied(_canon(repo.root, head, "ameesh"))
        with mock.patch.object(plan_github, "settings_of",
                               return_value=_settings()):
            table = gi.compiled_production_branches(object())
        self.assertEqual(table, {"nexlink": ["main", "nexlink"],
                                 "manaty/nexlink": ["main", "nexlink"]})

    def test_canon_a_la_racine_inchange(self):
        repo, head = self.repo(path="processus/mecanique.yaml")
        self.applied(_canon(repo.root, head, ""))
        with mock.patch.object(plan_github, "settings_of",
                               return_value=_settings()):
            table = gi.compiled_production_branches(object())
        self.assertEqual(table, {"nexlink": ["main", "nexlink"],
                                 "manaty/nexlink": ["main", "nexlink"]})
        self.assertEqual({item.name for item in mechanics.configured(object()).overrides},
                         {"ameesh", "nexlink"})

    def test_apply_compile_la_table_sous_prefixe(self):
        repo, head = self.repo()
        self.applied(_canon(repo.root, head, "ameesh"))
        info = self.apply()
        self.assertNotIn("production", info.get("problem", ""))
        self.assertIn('"manaty/nexlink": ["main", "nexlink"]',
                      self.shim.read_text(encoding="utf-8"))

    def test_prefixe_sans_document_table_vide_et_problem(self):
        # le document de la racine déclare une AUTRE branche : le préfixe n'en
        # a pas, donc la table reste vide et `problem` nomme le document absent
        racine_doc = DOC.replace("branch: main", "branch: prod-root")
        repo, head = self.repo(path="processus/mecanique.yaml", text=racine_doc)
        self.applied(_canon(repo.root, head, "ameesh"))
        info = self.apply()
        self.assertIn("branches de production non compilées", info["problem"])
        self.assertIn("ameesh/processus/mecanique.yaml", info["problem"])
        self.assertIn("absent", info["problem"])
        shim = self.shim.read_text(encoding="utf-8")
        self.assertIn("_PRODUCTION = {}", shim)
        self.assertNotIn("prod-root", shim)

    def test_shim_genere_refuse_release_vers_la_production(self):
        repo, head = self.repo()
        self.applied(_canon(repo.root, head, "ameesh"))
        self.apply()
        sortie = self.run_shim("pr", "merge", "5059", "--repo",
                               "manaty/nexlink", "--merge")
        self.assertEqual(sortie.returncode, 1, sortie.stderr)
        self.assertIn("refus de `gh pr merge`", sortie.stderr)
        self.assertIn("release/11do", sortie.stderr)
        self.assertIn("branche de production main", sortie.stderr)
        self.assertEqual(
            (self.racine / "appels.log").read_text(encoding="utf-8").splitlines(),
            ["pr view 5059 --repo manaty/nexlink --json "
             "headRefName,baseRefName,url,number"])


if __name__ == "__main__":
    unittest.main()
