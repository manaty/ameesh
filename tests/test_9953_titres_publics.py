# SPDX-License-Identifier: AGPL-3.0-only
"""#9953 : un titre ou motif de lot recopié au dépôt public passe par la garde.

Le composeur a recopié au corps de la PR de paquet h-20261207-04 un titre de
lot qui citait un client : la garde #9934 a rougi la CI du paquet. Le corps
de PR et les notes de release lisent désormais les empreintes du dépôt
publié : un titre refusé devient « lot #N », une ligne refusée est masquée,
la composition continue. Le nom refusé ici est fictif.
"""
from __future__ import annotations

import datetime
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ameesh import client_privacy, release_cutoff  # noqa: E402


def _load_script(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script(ROOT / "scripts" / "paquet-auto.py", "test_paquet_auto_9953")
garde = _load_script(ROOT / client_privacy.GUARD, "test_garde_9953")

FAKE = "fakeclient"


def _guarded_root(root: str) -> str:
    """Un dépôt qui porte la garde et l'empreinte du nom fictif."""
    os.makedirs(os.path.join(root, "scripts"), exist_ok=True)
    os.makedirs(os.path.join(root, "tests"), exist_ok=True)
    shutil.copy(ROOT / client_privacy.GUARD, os.path.join(root, client_privacy.GUARD))
    with open(os.path.join(root, client_privacy.PRINTS), "w", encoding="utf-8") as h:
        h.write("fingerprint %s %d\n" % (garde.fingerprint(FAKE), len(FAKE)))
    return root


def _scan(root: str, text: str) -> list[int]:
    prints = garde.Fingerprints.load(os.path.join(root, client_privacy.PRINTS))
    return garde.Scanner(prints).scan_text(text)


class _Rules:
    def zone(self):
        return datetime.timezone.utc


class PublicTextTest(unittest.TestCase):

    def setUp(self):
        self.root = _guarded_root(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def test_titre_refuse_devient_lot_n(self):
        public = client_privacy.PublicText(self.root)
        self.assertEqual("lot #12", public.title(12, "Retirer FakeClient du dépôt"))
        self.assertEqual("Garde CI", public.title(12, "Garde CI"))

    def test_ligne_et_paire_masquees(self):
        public = client_privacy.PublicText(self.root)
        text = "a\nvoir fake_client ici\nb\nun fake\nclient coupé\nc"
        out = public.lines(text)
        self.assertEqual(["a", client_privacy.MASKED_LINE, "b",
                          client_privacy.MASKED_LINE, client_privacy.MASKED_LINE, "c"],
                         out.split("\n"))
        self.assertEqual([], _scan(self.root, out))

    def test_fins_de_ligne_de_la_garde(self):
        """N #9955 : CR, CRLF et U+2028 coupent les lignes comme la garde."""
        public = client_privacy.PublicText(self.root)
        for sep in ("\r", "\r\n", "\u2028", "\x85"):
            text = sep.join(["a", "voir FakeClient", "b", "fin"]) + sep
            out = public.lines(text)
            self.assertEqual(["a", client_privacy.MASKED_LINE, "b", "fin"],
                             out.splitlines(), repr(sep))
            self.assertTrue(out.endswith("\n"))
            self.assertEqual([], _scan(self.root, out))

    def test_depot_sans_garde_inchange(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty)
        public = client_privacy.PublicText(empty)
        self.assertEqual("FakeClient", public.title(3, "FakeClient"))
        self.assertEqual("FakeClient", public.lines("FakeClient"))

    def test_garde_illisible_masque_les_titres(self):
        with open(os.path.join(self.root, client_privacy.PRINTS), "w") as h:
            h.write("illisible\n")
        public = client_privacy.PublicText(self.root)
        self.assertTrue(public.unreadable)
        self.assertEqual("lot #3", public.title(3, "Garde CI"))
        # revue impl-11 sur 32fade67 : rien n'est vérifiable, toute ligne non
        # vide est masquée, sauf les lignes sûres déclarées par l'appelant
        self.assertEqual([client_privacy.MASKED_LINE, "", client_privacy.MASKED_LINE],
                         public.lines("voir FakeClient\n\ntexte").split("\n"))
        self.assertEqual(["ameesh-work: 5", client_privacy.MASKED_LINE],
                         public.lines("ameesh-work: 5\nFakeClient",
                                      safe=["ameesh-work: 5"]).split("\n"))

    def test_garde_incomplete_n_est_pas_une_absence(self):
        for missing in (client_privacy.GUARD, client_privacy.PRINTS):
            root = _guarded_root(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, root)
            os.remove(os.path.join(root, missing))
            public = client_privacy.PublicText(root)
            self.assertIn("incomplète", public.unreadable, missing)
            self.assertEqual("lot #3", public.title(3, "Garde CI"))
            self.assertEqual(client_privacy.MASKED_LINE, public.lines("voir FakeClient"))

    def test_garde_lue_a_la_revision(self):
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo)
        git = lambda *a: subprocess.run(["git", "-C", repo, *a], check=True,  # noqa: E731
                                        capture_output=True)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
            "--allow-empty", "-m", "vide")
        bare = git("rev-parse", "HEAD").stdout.decode().strip()
        _guarded_root(repo)
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "garde")
        self.assertEqual("lot #1", client_privacy.PublicText.at(repo, "HEAD").title(1, FAKE))
        self.assertEqual(FAKE, client_privacy.PublicText.at(repo, bare).title(1, FAKE))
        self.assertTrue(client_privacy.PublicText.at(repo, "absente").unreadable)
        # une révision qui ne porte qu'un des deux fichiers : incomplète
        git("rm", "-q", client_privacy.PRINTS)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "sans")
        self.assertIn("incomplète", client_privacy.PublicText.at(repo, "HEAD").unreadable)


class CopiesPubliquesTest(unittest.TestCase):

    def setUp(self):
        self.root = _guarded_root(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def test_corps_de_pr_de_paquet(self):
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(7, "a" * 40, "c" * 40),
                   paquet_auto.Unit(8, "b" * 40, "d" * 40)],
            discarded=[paquet_auto.Discarded(9, "conflit", "fichiers : fakeclient/x.py")],
            head="e" * 40)
        candidates = [paquet_auto.Candidate(7, "a" * 40, title="Retirer FakeClient du dépôt"),
                      paquet_auto.Candidate(8, "b" * 40, title="Garde CI")]
        body = paquet_auto.pr_body(
            name="h-test", target="main", base_sha="f" * 40, carrier=5,
            composition=composition, candidates=candidates, tests=None,
            inclusion_rc=0, freeze_seconds=1.0, root=self.root)
        self.assertIn("- #7 `%s`: lot #7" % ("a" * 12), body)
        self.assertIn("- #8 `%s`: Garde CI" % ("b" * 12), body)
        self.assertIn(client_privacy.MASKED_LINE, body)
        self.assertEqual([], _scan(self.root, body))

    def test_corps_de_pr_de_paquet_garde_illisible(self):
        with open(os.path.join(self.root, client_privacy.PRINTS), "w") as h:
            h.write("illisible\n")
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(7, "a" * 40, "c" * 40)],
            discarded=[paquet_auto.Discarded(9, "conflit", "fichiers : fakeclient/x.py")],
            head="e" * 40)
        candidates = [paquet_auto.Candidate(7, "a" * 40, title="Retirer FakeClient")]
        body = paquet_auto.pr_body(
            name="h-test", target="main", base_sha="f" * 40, carrier=5,
            composition=composition, candidates=candidates, tests=None,
            inclusion_rc=0, freeze_seconds=1.0, root=self.root,
            composition_text="copie : FakeClient\nautre ligne")
        self.assertNotIn("akeclient", body.lower().replace(" ", ""))
        self.assertTrue(body.startswith("ameesh-work: 5\n"))   # gabarit gardé
        self.assertIn("- #7 `%s`: lot #7" % ("a" * 12), body)
        self.assertNotIn("autre ligne", body)
        self.assertNotIn("fichiers :", body)

    def test_corps_de_pr_lignes_de_tests_garde_illisible(self):
        """Revue dev3 sur 12caed2e : sous garde illisible, seul le gabarit
        déclaré reste lisible ; les lignes de tests sont masquées."""
        with open(os.path.join(self.root, client_privacy.PRINTS), "w") as h:
            h.write("illisible\n")
        composition = paquet_auto.Composition(
            units=[paquet_auto.Unit(7, "a" * 40, "c" * 40)], discarded=[], head="e" * 40)
        run = paquet_auto.TestRun(label="unité #7", modules=["tests.test_x"],
                                  returncode=None, output="", seconds=0.0,
                                  not_started="FakeClient")
        body = paquet_auto.pr_body(
            name="h-test", target="main", base_sha="f" * 40, carrier=5,
            composition=composition, candidates=[], tests=[run],
            inclusion_rc=0, freeze_seconds=1.0, root=self.root)
        self.assertNotIn("fakeclient", body.lower())
        self.assertTrue(body.startswith("ameesh-work: 5\n"))
        self.assertIn("porteur #5", body)

    def test_ajouts_du_plan_de_release_sous_la_garde(self):
        """Revue dev3 sur 12caed2e : motif d'une majeure et noms de checks
        non concluants, ajoutés après generate_notes, passent par la garde."""
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo)
        _guarded_root(repo)
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "g"]):
            subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)
        checked = [("a" * 40, {"inconclusive": ["check-fakeclient"]})]
        notes = release_cutoff.finish_notes(
            repo, "HEAD", "Notes.\n", go=12, version="3.0.0",
            floor_reason="motif FakeClient", checked=checked)
        self.assertNotIn("fakeclient", notes.lower())
        self.assertIn("Notes.", notes)
        self.assertIn("## Version majeure", notes)
        self.assertEqual([], _scan(repo, notes))
        clean = release_cutoff.finish_notes(
            repo, "HEAD", "Notes.\n", go=12, version="3.0.0",
            floor_reason="sujet public", checked=[("a" * 40, {"inconclusive": ["lint"]})])
        self.assertIn("sujet public", clean)
        self.assertIn("lint", clean)

    def test_notes_de_release_garde_illisible(self):
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo)
        _guarded_root(repo)
        os.remove(os.path.join(repo, client_privacy.PRINTS))
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "g"]):
            subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)
        packet = release_cutoff.Packet(
            pr=1, branch="lot-fakeclient", package="h-test", units=[7],
            manifest="", excluded=[(9, "conflit avec FakeClient")])
        notes, _, _ = release_cutoff.generate_notes(
            project=None, repo=repo, since="", target="HEAD", version="1.0.0",
            cutoff_label="09:00", cutoff_at=0.0, rules=_Rules(), previous=None,
            floor="minor", floor_reason="motif FakeClient", packets=[packet], direct=[],
            migrations=[])
        # notes écrites par un commit [skip ci] : la CI ne les relit pas
        self.assertNotIn("fakeclient", notes.lower())
        self.assertIn(client_privacy.MASKED_LINE, notes)

    def test_notes_de_release(self):
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo)
        _guarded_root(repo)
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "g"]):
            subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)
        packet = release_cutoff.Packet(
            pr=1, branch="integration/paquet-h-test", package="h-test", units=[7],
            manifest="", excluded=[(9, "conflit avec FakeClient"), (10, "conflit")])
        notes, _, _ = release_cutoff.generate_notes(
            project=None, repo=repo, since="", target="HEAD", version="1.0.0",
            cutoff_label="09:00", cutoff_at=0.0, rules=_Rules(), previous=None,
            floor="patch", floor_reason="", packets=[packet], direct=[], migrations=[])
        self.assertIn("| #9 | reason masked (client name, #9953) |", notes)
        self.assertIn("| #10 | conflit |", notes)
        self.assertEqual([], _scan(repo, notes))


if __name__ == "__main__":
    unittest.main()
