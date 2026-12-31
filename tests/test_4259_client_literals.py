# SPDX-License-Identifier: AGPL-3.0-only
"""#4259, #9934 : aucun nom de client dans le dépôt public d'ameesh.

#4259 (règle owner du 28/10/2026, canon processus/lots.md §7) : ameesh est
générique ; une valeur propre à un client vient de sa configuration, jamais
du code. #9934 (décision owner du 06/12/2026) : le dépôt est public, aucun
client n'y est cité, commentaires, tests, documentation et site compris.

Les noms refusés ne sont pas écrits en clair : ``tests/client_fingerprints.txt``
porte leurs empreintes, lues par ``scripts/garde-confidentialite-clients.py``
(job ``plan`` de la CI, arbre entier, titre et corps de PR, messages des
commits). Ce test garde le code (``src/ameesh``) et le mécanisme, avec un nom
fictif dont l'empreinte est calculée ici.
"""
from __future__ import annotations

import datetime
import hashlib
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "garde-confidentialite-clients.py")
PRINTS_FILE = os.path.join(ROOT, "tests", "client_fingerprints.txt")

_spec = importlib.util.spec_from_file_location("garde_confidentialite", SCRIPT)
garde = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(garde)

FAKE = "fakeclient"


def fake_prints(exempt=None):
    return garde.Fingerprints({garde.fingerprint(FAKE),
                               garde.fingerprint("zq-widget-hub")},
                              dict(exempt or {}))


def mock_stderr():
    from contextlib import redirect_stderr
    return redirect_stderr(io.StringIO())


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True,
                          capture_output=True, text=True).stdout


class ClientLiteralsGuard(unittest.TestCase):
    """Joué au gel (scripts/freeze-checks.py, #8387) : le code seul, ~20 s."""

    def test_aucun_nom_de_client_dans_le_code(self):
        prints = garde.Fingerprints.load(PRINTS_FILE)
        findings = garde.scan_tree(ROOT, prints, paths=["src/ameesh"])
        self.assertEqual(
            findings, [],
            "nom de client cité dans src/ameesh (#4259, #9934) : le mettre "
            "en configuration, ou un nom fictif dans un exemple\n"
            + "\n".join(findings))


class ClientFingerprintsMechanism(unittest.TestCase):

    def test_fichier_d_empreintes(self):
        prints = garde.Fingerprints.load(PRINTS_FILE)
        self.assertTrue(prints.hashes)
        with open(PRINTS_FILE, encoding="utf-8") as handle:
            for line in handle:
                text = line.split("#", 1)[0].split()
                if text:
                    self.assertIn(text[0], ("fingerprint", "exempt"))

    def test_garde_rouge_sur_un_nom_ajoute(self):
        scanner = garde.Scanner(fake_prints())
        for text in ('REPO = "fakeclient/home"\n',
                     "# incident FakeClient : 62/65 agents en pause\n",
                     "class FakeClientCardTest:\n",
                     "FAKE_CLIENT_KEY = 1\n",
                     "<p>Fake-Client</p>\n",
                     "voir le ticket fake\nclient #12\n",
                     "image: ghcr.io/x/zq-widget-hub@sha256:abc\n",
                     "ZqWidgetHub\n",
                     'stdin = "a\\n\\nfakeclient:none\\n"\n'):
            with self.subTest(text=text):
                self.assertTrue(scanner.scan_text(text))

    def test_mots_voisins_admis(self):
        scanner = garde.Scanner(fake_prints())
        self.assertEqual(scanner.scan_text(
            "fakeclientele\nunfakeclient\nfake clients\nzq widget\n"), [])

    def test_filtre_des_longueurs_ne_perd_aucun_candidat(self):
        """#11558 : le chemin filtré rend exactement les candidats de ces
        longueurs, échappements, mots d'une lettre et sigles compris."""
        with open(SCRIPT, encoding="utf-8") as handle:
            source = handle.read()
        for text in (source, 'a\\nfakeclient b-c_DE fg "x\\tZqWidgetHub"\n',
                     "i'm a fake client zq widget hub\n", "", "a b"):
            for lengths in ({3, 5, 10, 13}, set(range(1, 25)), {6}):
                with self.subTest(text=text[:20], lengths=sorted(lengths)):
                    self.assertEqual(
                        garde.candidates(text, lengths),
                        {c for c in garde.candidates(text) if len(c) in lengths})

    def test_ligne_signalee_sans_le_mot(self):
        scanner = garde.Scanner(fake_prints())
        self.assertEqual(scanner.scan_text("a\nb fakeclient\nc\n"), [2])

    def test_empreinte_imprimee_sans_lire_le_depot(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(garde.main(["--fingerprint", "FakeClient"]), 0)
        expected = hashlib.sha256(
            ("ameesh-client-literal:" + FAKE).encode()).hexdigest()
        self.assertEqual(out.getvalue().split(),
                         ["fingerprint", expected, str(len(FAKE))])

    def test_exception_epinglee_puis_relue(self):
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q")
            path = os.path.join(repo, "old.sql")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("-- applied for fakeclient\n")
            git(repo, "add", "old.sql")
            with open(path, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
            today = datetime.date(2026, 12, 7)
            pinned = fake_prints({"old.sql": (digest, today)})
            self.assertEqual(garde.scan_tree(repo, pinned, today), [])
            expired = today + datetime.timedelta(days=1)
            self.assertEqual(garde.scan_tree(repo, pinned, expired),
                             ["old.sql:1"])
            # sans date (migration appliquée, arbitrage mesh-design 07/12) :
            # tolérée tant que le fichier ne change pas
            forever = fake_prints({"old.sql": (digest, None)})
            self.assertEqual(garde.scan_tree(
                repo, forever, today + datetime.timedelta(days=3650)), [])
            with open(os.path.join(repo, "p.txt"), "w", encoding="utf-8") as h:
                h.write("fingerprint %s %d\nexempt %s old.sql\n"
                        % (garde.fingerprint(FAKE), len(FAKE), digest))
            self.assertEqual(garde.Fingerprints.load(
                os.path.join(repo, "p.txt")).exempt, {"old.sql": (digest, None)})
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("-- edited\n")
            self.assertEqual(garde.scan_tree(repo, pinned, today),
                             ["old.sql:1"])
            self.assertEqual(garde.scan_tree(repo, forever, today),
                             ["old.sql:1"])

    def test_chemin_et_messages_de_commit(self):
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "t@example.invalid")
            git(repo, "config", "user.name", "t")
            with open(os.path.join(repo, "a.md"), "w", encoding="utf-8") as h:
                h.write("rien\n")
            git(repo, "add", "a.md")
            git(repo, "commit", "-qm", "base")
            os.mkdir(os.path.join(repo, "fakeclient"))
            with open(os.path.join(repo, "fakeclient", "b.md"), "w",
                      encoding="utf-8") as h:
                h.write("rien\n")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "ajout\n\nfait pour FakeClient")
            prints = fake_prints()
            self.assertEqual(garde.scan_tree(repo, prints),
                             ["fakeclient/b.md (chemin)"])
            self.assertEqual(garde.changed_files(repo, "HEAD~1"),
                             ["fakeclient/b.md"])
            findings = garde.scan_commits(repo, "HEAD~1..HEAD", prints)
            self.assertEqual(len(findings), 1)
            self.assertTrue(findings[0].endswith(":3"))

    def test_messages_de_commit_sur_tous_les_parcours_ci(self):
        """Revue cx2 sur 13aaada4 : poussée, rappel du portier et base
        illisible lisent aussi les messages de commit."""
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.email", "t@example.invalid")
            git(repo, "config", "user.name", "t")
            git(repo, "commit", "-q", "--allow-empty", "-m", "base")
            base = git(repo, "rev-parse", "HEAD").strip()
            # sans origin/main : seule une base lisible ouvre la lecture
            with self.assertRaises(ValueError):
                garde.ci_range(repo, "workflow_call", "HEAD^1")
            git(repo, "update-ref", "refs/remotes/origin/main", base)
            git(repo, "commit", "-q", "--allow-empty", "-m", "paquet\n\npour FakeClient")
            prints = os.path.join(repo, "prints.txt")
            with open(prints, "w", encoding="utf-8") as h:
                h.write("fingerprint %s %d\n" % (garde.fingerprint(FAKE), len(FAKE)))
            git(repo, "add", "prints.txt")
            git(repo, "commit", "-qm", "empreintes")
            self.assertEqual(garde.ci_range(repo, "pull_request", base),
                             ("%s..HEAD" % base, base))
            self.assertEqual(garde.ci_range(repo, "push", base), ("%s..HEAD" % base, None))
            for event, bad in (("workflow_call", "HEAD^1"), ("workflow_dispatch", ""),
                               ("push", "0" * 40), ("pull_request", "")):
                self.assertEqual(garde.ci_range(repo, event, bad),
                                 ("origin/main..HEAD", None), (event, bad))
            for event, ci_base in (("push", base), ("workflow_call", "HEAD^1"),
                                   ("pull_request", "0" * 40)):
                out = io.StringIO()
                with redirect_stdout(out), mock_stderr():
                    code = garde.main(["--root", repo, "--fingerprints", prints,
                                       "--ci-event", event, "--ci-base", ci_base])
                self.assertEqual(code, 1, (event, ci_base))
            # le repli sans origin/main refuse (code 2), jamais de vert muet
            git(repo, "update-ref", "-d", "refs/remotes/origin/main")
            with mock_stderr():
                self.assertEqual(garde.main(["--root", repo, "--fingerprints", prints,
                                             "--ci-event", "workflow_call",
                                             "--ci-base", "HEAD^1"]), 2)

    def test_base_deja_a_la_tete_lit_la_tete(self):
        """Revues cx2 et dev3 sur d26e9658 : origin/main == HEAD (lancement à
        la main sur main, poussée à `before` illisible) ne rend pas un
        intervalle vide, donc un vert muet : la tête au moins est lue."""
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.email", "t@example.invalid")
            git(repo, "config", "user.name", "t")
            prints = os.path.join(repo, "prints.txt")
            with open(prints, "w", encoding="utf-8") as h:
                h.write("fingerprint %s %d\n" % (garde.fingerprint(FAKE), len(FAKE)))
            git(repo, "add", "prints.txt")
            git(repo, "commit", "-q", "-m", "socle")
            git(repo, "commit", "-q", "--allow-empty", "-m", "tête\n\npour FakeClient")
            head = git(repo, "rev-parse", "HEAD").strip()
            git(repo, "update-ref", "refs/remotes/origin/main", head)
            for event, ci_base in (("workflow_dispatch", "HEAD^1"), ("push", "0" * 40),
                                   ("workflow_call", ""), ("push", head)):
                self.assertEqual(garde.ci_range(repo, event, ci_base)[0],
                                 garde.HEAD_ONLY, (event, ci_base))
                with redirect_stdout(io.StringIO()), mock_stderr():
                    code = garde.main(["--root", repo, "--fingerprints", prints,
                                       "--ci-event", event, "--ci-base", ci_base])
                self.assertEqual(code, 1, (event, ci_base))
            findings = garde.scan_commits(repo, garde.HEAD_ONLY,
                                          garde.Fingerprints.load(prints))
            self.assertEqual(findings, ["commit %s:3" % head[:12]])

    def test_poussee_a_base_illisible_refusee(self):
        """Revues cx2 et dev3 sur 901ca200 : poussée de deux commits, nom dans
        le premier, `before` illisible et origin/main déjà à HEAD. La tête
        seule laisserait passer le premier : la poussée est refusée (code 2)."""
        with tempfile.TemporaryDirectory() as repo:
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.email", "t@example.invalid")
            git(repo, "config", "user.name", "t")
            prints = os.path.join(repo, "prints.txt")
            with open(prints, "w", encoding="utf-8") as h:
                h.write("fingerprint %s %d\n" % (garde.fingerprint(FAKE), len(FAKE)))
            git(repo, "add", "prints.txt")
            git(repo, "commit", "-q", "-m", "socle")
            before = git(repo, "rev-parse", "HEAD").strip()
            git(repo, "commit", "-q", "--allow-empty", "-m", "un\n\npour FakeClient")
            git(repo, "commit", "-q", "--allow-empty", "-m", "deux, propre")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            for unreadable in ("f" * 40, ""):
                with self.assertRaises(ValueError):
                    garde.ci_range(repo, "push", unreadable)
                with redirect_stdout(io.StringIO()), mock_stderr():
                    self.assertEqual(garde.main(
                        ["--root", repo, "--fingerprints", prints,
                         "--ci-event", "push", "--ci-base", unreadable]), 2)
            # la vraie base lit les deux commits poussés
            self.assertEqual(garde.ci_range(repo, "push", before)[0],
                             "%s..HEAD" % before)
            with redirect_stdout(io.StringIO()), mock_stderr():
                self.assertEqual(garde.main(
                    ["--root", repo, "--fingerprints", prints,
                     "--ci-event", "push", "--ci-base", before]), 1)

    def test_fichier_illisible_refuse(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as handle:
            handle.write("# vide\n")
            handle.flush()
            with self.assertRaises(ValueError):
                garde.Fingerprints.load(handle.name)
            self.assertEqual(garde.main(["--root", ROOT,
                                         "--fingerprints", handle.name]), 2)


if __name__ == "__main__":
    unittest.main()
