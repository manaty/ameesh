# SPDX-License-Identifier: AGPL-3.0-only
"""#2542 : les contrôles statiques passent avant le gel, pas seulement en CI
de paquet.

Témoins : le script d'ameesh (`scripts/freeze-checks.py` : chaque test nommé
existe, un contrôle rouge rend 1 et montre sa sortie, une erreur de syntaxe
rougit la compilation, hors d'un arbre ameesh 2) ; le garde
(`ameesh.freeze_checks` : arbre sans script, vert, rouge, arbre du commit et
non arbre de travail, délai dépassé, résolution du dépôt) ; puis sur Postgres
la CLI `work milestone … frozen` : refus sans jalon, passage outre motivé dans
la note, vert, options refusées hors d'un gel."""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import freeze_checks, prevalidation_calls, registry, work
from ameesh.deadline import Deadline

from .support import PgTestCase

REPO = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "freeze_checks_script", REPO / "scripts" / "freeze-checks.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")

GREEN = "print('compilation ok')\n"
RED = "import sys\nprint('attribution : faute')\nsys.exit(1)\n"


def _git(root, *args) -> str:
    return subprocess.run(["git", "-C", root, *args], check=True, env=ENV,
                          capture_output=True, text=True).stdout.strip()


class Repo:
    """Un dépôt jetable ; `commit(script=…)` écrit `scripts/freeze-checks.py`."""

    def __init__(self) -> None:
        self.root = tempfile.mkdtemp(prefix="ameesh-2542-")
        subprocess.run(["git", "init", "-q", "-b", "main", self.root], check=True, env=ENV)
        # #2786 : un gel n'est jamais la tête de la cible (aucun commit
        # propre) ; un socle sur main, puis les commits sur une branche de lot.
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "socle")
        _git(self.root, "checkout", "-q", "-b", "lot/test")

    def commit(self, *, script: str | None = None, path: str = "lot.txt",
               text: str = "lot\n") -> str:
        files = {path: text}
        if script is not None:
            files[freeze_checks.SCRIPT] = script
        for rel, content in files.items():
            full = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(content)
            _git(self.root, "add", rel)
        _git(self.root, "commit", "-q", "-m", "c")
        return _git(self.root, "rev-parse", "HEAD")

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class ScriptTest(unittest.TestCase):
    """Le script d'ameesh : ses contrôles, son verdict, sa sortie."""

    def tree(self) -> str:
        root = tempfile.mkdtemp(prefix="ameesh-2542-arbre-")
        self.addCleanup(shutil.rmtree, root, True)
        for rel in ("src/ameesh", "scripts", "tests"):
            os.makedirs(os.path.join(root, rel))
        return root

    def main(self, root: str, checks=None, warn=None) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(script.os, "getcwd", return_value=root), \
                mock.patch.object(script, "CHECKS", checks or script.CHECKS), \
                mock.patch.object(script, "WARN_CHECKS", warn or ()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = script.main([])
        return code, out.getvalue()

    def test_avertissement_rouge_ne_bloque_pas(self):
        """#5427 : le lint d'herméticité avertit au gel, sans refuser."""
        code, out = self.main(
            self.tree(), (("vert", ["-c", "pass"]),),
            warn=(("herméticité des tests #5427",
                   ["-c", "print('H4 test_x: 0,05 s'); raise SystemExit(1)"]),))
        self.assertEqual(code, 0)
        self.assertIn("ok  vert", out)
        self.assertIn("WARN herméticité des tests #5427", out)
        self.assertIn("H4 test_x", out)

    def test_avertissement_vert_est_ok(self):
        code, out = self.main(
            self.tree(), (("vert", ["-c", "pass"]),),
            warn=(("herméticité des tests #5427", ["-c", "pass"]),))
        self.assertEqual(code, 0)
        self.assertIn("ok  herméticité des tests #5427", out)

    def test_seuls_les_tests_changes_sont_avertis(self):
        """Le diff gelé restreint le lint aux tests du lot."""
        root = self.tree()
        pathlib.Path(root, "tests", "test_rouge.py").write_text(
            "import time\n"
            "def test_x(self):\n"
            "    debut = time.monotonic()\n"
            "    elapsed = time.monotonic() - debut\n"
            "    self.assertLess(elapsed, 0.05)\n", encoding="utf-8")
        shutil.copyfile(REPO / "scripts" / "test-hermeticity-lint.py",
                        pathlib.Path(root, "scripts", "test-hermeticity-lint.py"))
        changed = ("herméticité des tests #5427",
                   ["scripts/test-hermeticity-lint.py", "--max-findings", "10",
                    "tests/test_rouge.py"])
        with mock.patch.dict(script.os.environ, {script.PATHS_ENV:
                                                 '["tests/test_rouge.py", "src/ameesh/x.py"]'}):
            checks, why = script.warn_checks(root, script.os.environ)
        self.assertEqual(checks, (changed,))
        self.assertIn("1 changed", why)
        code, out = self.main(root, (("vert", ["-c", "pass"]),), warn=checks)
        self.assertEqual(code, 0)
        self.assertIn("WARN", out)
        self.assertIn("tests/test_rouge.py", out)

    def test_aucun_test_change_aucun_avertissement(self):
        with mock.patch.dict(script.os.environ, {script.PATHS_ENV:
                                                 '["src/ameesh/x.py"]'}):
            checks, why = script.warn_checks("/tmp", script.os.environ)
        self.assertEqual(checks, ())
        self.assertIn("no changed test", why)

    def test_diff_illisible_avertit_sur_toute_la_suite(self):
        with mock.patch.dict(script.os.environ, {script.PATHS_ENV: "pas du json"}):
            checks, why = script.warn_checks("/tmp", script.os.environ)
        self.assertEqual(checks, script.WARN_CHECKS)
        self.assertIn("unreadable", why)

    def test_le_gel_sans_diff_avertit_aussi_le_seuil_de_plan(self):
        """#5607 : H6 rejoint H4/H5 dans l'avertissement par défaut du gel."""
        checks, why = script.warn_checks("/tmp", {})
        self.assertEqual(checks, script.WARN_CHECKS)
        args = [check[1] for check in checks
                if check[0] == "herméticité des tests #5427"]
        self.assertEqual(len(args), 1)
        self.assertIn("H6", ",".join(args[0]))
        self.assertIn("whole suite", why)

    def test_chaque_test_nomme_existe(self):
        """Un contrôle renommé ou retiré de la suite ne passe pas en silence."""
        nommes = [arg for _nom, args in script.CHECKS
                  if "unittest" in args or script.SANS_BASE in args
                  for arg in args if arg.startswith("tests.")]
        self.assertTrue(nommes)
        for ident in nommes:
            with self.subTest(ident=ident):
                self.assertTrue(self.named_test_exists(ident), ident)

    def named_test_exists(self, ident: str) -> bool:
        """Module + classe, ou module + classe + méthode (#7736).

        Les contrôles de gel nomment d'abord des classes entières ; #7736 en
        nomme une méthode (`MapTest.test_always_list_sorted_and_known`) parce
        que la classe entière est une mesure de carte trop lente pour le gel.
        La méthode doit exister, sinon `unittest` rendrait 0 sur zéro test."""
        parts = ident.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            fichier = REPO.joinpath(*parts[:cut]).with_suffix(".py")
            if fichier.is_file():
                break
        else:
            return False
        try:
            tree = ast.parse(fichier.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return False
        classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
        reste = parts[cut:]
        if not reste or reste[0] not in classes:
            return False
        if len(reste) == 1:
            return True
        if len(reste) != 2:
            return False
        return any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and n.name == reste[1] for n in classes[reste[0]].body)

    def test_rouge_rend_un_et_montre_sa_sortie(self):
        code, out = self.main(self.tree(), (
            ("vert", ["-c", "pass"]),
            ("rouge", ["-c", "import sys; print('la faute'); sys.exit(3)"])))
        self.assertEqual(code, 1)
        self.assertIn("ok  vert", out)
        self.assertIn("RED rouge", out)
        self.assertIn("    la faute", out)

    def test_tous_verts_rend_zero(self):
        code, out = self.main(self.tree(), (("vert", ["-c", "pass"]),))
        self.assertEqual(code, 0)
        self.assertNotIn("RED", out)

    def test_delai_depasse_est_non_concluant(self):
        """#10687 : un contrôle coupé par son délai n'est pas un rouge (§3)."""
        self.assertEqual(script.INCONCLUSIVE_RC, freeze_checks.INCONCLUSIVE_RC)
        self.assertEqual(script.PROTOCOL_MARKER, freeze_checks.PROTOCOL_MARKER)
        old = script.TIMEOUT
        script.TIMEOUT = 0.2
        self.addCleanup(setattr, script, "TIMEOUT", old)
        code, out = self.main(
            self.tree(), (("vert", ["-c", "pass"]),
                          ("lent", ["-c", "import time; time.sleep(2)"])))
        self.assertEqual(code, script.INCONCLUSIVE_RC, out)
        self.assertIn(script.PROTOCOL_MARKER, out.splitlines())
        self.assertIn("ok  vert", out)
        self.assertIn("NC  lent", out)
        self.assertNotIn("RED", out)
        self.assertIn("did not finish in 0.2 s", out)
        self.assertIn("non concluant : lent (délai dépassé", out)

    def test_un_rouge_reste_rouge_meme_avec_un_delai(self):
        """#10687 : un vrai rouge par le contenu garde rc 1 et RED."""
        old = script.TIMEOUT
        script.TIMEOUT = 0.2
        self.addCleanup(setattr, script, "TIMEOUT", old)
        code, out = self.main(
            self.tree(), (("lent", ["-c", "import time; time.sleep(2)"]),
                          ("rouge", ["-c", "import sys; print('la faute'); sys.exit(1)"])))
        self.assertEqual(code, 1, out)
        self.assertIn("NC  lent", out)
        self.assertIn("RED rouge", out)
        self.assertIn("non concluant : lent (délai dépassé", out)

    def test_erreur_de_syntaxe_rougit_la_compilation(self):
        root = self.tree()
        pathlib.Path(root, "tests", "test_casse.py").write_text("def (:\n", encoding="utf-8")
        # #5607 : le guest de prévalidation n'a pas AF_UNIX ; `compileall -j 0`
        # y casse son forkserver avant d'atteindre le fichier (OSError 97,
        # #4071). Même contrôle en sériel : le défaut de syntaxe rougit.
        name, args = next(c for c in script.CHECKS if c[0] == "compilation")
        args = list(args)
        args[args.index("-j") + 1] = "1"
        code, out = self.main(root, ((name, args),))
        self.assertEqual(code, 1)
        self.assertIn("RED compilation", out)
        self.assertIn("test_casse.py", out)

    def test_compilation_tmpdir_trop_long_reste_un_controle_reel(self):
        root = self.tree()
        tmp = pathlib.Path(root, "é" * 40)
        tmp.mkdir()
        env = dict(os.environ, TMPDIR=str(tmp))
        check = next(c for c in script.CHECKS if c[0] == "compilation")
        self.assertEqual(script._run(check, root, env)[1], 0)
        pathlib.Path(root, "tests", "test_casse.py").write_text("def (:\n", encoding="utf-8")
        self.assertNotEqual(script._run(check, root, env)[1], 0)

    def test_compilation_sans_af_unix_passe_en_serie(self):
        """#9800 : le guest refuse AF_UNIX ; `compileall -j 0` y meurt dans son
        forkserver avant de compiler un fichier (OSError 97, #5607). Le repli
        en série ne l'ouvre pas et le contrôle reste réel."""
        import socket
        real = socket.socket

        def refuse_unix(family=-1, type=-1, proto=-1, fileno=None):
            if family == socket.AF_UNIX:
                raise OSError(97, "Address family not supported by protocol")
            return real(family, type, proto, fileno)

        args = ["-m", "compileall", "-q", "-j", "0", "src", "scripts", "tests"]
        with mock.patch.object(socket, "socket", refuse_unix):
            self.assertTrue(script._serial_compilation({}))
            prepared = script._compilation_args(args, {})
        self.assertEqual(prepared[prepared.index("-j") + 1], "1")
        self.assertEqual(args[args.index("-j") + 1], "0")
        # le cas disponible ne dépend pas de l'hôte du test (le guest refuse
        # AF_UNIX pour de vrai) : la sonde est bouchée, le reste est réel.
        with mock.patch.object(script, "_serial_compilation", return_value=False):
            self.assertIs(script._compilation_args(args, {}), args)

    def test_compilation_utilise_le_repli_serie(self):
        root = self.tree()
        check = next(c for c in script.CHECKS if c[0] == "compilation")
        captured = {}

        def fake_run(argv, **_kwargs):
            captured["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, b"")

        with mock.patch.object(script, "_serial_compilation", return_value=True), \
                mock.patch.object(script.subprocess, "run", fake_run):
            self.assertEqual(script._run(check, root, {})[1], 0)
        argv = captured["argv"]
        self.assertEqual(argv[argv.index("-j") + 1], "1")

    def test_hors_d_un_arbre_ameesh(self):
        root = tempfile.mkdtemp(prefix="ameesh-2542-vide-")
        self.addCleanup(shutil.rmtree, root, True)
        code, _out = self.main(root)
        self.assertEqual(code, 2)

    def test_garde_mecanique_refuse_un_litteral_et_montre_le_constat(self):
        """#2809 : le vrai garde du projet tourne sur l'arbre contrôlé."""
        root = self.tree()
        shutil.copyfile(REPO / "scripts/garde-mecanique.py",
                        pathlib.Path(root, "scripts/garde-mecanique.py"))
        checks = tuple(c for c in script.CHECKS
                       if "scripts/garde-mecanique.py" in c[1])
        self.assertEqual(len(checks), 1)
        source = pathlib.Path(root, "src/ameesh/example.py")
        source.write_text("def f(*, distinct_families=False):\n    pass\n",
                          encoding="utf-8")
        code, out = self.main(root, checks)
        self.assertEqual(code, 1, out)
        self.assertIn("RED garde mécanique", out)
        self.assertIn("src/ameesh/example.py", out)
        self.assertIn("reviews.distinct_families", out)
        # Une lecture dynamique du canon est acceptée par le même contrôle.
        source.write_text("distinct_families = policy.distinct_families\n",
                          encoding="utf-8")
        code, out = self.main(root, checks)
        self.assertEqual(code, 0, out)
        self.assertIn("ok  garde mécanique", out)


class GuardTest(unittest.TestCase):
    """`freeze_checks` : le script du commit gelé, sur l'arbre de ce commit."""

    def setUp(self) -> None:
        self.repo = Repo()
        self.addCleanup(self.repo.cleanup)

    def test_sans_script_rien_a_passer(self):
        sha = self.repo.commit()
        self.assertEqual(freeze_checks.run(self.repo.root, sha), {"result": "none"})

    def test_vert(self):
        sha = self.repo.commit(script=GREEN)
        result = freeze_checks.run(self.repo.root, sha)
        self.assertEqual(result["result"], "green")
        self.assertIn("compilation ok", result["output"])

    def test_paths_env_transmet_le_diff_au_script(self):
        """#5427 : le script avertit sur les tests du lot, pas toute la suite."""
        script_source = (
            "import json, os, sys\n"
            "raw = os.environ.get('AMEESH_FREEZE_PATHS')\n"
            "print('paths=%s' % raw)\n"
            "sys.exit(0 if raw == json.dumps(['tests/test_x.py']) else 1)\n")
        sha = self.repo.commit(script=script_source)
        result = freeze_checks.run(self.repo.root, sha, paths=["tests/test_x.py"])
        self.assertEqual(result["result"], "green")
        self.assertIn('paths=["tests/test_x.py"]', result["output"])
        # sans `paths`, la variable est retirée de l'environnement du script
        sha = self.repo.commit(script="import os, sys\n"
                                      "sys.exit(1 if os.environ.get("
                                      "'AMEESH_FREEZE_PATHS') else 0)\n")
        self.assertEqual(freeze_checks.run(self.repo.root, sha)["result"], "green")

    def test_rouge_refuse_avec_la_sortie_et_l_echappatoire(self):
        sha = self.repo.commit(script=RED)
        with self.assertRaises(freeze_checks.Refused) as ctx:
            freeze_checks.run(self.repo.root, sha)
        self.assertEqual(ctx.exception.cause, "checks-red")
        self.assertIn("attribution : faute", str(ctx.exception))
        self.assertIn("--no-static-checks", str(ctx.exception))
        self.assertIsInstance(ctx.exception, work.WorkError)

    def test_arbre_du_commit_et_non_arbre_de_travail(self):
        """Une correction non commitée ne rend pas vert le commit gelé."""
        sha = self.repo.commit(script=RED)
        pathlib.Path(self.repo.root, freeze_checks.SCRIPT).write_text(GREEN, encoding="utf-8")
        pathlib.Path(self.repo.root, "non-suivi.txt").write_text("x\n", encoding="utf-8")
        with self.assertRaises(freeze_checks.Refused) as ctx:
            freeze_checks.run(self.repo.root, sha)
        self.assertEqual(ctx.exception.cause, "checks-red")
        # et le script voit l'arbre du commit, sans le fichier non suivi
        sha = self.repo.commit(script="import os, sys\n"
                                      "sys.exit(1 if os.path.exists('non-suivi.txt') else 0)\n")
        self.assertEqual(freeze_checks.run(self.repo.root, sha)["result"], "green")

    def test_delai_depasse_est_non_concluant(self):
        """#10687 : un script coupé par son délai n'est pas un rouge ; §3."""
        sha = self.repo.commit(script="import time\ntime.sleep(120)\n")
        result = freeze_checks.run(self.repo.root, sha, timeout=1)
        self.assertEqual(result["result"], "inconclusive")
        self.assertIn("did not finish in 1 s", result["why"])

    def test_sortie_non_concluante_du_script(self):
        """#10687 : le rc 3 du script, avec la marque de protocole, est non
        concluant ; sans la marque, il reste rouge par le contenu."""
        sha = self.repo.commit(script=(
            "import sys\n"
            "print(%r)\n"
            "print('NC lint L63 (240.1 s)')\n"
            "print('non concluant : lint L63 (délai dépassé, canon §3 : ne "
            "retient ni gel ni paquet)')\n"
            "sys.exit(3)\n" % freeze_checks.PROTOCOL_MARKER))
        result = freeze_checks.run(self.repo.root, sha)
        self.assertEqual(result["result"], "inconclusive")
        self.assertIn("NC lint L63", result["output"])

    def test_ancien_script_rc_3_reste_rouge(self):
        """#10687 B (cx2) : un script antérieur qui sort 3 pour un échec, sans
        la marque de protocole, est un rouge par le contenu (contrat
        préexistant : tout code non nul = rouge)."""
        sha = self.repo.commit(script=(
            "import sys\n"
            "print('non concluant : ancien script (sans marque)')\n"
            "sys.exit(3)\n"))
        with self.assertRaises(freeze_checks.Refused) as ctx:
            freeze_checks.run(self.repo.root, sha)
        self.assertEqual(ctx.exception.cause, "checks-red")
        self.assertIn("exited 3", str(ctx.exception))

    def test_resolution_du_depot(self):
        sha = self.repo.commit()
        ailleurs = tempfile.mkdtemp(prefix="ameesh-2542-ailleurs-")
        self.addCleanup(shutil.rmtree, ailleurs, True)
        with mock.patch.object(freeze_checks.os, "getcwd", return_value=ailleurs):
            # ni le répertoire courant, ni de dépôt de projet : rien à contrôler
            self.assertEqual(freeze_checks.resolve(sha), (None, None))
            # le dépôt du projet du lot porte le SHA
            self.assertEqual(freeze_checks.resolve(sha, project_repo=self.repo.root),
                             (self.repo.root, sha))
            # un SHA abrégé se lit en entier
            self.assertEqual(freeze_checks.resolve(sha[:12], project_repo=self.repo.root),
                             (self.repo.root, sha))
            self.assertEqual(freeze_checks.resolve("a" * 40, project_repo=self.repo.root),
                             (None, None))
            # un --repo nommé qui ne porte pas le SHA refuse
            with self.assertRaises(freeze_checks.Refused) as ctx:
                freeze_checks.resolve("a" * 40, repo=self.repo.root)
            self.assertEqual(ctx.exception.cause, "sha-unknown")
        with mock.patch.object(freeze_checks.os, "getcwd", return_value=self.repo.root):
            self.assertEqual(freeze_checks.resolve(sha), (self.repo.root, sha))

    def test_depuis_un_sous_repertoire(self):
        """Le gel depuis src/ voit le script et l'arbre de la racine (#2567)."""
        sha = self.repo.commit(script=GREEN)
        sub = os.path.join(self.repo.root, "src")
        os.makedirs(sub)
        self.assertTrue(freeze_checks.declared(self.repo.root, sha))
        self.assertTrue(freeze_checks.declared(sub, sha))
        self.assertEqual(freeze_checks.run(sub, sha)["result"], "green")
        with mock.patch.object(freeze_checks.os, "getcwd", return_value=sub):
            self.assertEqual(freeze_checks.resolve(sha),
                             (os.path.realpath(self.repo.root), sha))

    def test_depot_nu_reste_lisible(self):
        """La normalisation de racine ne casse pas un dépôt nu (#2567)."""
        sha = self.repo.commit(script=GREEN)
        parent = tempfile.mkdtemp(prefix="ameesh-2542-nu-")
        self.addCleanup(shutil.rmtree, parent, True)
        bare = os.path.join(parent, "repo.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo.root, bare],
                       check=True, env=ENV)
        self.assertTrue(freeze_checks.declared(bare, sha))
        self.assertEqual(freeze_checks.run(bare, sha)["result"], "green")
        self.assertEqual(freeze_checks.resolve(sha, repo=bare), (bare, sha))


class CliTest(PgTestCase):
    """Le seul appelant : `ameesh work milestone <lot> frozen`."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = Repo()
        self.addCleanup(self.repo.cleanup)
        registry.upsert(self.db, "author", harness="deepseek", host="pc")
        self.lot = work.add(self.db, title="un lot", assignee="author")["id"]

    def freeze(self, sha, *extra):
        return self.mesh("work", "milestone", str(self.lot), "frozen", "--sha", sha,
                         "--actor", "author", "--repo", self.repo.root, *extra,
                         env=self.env(AGENT_MAIL_NAME="author"))

    def frozen(self) -> list:
        return [m for m in work.milestones(self.db, self.lot) if m["kind"] == "frozen"]

    def test_symbolic_refs_refused_even_when_checks_skipped(self):
        self.repo.commit(script=GREEN)
        for ref in ("HEAD", "main", "HEAD~0", "refs/heads/main", ""):
            with self.subTest(ref=ref):
                proc = self.freeze(ref, "--no-static-checks", "incident")
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("head-missing", proc.stderr)
                self.assertEqual(self.frozen(), [])

    def test_abbreviation_is_stored_as_full_commit(self):
        sha = self.repo.commit(script=GREEN)
        proc = self.freeze(sha[:12].upper())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([m["sha"] for m in self.frozen()], [sha])

    def test_short_and_unknown_abbreviations_refused(self):
        sha = self.repo.commit(script=GREEN)
        for ref, cause in ((sha[:7], "head-missing"),
                           ("deadbeefdead", "head-unresolved")):
            with self.subTest(ref=ref):
                proc = self.freeze(ref)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(cause, proc.stderr)
                self.assertEqual(self.frozen(), [])

    def test_direct_api_refuses_symbolic_ref_before_hook(self):
        self.repo.commit(script=GREEN)
        hook = mock.Mock()
        with self.assertRaisesRegex(work.WorkError, "head-missing"):
            work.milestone(self.db, self.lot, "frozen", sha="HEAD",
                           repo=self.repo.root, on_frozen=hook)
        hook.assert_not_called()
        self.assertEqual(self.frozen(), [])

    def test_direct_api_expands_abbreviation_before_hook(self):
        sha = self.repo.commit(script=GREEN)
        seen = []
        work.milestone(self.db, self.lot, "frozen", sha=sha[:12],
                       repo=self.repo.root,
                       on_frozen=lambda tx, milestone, threads: seen.append(milestone["sha"]))
        self.assertEqual(seen, [sha])
        self.assertEqual([m["sha"] for m in self.frozen()], [sha])

    def test_rouge_refuse_le_gel_sans_jalon(self):
        proc = self.freeze(self.repo.commit(script=RED))
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("freeze refused (checks-red)", proc.stderr)
        self.assertIn("attribution : faute", proc.stderr)
        self.assertEqual(self.frozen(), [])

    def test_passer_outre_demande_une_raison_ecrite_dans_la_note(self):
        sha = self.repo.commit(script=RED)
        proc = self.freeze(sha, "--no-static-checks", "  ")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.frozen(), [])
        proc = self.freeze(sha, "--no-static-checks", "incident #1", "--note", "regel")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        note = self.frozen()[0]["note"]
        self.assertIn("regel — static checks skipped: incident #1", note)
        # #2786 (5) : la marque machine des branches absentes au gel suit.
        self.assertIn("ameesh-freeze-absent: main", note)

    def test_vert_gele_et_le_dit(self):
        sha = self.repo.commit(script=GREEN)
        proc = self.freeze(sha)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("static checks: green at %s" % sha[:12], proc.stdout)
        self.assertIn("compilation ok", proc.stdout)
        self.assertEqual([m["sha"] for m in self.frozen()], [sha])

    def test_non_concluant_gele_et_le_journalise(self):
        """#10687 : un délai dépassé au gel est non concluant et n'empêche
        pas le gel ; le motif reste dans la note du jalon (canon §3)."""
        sha = self.repo.commit(script=(
            "import sys\n"
            "print(%r)\n"
            "print('NC lint L63 (240.1 s)')\n"
            "print('    did not finish in 240 s — non concluant (délai dépassé, "
            "canon §3)')\n"
            "print('non concluant : lint L63 (délai dépassé, canon §3 : ne "
            "retient ni gel ni paquet)')\n"
            "sys.exit(3)\n" % freeze_checks.PROTOCOL_MARKER))
        proc = self.freeze(sha, "--note", "regel")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("static checks: non-conclusive", proc.stdout)
        frozen = self.frozen()
        self.assertEqual([m["sha"] for m in frozen], [sha])
        self.assertIn("regel — static checks non-conclusive: non concluant : "
                      "lint L63", frozen[0]["note"])

    def test_ancien_rc_3_refuse_le_gel(self):
        """#10687 B (cx2) : sans la marque de protocole, rc 3 est un rouge."""
        proc = self.freeze(self.repo.commit(
            script="import sys\nprint('echec ancien')\nsys.exit(3)\n"))
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("freeze refused (checks-red)", proc.stderr)
        self.assertEqual(self.frozen(), [])

    def test_sans_depot_qui_porte_le_sha_le_gel_passe_et_le_dit(self):
        proc = self.mesh("work", "milestone", str(self.lot), "frozen", "--sha", "a" * 40,
                         "--actor", "author",
                         env=self.env(AGENT_MAIL_NAME="author"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("static checks not run", proc.stderr)
        self.assertEqual(len(self.frozen()), 1)

    def test_la_prevalidation_est_appelee_apres_le_gel_sans_le_defaire(self):
        # #2644 : le jalon est écrit avant la prévalidation ; un rouge ou une
        # indisponibilité ne change pas le sort du gel. Le geste est un vrai
        # sous-processus : on lit sa trace au journal, pas un mock.
        sha = self.repo.commit(script=GREEN)
        proc = self.freeze(sha)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([m["sha"] for m in self.frozen()], [sha])
        notes = [e.get("note") or "" for e in work.events(self.db, self.lot)]
        self.assertTrue(any(n.startswith("prevalidation") for n in notes), notes)
        self.assertNotIn("prevalidation: ", proc.stderr)

    def test_options_du_gel_refusees_hors_gel(self):
        proc = self.mesh("work", "milestone", str(self.lot), "verdict", "ok", "--sha", "a" * 40,
                         "--actor", "rev", "--no-static-checks", "x",
                         env=self.env(AGENT_MAIL_NAME="rev"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("only apply to a freeze", proc.stderr)


class FreezeBudgetTest(unittest.TestCase):
    """#4073 : les contrôles statiques ne prennent que le temps qui reste."""

    def setUp(self) -> None:
        self.repo = Repo()
        self.addCleanup(self.repo.cleanup)
        self.sha = self.repo.commit(script=GREEN)

    def before(self, deadline):
        seen = {}

        def run(where, commit, *, gate=None, timeout=freeze_checks.TIMEOUT,
                paths=None, renames=None):
            seen["timeout"] = timeout
            return {"result": "green", "seconds": 0.0, "output": ""}

        with mock.patch("ameesh.work.get", return_value={"id": 4073}), \
                mock.patch.object(freeze_checks, "gate_paths", return_value=None), \
                mock.patch.object(freeze_checks, "renamed_paths", return_value=[]), \
                mock.patch.object(freeze_checks, "run", side_effect=run):
            freeze_checks.before_freeze(None, None, 4073, self.sha,
                                        repo=self.repo.root, deadline=deadline)
        return seen.get("timeout")

    def test_checks_take_only_what_the_freeze_budget_leaves(self):
        now = [100.0]
        deadline = Deadline(120.0, clock=lambda: now[0])
        self.assertEqual(self.before(deadline), 120.0)
        now[0] += 100.0
        self.assertEqual(self.before(deadline), 20.0)

    def test_an_expired_freeze_budget_is_non_conclusive_without_running(self):
        """#10687 : budget épuisé = délai non concluant (§3), sans refus."""
        deadline = Deadline(0.0)
        with mock.patch("ameesh.work.get", return_value={"id": 4073}), \
                mock.patch.object(freeze_checks, "gate_paths", return_value=None), \
                mock.patch.object(freeze_checks, "renamed_paths", return_value=[]), \
                mock.patch.object(freeze_checks, "run") as run:
            note = freeze_checks.before_freeze(
                None, None, 4073, self.sha, repo=self.repo.root,
                deadline=deadline, say=lambda *_: None)
        self.assertIn("static checks non-conclusive: freeze budget exhausted",
                      note)
        run.assert_not_called()

    def test_un_resultat_non_concluant_ne_refuse_pas_le_gel(self):
        """#10687 : un délai dépassé du script ne retient pas le gel."""
        result = {
            "result": "inconclusive", "seconds": 240.2,
            "output": (
                "NC  lint L63 (240.1 s)\n"
                "    did not finish in 240 s — non concluant (délai dépassé, "
                "canon §3)\n"
                "non concluant : lint L63 (délai dépassé, canon §3 : ne "
                "retient ni gel ni paquet)\n")}
        with mock.patch("ameesh.work.get", return_value={"id": 4073}), \
                mock.patch.object(freeze_checks, "gate_paths", return_value=None), \
                mock.patch.object(freeze_checks, "renamed_paths", return_value=[]), \
                mock.patch.object(freeze_checks, "run", return_value=result):
            note = freeze_checks.before_freeze(
                None, None, 4073, self.sha, repo=self.repo.root,
                say=lambda *_: None)
        self.assertIn("static checks non-conclusive: non concluant : lint L63",
                      note)


class FreezeDeadlineWiringTest(unittest.TestCase):
    """#4073 : `work milestone frozen` partage son échéance en CLI."""

    def test_checks_and_prevalidation_share_the_freeze_budget(self):
        from ameesh import mesh_cli
        now = [1000.0]
        deadline = prevalidation_calls.freeze_deadline(clock=lambda: now[0])
        seen = {}

        def checks(cfg, db, lot, sha, *, deadline=None, **kw):
            seen["checks"] = deadline
            now[0] += 300.0  # contrôles statiques au plafond
            return ""

        def pv(cfg, db, lot, sha, *, deadline=None, **kw):
            seen["pv"] = deadline
            return {}

        args = mesh_cli.build_parser().parse_args([
            "work", "milestone", "4073", "frozen", "--sha", "a" * 40,
            "--actor", "author"])
        row = {"id": 1, "kind": "frozen", "sha": "a" * 40,
               "note": "", "verdict": None}
        with mock.patch.object(mesh_cli, "_open", return_value=mock.Mock()), \
                mock.patch.object(mesh_cli, "_work_actor"), \
                mock.patch.object(mesh_cli.work, "get", return_value={"id": 4073}), \
                mock.patch.object(mesh_cli.work, "freeze_head", return_value="a" * 40), \
                mock.patch.object(mesh_cli.work, "milestone", return_value=row), \
                mock.patch("ameesh.freeze_gate.milestones", return_value=[row]), \
                mock.patch("ameesh.verdict_carry.carry",
                           return_value={"result": "idle"}), \
                mock.patch.object(prevalidation_calls, "freeze_deadline",
                                  return_value=deadline), \
                mock.patch.object(freeze_checks, "before_freeze",
                                  side_effect=checks), \
                mock.patch.object(prevalidation_calls, "after_freeze",
                                  side_effect=pv), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mesh_cli.cmd_work(object(), args), 0)
        self.assertIs(seen["checks"], deadline)
        self.assertLessEqual(seen["pv"].remaining(),
                             prevalidation_calls.FREEZE_BUDGET_S - 300.0)
        self.assertLessEqual(seen["pv"].remaining(),
                             prevalidation_calls.CALLER_BUDGET_S)
        self.assertLess(seen["pv"].remaining(),
                        prevalidation_calls.CALLER_BUDGET_S)
        self.assertLess(prevalidation_calls.FREEZE_BUDGET_S, 600)


if __name__ == "__main__":
    unittest.main()
