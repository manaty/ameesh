# SPDX-License-Identifier: AGPL-3.0-only
"""#10721 — roadmap changée par le paquet ET par la coupure (#10414).

Constat : PR #7788 (run `main` 49934798200, 614 min) et #7794 rejouaient la
suite complète (`landing_touched_by_packet`) parce que le paquet changeait
`site/docs/roadmap.md` pendant que la coupure y ajoutait sa ligne générée.
La preuve stricte, limitée à ce fichier : `roadmap_release.insert(base, L)`
rend exactement l'ancienne `main` et `insert(tête, L)` exactement le commit
poussé, fichiers ordinaires 100644, marqueurs uniques. Tout autre écart, ou
tout autre fichier touché des deux côtés, garde la suite complète.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


landing_10414 = _load("test_10414_for_10721",
                      "tests/test_10414_qualified_tree_landing.py")
qualified = landing_10414.qualified
Depot = landing_10414.Depot

ROADMAP = "site/docs/roadmap.md"
BEGIN = "<!-- generated releases: begin -->"
END = "<!-- generated releases: end -->"
PAGE = ("# Roadmap\n\nIntro.\n\n" + BEGIN + "\n"
        "- **v0.9.0** (2026-12-14): +1 internal lots.\n"
        "- **v1.0.0** (2026-12-15): +1 internal lots.\n" + END
        + "\n\n## In progress\n\n- a\n")
LINE = "- **v1.0.1** (2026-12-16): +2 internal lots.\n"


def landed(page: str, line: str = LINE) -> str:
    return page.replace(END, line + END, 1)


class RoadmapLandingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.depot = Depot(self.tmp.name)
        self.depot.write(ROADMAP, PAGE)
        self.depot.base = self.depot.commit("roadmap")

    def blob(self, oid: str) -> bytes:
        return subprocess.run(["git", "-C", self.depot.root, "cat-file",
                               "blob", oid], check=True, capture_output=True,
                              env=self.depot.env).stdout

    def packet(self, page: str, *, chmod: bool = False) -> str:
        self.depot.git("checkout", "-q", "-b", "integration/p", self.depot.base)
        self.depot.write("src/b.py", "B = 2\n")
        self.depot.write(ROADMAP, page)
        if chmod:
            self.depot.executable(ROADMAP)
        head = self.depot.commit("#1 : lot du paquet")
        self.depot.git("checkout", "-q", "main")
        return head

    def landing(self, page: str = PAGE, line: str = LINE, version="1.0.1"):
        return self.depot.landing(version=version,
                                  extra={ROADMAP: landed(page, line)})

    def between(self, sha: str, head: str, blob=True):
        return qualified.landing_between(self.depot.git, sha, head,
                                         blob=self.blob if blob else None)

    def refus(self, sha: str, head: str, blob=True) -> str:
        with self.assertRaises(qualified.ProofError) as ctx:
            self.between(sha, head, blob)
        return str(ctx.exception)

    def test_paquet_et_coupure_sur_la_roadmap_reutilise(self):
        # même forme que #7788 : le paquet change une ligne générée existante
        # et le texte hors bloc ; la coupure ajoute sa ligne à la fin du bloc
        page = PAGE.replace("(2026-12-14): +1", "(2026-12-14): +3").replace(
            "- a\n", "- a\n- b\n")
        head = self.packet(page)
        landing = self.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.depot.git("show", sha + ":" + ROADMAP) + "\n",
                         landed(page))
        self.assertEqual(self.between(sha, head), [landing])

    def test_sans_lecteur_brut_la_suite_reste_due(self):
        head = self.packet(PAGE.replace("Intro.", "Intro 2."))
        self.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head, blob=False),
                         "landing_touched_by_packet")

    def test_resolution_qui_altere_la_roadmap(self):
        # le diff tête -> poussé n'est plus une seule ligne générée ajoutée
        page = PAGE.replace("Intro.", "Intro 2.")
        head = self.packet(page)
        self.landing()
        sha = self.depot.merge(head, tweak={ROADMAP: landed(page) + "x\n"})
        self.assertEqual(self.refus(sha, head), "landing_not_roadmap")

    def test_resolution_qui_place_la_ligne_ailleurs(self):
        # une seule ligne générée ajoutée, mais pas là où `insert` la met :
        # l'égalité exacte manque, la suite reste due
        page = PAGE.replace("Intro.", "Intro 2.")
        head = self.packet(page)
        self.landing()
        ailleurs = page.replace(BEGIN + "\n", BEGIN + "\n" + LINE, 1)
        sha = self.depot.merge(head, tweak={ROADMAP: ailleurs})
        self.assertEqual(self.refus(sha, head), "landing_not_reproduced")

    def test_coupure_hors_fin_de_bloc(self):
        # la coupure n'a pas inséré sa ligne comme `insert` (début du bloc)
        head = self.packet(PAGE.replace("Intro.", "Intro 2."))
        self.depot.landing(extra={ROADMAP: PAGE.replace(
            BEGIN + "\n", BEGIN + "\n" + LINE, 1)})
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head), "roadmap_not_one_line")

    def test_resolution_qui_perd_la_ligne_generee(self):
        page = PAGE.replace("Intro.", "Intro 2.")
        head = self.packet(page)
        self.landing()
        sha = self.depot.merge(head, tweak={ROADMAP: page})
        self.assertEqual(self.refus(sha, head), "landing_not_reproduced")

    def test_roadmap_hors_mode_ordinaire(self):
        head = self.packet(PAGE.replace("Intro.", "Intro 2."), chmod=True)
        self.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head), "roadmap_not_regular")

    def test_marqueur_duplique_par_le_paquet(self):
        head = self.packet(PAGE + "\n" + END + "\n")
        self.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head), "roadmap_markers")

    def test_paquet_qui_porte_deja_la_version(self):
        # le paquet porte une autre ligne pour la même version : `insert`
        # refuse (ambiguïté), la suite reste due
        other = "- **v1.0.1** (2026-12-16): +9 internal lots.\n"
        head = self.packet(PAGE.replace(BEGIN + "\n", BEGIN + "\n" + other, 1))
        self.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head), "roadmap_not_insertable")

    def test_deux_lignes_de_coupure(self):
        head = self.packet(PAGE.replace("Intro.", "Intro 2."))
        self.landing()
        line2 = "- **v1.0.2** (2026-12-16): +1 internal lots.\n"
        self.depot.landing(version="1.0.2",
                           message=landing_10414.RELEASE.replace("1.0.1",
                                                                 "1.0.2"),
                           extra={ROADMAP: landed(landed(PAGE), line2)})
        sha = self.depot.merge(head)
        # deux lignes ajoutées : refus dès le delta tête -> poussé
        self.assertEqual(self.refus(sha, head), "landing_not_roadmap")

    def test_autre_fichier_touche_des_deux_cotes_reste_refuse(self):
        # la règle ne change pas hors de la roadmap (#10414)
        self.depot.git("checkout", "-q", "-b", "integration/p", self.depot.base)
        self.depot.write("pyproject.toml",
                         "# entête\n" + landing_10414.PYPROJECT)
        head = self.depot.commit("#4 : pyproject dans le paquet")
        self.depot.git("checkout", "-q", "main")
        self.landing()
        sha = self.depot.merge(head)
        self.assertEqual(self.refus(sha, head), "landing_touched_by_packet")

    def test_decide_passe_le_lecteur_brut(self):
        source = (REPO / "scripts/ci/qualified-tree.py").read_text(
            encoding="utf-8")
        self.assertIn("landing_between(git, sha, head,\n", source)
        self.assertIn("blob=_blob", source)


if __name__ == "__main__":
    unittest.main()
