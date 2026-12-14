# SPDX-License-Identifier: AGPL-3.0-only
"""#10517 : une recomposition ne perd pas les corrections en avant du pilote.

Constat h-20261214-16 : la recomposition sur une cible avancée reprend chaque
unité à sa source composée ; f6da0c18, posé en avant sur la branche du porteur
par le pilote, a disparu en 7525f09f. `forward_commits` nomme ces commits
(ni fusion, ni pliage du contrat, ni manifeste seul, absents de la base) et la
recomposition refuse tant que `--drop-forward` ne les abandonne pas.
"""
from __future__ import annotations

import pathlib
import subprocess
import tempfile
import unittest

from tests.test_3807_paquet_auto import paquet_auto


def git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True).stdout.strip()


class ForwardCommitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self.tmp.name)
        git(self.repo, "init", "-q", "-b", "main")
        self.commit("a.txt", "a", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "-b", "lot", self.base)
        self.commit("lot.txt", "lot", "lot")
        git(self.repo, "checkout", "-q", "-b", "paquet", self.base)
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "merge",
            "-q", "--no-ff", "-m", "composition : #1 x\n\nameesh-work: 1", "lot")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, path: str, text: str, subject: str) -> str:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        git(self.repo, "add", "--", path)
        git(self.repo, "commit", "-q", "-m", subject)
        return git(self.repo, "rev-parse", "HEAD")

    def forward(self, base: str | None = None):
        head = git(self.repo, "rev-parse", "paquet")
        return paquet_auto.forward_commits(self.repo, base or self.base, head)

    def test_unites_seules_rien_en_avant(self):
        self.assertEqual(self.forward(), [])

    def test_correction_du_pilote_nommee(self):
        sha = self.commit("tests/parts/durees.json", "{}", "#10514 : peser")
        self.assertEqual(self.forward(), [(sha, "#10514 : peser")])

    def test_commits_du_composeur_ignores(self):
        self.commit("%s/%sh-1.md" % (paquet_auto.MANIFEST_DIR,
                                      paquet_auto.MANIFEST_PREFIX),
                    "m", "paquet h-1 : manifeste")
        self.commit("docs/contrat.md", "c",
                    paquet_auto.CONTRACT_FOLD_SUBJECT + "v2 (#1)")
        self.assertEqual(self.forward(), [])

    def test_correction_fusionnee_nommee(self):
        # B #54805/#54806 : une branche corrective fusionnée (--no-ff) sur le
        # paquet n'est ni sur la première parente ni un commit simple.
        git(self.repo, "checkout", "-q", "-b", "correction", self.base)
        self.commit("fix.txt", "fix", "correctif")
        git(self.repo, "checkout", "-q", "paquet")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "fusion du correctif",
            "correction")
        merge = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.forward(), [(merge, "fusion du correctif")])

    def test_mise_a_jour_depuis_la_cible_ignoree(self):
        git(self.repo, "checkout", "-q", "main")
        self.commit("cible.txt", "c", "cible avancée")
        new_base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "paquet")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "mise à jour", "main")
        self.assertEqual(self.forward(new_base), [])

    def test_resolution_de_conflit_sur_mise_a_jour_nommee(self):
        # B #54810/#54811 : la résolution n'existe que dans la fusion.
        git(self.repo, "checkout", "-q", "main")
        self.commit("lot.txt", "cible", "cible touche lot.txt")
        new_base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "paquet")
        # conflit attendu (rc 1) : identité explicite, sans quoi un hôte
        # sans identité git refuse la fusion avant de l'ouvrir
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t",
                        "-c", "user.email=t@t", "merge", "-q", "--no-ff", "main"],
                       capture_output=True)
        self.commit("lot.txt", "résolu", "mise à jour, conflit résolu")
        merge = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(len(git(self.repo, "rev-list", "--parents", "-n1",
                                 merge).split()), 3)
        self.assertEqual(self.forward(new_base),
                         [(merge, "mise à jour, conflit résolu")])

    def test_fusion_avec_trailer_amendee_nommee(self):
        (self.repo / "amende.txt").write_text("x", encoding="utf-8")
        git(self.repo, "add", "amende.txt")
        git(self.repo, "commit", "-q", "--amend", "--no-edit")
        merge = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.forward(), [(merge, "composition : #1 x")])

    def test_correction_deja_sur_la_cible_ignoree(self):
        self.commit("fix.txt", "fix", "correctif")
        git(self.repo, "checkout", "-q", "main")
        self.commit("fix.txt", "fix", "correctif repris sur la cible")
        new_base = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.forward(new_base), [])


if __name__ == "__main__":
    unittest.main()
