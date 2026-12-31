# SPDX-License-Identifier: AGPL-3.0-only
"""#11543 : entretien des checkouts git persistants des runners.

Le diagnostic du 30/12/2026 a prouvé que `.git` des checkouts
(`actions/checkout` laisse `gc.auto=0`) pèse 2,3 à 7,3 GiB par runner, soit
27 à 30 GiB par hôte, et que la rétention n'y touchait jamais : l'entretien
retire les refs de PR mortes et les `tmp_*`, puis lance un gc borné et
espacé, uniquement sur le checkout détenu par le job courant.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import yaml

from .test_5325_ci_disque import disque

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"


class CheckoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name)
        self.root = self.home / "r1"
        self.checkout = self.root / "_work" / "ameesh" / "ameesh"
        self.checkout.mkdir(parents=True)
        (self.root / ".runner").write_text("{}", encoding="utf-8")
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "test")
        (self.checkout / "suivi.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "suivi.txt")
        self._git("commit", "-qm", "base")
        self.head = self._git("rev-parse", "HEAD").stdout.strip()

    def _git(self, *args, check=True):
        return subprocess.run(
            ["git", "-C", str(self.checkout), *args],
            capture_output=True, text=True, check=check,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))

    def _branche_pr(self, nom="refs/remotes/pull/4242/merge", taillee=200_000):
        self._git("checkout", "-qb", "pr-branche", self.head)
        (self.checkout / "gros.bin").write_bytes(os.urandom(taillee))
        self._git("add", "gros.bin")
        self._git("commit", "-qm", "pr")
        oid = self._git("rev-parse", "HEAD").stdout.strip()
        self._git("checkout", "-q", self.head)
        self._git("update-ref", nom, oid)
        self._git("branch", "-qD", "pr-branche")
        return oid

    def _tmp_pack(self, taille=4096):
        dossier = self.checkout / ".git" / "objects" / "pack"
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / "tmp_pack_abandon").write_bytes(b"x" * taille)

    def test_retire_refs_pr_tmp_et_compacte_sans_toucher_le_reste(self):
        oid = self._branche_pr()
        self._git("branch", "locale", self.head)
        self._git("tag", "v-test", self.head)
        self._tmp_pack()
        avant = disque._taille_arbre(self.checkout / ".git")
        resultat = disque._entretenir_checkout(self.checkout)
        self.assertEqual(resultat["etape"], "entretien checkout git")
        self.assertGreater(resultat["libere"], 100_000)
        self.assertLess(disque._taille_arbre(self.checkout / ".git"), avant)
        self.assertEqual(disque._refs_git_mortes(self.checkout), ([], None))
        self.assertFalse((self.checkout / ".git" / "objects" / "pack"
                          / "tmp_pack_abandon").exists())
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), self.head)
        self.assertEqual(self._git("rev-parse", "locale").stdout.strip(), self.head)
        self.assertEqual(self._git("rev-parse", "v-test").stdout.strip(), self.head)
        self.assertEqual((self.checkout / "suivi.txt").read_text(), "base\n")
        self.assertTrue((self.checkout / ".git" / ".ameesh-entretien").is_file())
        self.assertNotEqual(oid, self.head)
        self.assertNotIn("gros.bin",
                         self._git("ls-tree", "-r", "--name-only", self.head).stdout)
        self.assertEqual(self._git("fsck", "--no-progress", "--connectivity-only",
                                   check=False).returncode, 0)

    def test_gc_espace_et_dry_run_ne_modifie_rien(self):
        self._branche_pr()
        premier = disque._entretenir_checkout(self.checkout)
        self.assertIn("gc fait", premier["sortie"])
        self._branche_pr("refs/pull/7/head")
        self._tmp_pack()
        stamp = self.checkout / ".git" / ".ameesh-entretien"
        # Moins de 6 h : refs et tmp partent, pas de nouveau gc, mais le
        # besoin de gc est persisté (`differe`).
        recent = disque._entretenir_checkout(self.checkout, maintenant=time.time() + 60)
        self.assertIn("gc différé", recent["sortie"])
        self.assertEqual(disque._refs_git_mortes(self.checkout), ([], None))
        etat = json.loads(stamp.read_text())
        self.assertTrue(etat["differe"])
        avant_essai = stamp.read_text()
        # Essai : aucune suppression ni écriture (même avec ref morte + gc dû).
        self._branche_pr("refs/pull/9/head")
        self._tmp_pack()
        essai = disque._entretenir_checkout(
            self.checkout, dry_run=True, maintenant=time.time() + 100_000)
        self.assertEqual(essai["libere"], 0)
        self.assertIn("essai", essai["sortie"])
        refs, _ = disque._refs_git_mortes(self.checkout)
        self.assertEqual(len(refs), 1)
        self.assertTrue((self.checkout / ".git" / "objects" / "pack"
                         / "tmp_pack_abandon").exists())
        self.assertEqual(stamp.read_text(), avant_essai)

    def test_gc_differe_persiste_sans_nouvelle_ref_morte(self):
        """B de revue : refs retirées pendant les 6 h, puis plus aucune ref.

        Le besoin de gc est relu dans `.git/ameesh-entretien` : au passage
        suivant (6 h après), un seul pack et zéro objet lâche ne doivent pas
        faire croire que tout est compact.
        """
        self._branche_pr()
        disque._entretenir_checkout(self.checkout)
        stamp = self.checkout / ".git" / ".ameesh-entretien"
        base = json.loads(stamp.read_text())["ts"]
        self._branche_pr("refs/pull/2/head")
        self._git("gc", "--prune=now", "--quiet")
        disque._entretenir_checkout(self.checkout, maintenant=base + 60)
        self.assertTrue(json.loads(stamp.read_text())["differe"])
        self.assertEqual(disque._refs_git_mortes(self.checkout), ([], None))
        with mock.patch.object(disque, "_etat_objets_git", return_value=(1, 0)), \
                mock.patch.object(disque, "_commande_git_longue",
                                  return_value=(0, "", "")) as gc:
            apres = disque._entretenir_checkout(self.checkout,
                                                maintenant=base + 7 * 3600)
        gc.assert_called_once()
        self.assertIn("gc fait", apres["sortie"])
        self.assertFalse(json.loads(stamp.read_text())["differe"])

    def test_verrou_git_present_saute_la_passe(self):
        self._branche_pr()
        (self.checkout / ".git" / "index.lock").write_text("x")
        resultat = disque._entretenir_checkout(self.checkout)
        self.assertIn("verrou git présent", resultat["sortie"])
        refs, _ = disque._refs_git_mortes(self.checkout)
        self.assertEqual(len(refs), 1)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), self.head)

    def test_chemin_hors_runner_ou_lien_refuse(self):
        etranger = self.home / "ailleurs" / "_work" / "a" / "b"
        (etranger / ".git").mkdir(parents=True)
        self.assertIn("racine de runner", disque._verifier_checkout_git(etranger))
        (self.root / "_work" / "x" / ".git").mkdir(parents=True)
        self.assertIn("chemin inattendu",
                      disque._verifier_checkout_git(self.root / "_work" / "x"))
        sans_marker = self.home / "r2" / "_work" / "a" / "b"
        (sans_marker / ".git").mkdir(parents=True)
        self.assertIn(".runner", disque._verifier_checkout_git(sans_marker))
        cible = self.home / "copie.git"
        cible.mkdir()
        self.checkout.joinpath(".git").rename(self.home / "vrai.git")
        self.home.joinpath("vrai.git").rename(self.home / "vrai2.git")
        self.checkout.joinpath(".git").symlink_to(cible)
        self.assertIn("lien", disque._verifier_checkout_git(self.checkout))

    def test_gc_non_conclu_est_rapporte_et_espace(self):
        self._branche_pr()
        with mock.patch.object(disque, "_commande_git_longue",
                               return_value=(124, "", "git : délai dépassé")):
            resultat = disque._entretenir_checkout(self.checkout)
        self.assertIn("gc non conclu", resultat["sortie"])
        stamp = self.checkout / ".git" / ".ameesh-entretien"
        self.assertTrue(stamp.is_file())
        self.assertFalse(json.loads(stamp.read_text())["ok"])
        # La passe suivante avant 6 h ne relance pas un gc lourd.
        with mock.patch.object(disque, "_commande_git_longue") as gc:
            again = disque._entretenir_checkout(self.checkout,
                                                maintenant=time.time() + 60)
        gc.assert_not_called()
        self.assertIn("gc différé", again["sortie"])

    def test_cli_hors_job_ne_fait_rien(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as sortie:
            self.assertEqual(disque.entretien_checkout(), 0)
        self.assertIn("GITHUB_ACTIONS", sortie.getvalue())
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as sortie:
            self.assertEqual(disque.entretien_checkout(), 0)
        self.assertIn("GITHUB_WORKSPACE", sortie.getvalue())

    def test_rapport_complet_montre_les_git(self):
        vus = []

        def faux(cmd, timeout=120):
            vus.append(cmd)
            return 0, "".join("100\t%s\n" % chemin for chemin in cmd[4:]), ""

        with mock.patch.object(disque, "commande", side_effect=faux):
            lignes = disque._du_complet(self.root)
        tailles = dict(lignes)
        etiquette = "git r1/_work/ameesh/ameesh"
        self.assertIn(etiquette, tailles)
        self.assertEqual(tailles[etiquette], 100)


class WorkflowTest(unittest.TestCase):
    def test_entretien_checkout_branche_sur_les_jobs_self_hosted(self):
        texte = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")
        self.assertEqual(texte.count("&entretien_checkout"), 1)
        self.assertIn("python3 scripts/ci-disque.py entretien-checkout", texte)
        donnees = yaml.safe_load(texte)
        for nom in ("psycopg", "psycopg-apres", "psql", "fs-class"):
            etapes = donnees["jobs"][nom]["steps"]
            trouve = [s for s in etapes if isinstance(s, dict)
                      and "entretien-checkout" in str(s.get("run", ""))]
            self.assertEqual(len(trouve), 1, nom)
            self.assertEqual(trouve[0]["if"], "always() && runner.environment == 'self-hosted'")
            self.assertIs(trouve[0]["continue-on-error"], True)
        # Les jobs courts (5–10 min) ne portent pas l'étape : leur plafond
        # ne doit pas dépendre d'un premier gc.
        for nom in ("qualification", "plan-hotes", "plan", "doc-readers",
                    "bilan", "version", "tests", "preflight-n1", "profil-nu"):
            etapes = donnees["jobs"][nom]["steps"]
            self.assertFalse(any(isinstance(s, dict)
                                 and "entretien-checkout" in str(s.get("run", ""))
                                 for s in etapes), nom)
        for fichier in ("image-approve.yml", "image-executor.yml", "image-runner.yml",
                        "menage-disque.yml"):
            donnees = yaml.safe_load((WORKFLOWS / fichier).read_text(encoding="utf-8"))
            for nom, job in donnees["jobs"].items():
                etapes = job.get("steps") or []
                self.assertTrue(any(isinstance(s, dict)
                                    and "entretien-checkout" in str(s.get("run", ""))
                                    for s in etapes), (fichier, nom))


if __name__ == "__main__":
    unittest.main()
