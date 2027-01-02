# SPDX-License-Identifier: AGPL-3.0-only
"""#11831 — avant la composition, une unité passe les tests existants qui
appellent les fonctions qu'elle modifie ; sinon elle retourne à son auteur.

h-20270102-02 : #11716 changeait `Runner.dispatch` (test_4515_runner_repos,
test_4602_admission_priority rouges), #11724 `decisions.answer`
(test_4323_backend_administrateur rouge) ; la série de chaque unité ne jouait
que ses tests propres, la CI complète les a trouvés deux fois en une heure.

Témoins :

* `callers.select` retient le symbole le plus intérieur (la méthode, pas sa
  classe), un test qui importe directement le module et l'appelle (`nom(`),
  classé par coût par appel et coupé au budget ;
* le composeur joue ces appelants **en tête** de la série de l'unité, avant
  ses tests propres ; leur rouge appartient à l'unité, qui est retirée, le
  paquet continue ; le manifeste dit combien ont été joués ;
* au gel, les appelants au-delà du budget du paquet sont joués ; un rouge
  renvoie le lot en build, un non-concluant ne retient rien ;
* rejeu des deux cas réels quand leurs commits sont dans le dépôt.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from unittest import mock

from ameesh import callers

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


auto = _load("test_paquet_auto_11831", ROOT / "scripts" / "paquet-auto.py")


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


MODULE = '''\
class Runner:
    def dispatch(self, item):
        return item

    def autre_chose(self):
        return 1


def answer(text):
    return text
'''


class Repo:
    """Un dépôt jetable : `src/pkg/mod.py` et quelques tests."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.path = pathlib.Path(tempfile.mkdtemp(prefix="appelants-11831-"))
        test.addCleanup(shutil.rmtree, self.path, True)
        _git(self.path, "init", "-q")
        _git(self.path, "config", "user.email", "t@example.invalid")
        _git(self.path, "config", "user.name", "t")
        self.write("src/pkg/__init__.py", "")
        self.write("src/pkg/mod.py", MODULE)
        self.write("tests/test_appelle.py",
                   "from pkg import mod\n\nmod.Runner().dispatch(1)\n")
        self.write("tests/test_classe_seule.py",
                   "from pkg.mod import Runner\n\nRunner\n")
        self.write("tests/test_sans_import.py",
                   "import os\n\nx.dispatch(1)\n")
        self.write("tests/test_cher.py",
                   "import pkg.mod\n\npkg.mod.Runner().dispatch(2)\n")
        self.write("tests/test_reponse.py",
                   "from pkg.mod import answer\n\nanswer('x')\n")
        self.write("tests/parts/durees.json", json.dumps(
            {"psycopg": {"test_appelle": 1.0, "test_cher": 50.0,
                         "test_reponse": 2.0}}))
        self.base = self.commit("base")

    def write(self, rel: str, text: str) -> None:
        path = self.path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message: str) -> str:
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-q", "-m", message)
        return _git(self.path, "rev-parse", "HEAD")


class SelectTest(unittest.TestCase):
    def test_la_methode_changee_designe_ses_appelants_directs(self) -> None:
        repo = Repo(self)
        repo.write("src/pkg/mod.py", MODULE.replace("return item", "return [item]"))
        head = repo.commit("dispatch")
        chosen = callers.select(str(repo.path), repo.base, head, budget=100)
        self.assertEqual(chosen.symbols, {"pkg.mod": ["dispatch"]})
        # la classe seule, ou un appel sans import du module, ne comptent pas
        self.assertEqual(chosen.callers, ["test_appelle", "test_cher"])
        self.assertEqual(chosen.over, [])

    def test_le_budget_garde_le_moins_cher_et_laisse_le_reste_au_gel(self) -> None:
        repo = Repo(self)
        repo.write("src/pkg/mod.py", MODULE.replace("return item", "return [item]"))
        head = repo.commit("dispatch")
        chosen = callers.select(str(repo.path), repo.base, head, budget=10)
        self.assertEqual(chosen.callers, ["test_appelle"])
        self.assertEqual(chosen.over, [{"module": "test_cher", "seconds": 50.0}])
        self.assertIn("1 au-delà du budget", chosen.summary())

    def test_les_tests_propres_sont_exclus(self) -> None:
        repo = Repo(self)
        repo.write("src/pkg/mod.py", MODULE.replace("return text", "return text.strip()"))
        head = repo.commit("answer")
        chosen = callers.select(str(repo.path), repo.base, head, budget=100,
                                exclude=["tests.test_reponse"])
        self.assertEqual(chosen.symbols, {"pkg.mod": ["answer"]})
        self.assertEqual(chosen.all, [])

    def test_un_diff_hors_fonction_ne_designe_rien(self) -> None:
        repo = Repo(self)
        repo.write("src/pkg/mod.py", "CONSTANTE = 1\n" + MODULE)
        head = repo.commit("constante")
        self.assertEqual(callers.select(str(repo.path), repo.base, head,
                                        budget=100).all, [])

    def test_noms_courts_communs_et_dunder_restent_couverts(self) -> None:
        # B mty-amh-impl-11 (bb1d021a9) : `run`, `go` et `__init__` étaient
        # écartés ; leurs appelants directs n'étaient joués ni au paquet ni
        # au gel.
        repo = Repo(self)
        repo.write("src/pkg/outils.py", textwrap.dedent('''\
            class Moteur:
                def __init__(self):
                    self.x = 1


            def run():
                return 1


            def go():
                return 2
            '''))
        repo.write("tests/test_run.py", "from pkg import outils\n\noutils.run()\n")
        repo.write("tests/test_go.py", "from pkg.outils import go\n\ngo()\n")
        repo.write("tests/test_moteur.py",
                   "import pkg.outils\n\npkg.outils.Moteur()\n")
        repo.write("tests/test_run_ailleurs.py", "import os\n\nrun()\n")
        base = repo.commit("outils")
        repo.write("src/pkg/outils.py", textwrap.dedent('''\
            class Moteur:
                def __init__(self):
                    self.x = 2


            def run():
                return 10


            def go():
                return 20
            '''))
        head = repo.commit("outils changés")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(chosen.symbols, {"pkg.outils": ["Moteur", "go", "run"]})
        self.assertEqual(sorted(chosen.all),
                         ["test_go", "test_moteur", "test_run"])

    def test_plus_de_soixante_symboles_aucun_n_est_ecarte(self) -> None:
        repo = Repo(self)
        names = ["fonction_%03d" % index for index in range(130)]
        body = "".join("def %s():\n    return 0\n\n\n" % name for name in names)
        repo.write("src/pkg/beaucoup.py", body)
        repo.write("tests/test_derniere.py",
                   "from pkg import beaucoup\n\nbeaucoup.%s()\n" % names[-1])
        base = repo.commit("beaucoup")
        repo.write("src/pkg/beaucoup.py", body.replace("return 0", "return 1"))
        head = repo.commit("tout change")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(len(chosen.symbols["pkg.beaucoup"]), 130)
        self.assertEqual(chosen.all, ["test_derniere"])

    def test_fonction_imbriquee_nomme_aussi_la_fonction_englobante(self) -> None:
        # B mty-amh-impl-11 et mty-amh-qa-01 (e8848c2ee) : un hunk dans
        # `emit`, imbriquée dans `lancer`, ne nommait que `emit`.
        repo = Repo(self)
        source = textwrap.dedent('''\
            def lancer():
                def emit(x):
                    return x

                return emit(1)
            ''')
        repo.write("src/pkg/role.py", source)
        repo.write("tests/test_lancer.py", "from pkg import role\n\nrole.lancer()\n")
        base = repo.commit("role")
        repo.write("src/pkg/role.py", source.replace("return x", "return x + 1"))
        head = repo.commit("emit change")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(chosen.symbols, {"pkg.role": ["emit", "lancer"]})
        self.assertEqual(chosen.all, ["test_lancer"])

    def test_appelant_d_une_fonction_de_script(self) -> None:
        # B mty-amh-qa-01 (e8848c2ee) : la lecture ne prenait que src/ ;
        # les tests qui chargent scripts/paquet-auto.py n'étaient pas vus.
        repo = Repo(self)
        source = "def check_local_tests():\n    return 1\n"
        repo.write("scripts/outil-paquet.py", source)
        repo.write("tests/test_outil.py", textwrap.dedent('''\
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "outil", "scripts/outil-paquet.py")
            outil = importlib.util.module_from_spec(spec)
            outil.check_local_tests()
            '''))
        repo.write("tests/test_sans_script.py", "check_local_tests()\n")
        base = repo.commit("script")
        repo.write("scripts/outil-paquet.py", source.replace("1", "2"))
        head = repo.commit("script change")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(chosen.symbols,
                         {"scripts/outil-paquet.py": ["check_local_tests"]})
        self.assertEqual(chosen.all, ["test_outil"])

    def test_plus_de_quarante_fichiers_aucun_n_est_ecarte(self) -> None:
        # B mty-amh-qa-01 (e8848c2ee) : coupe silencieuse à 40 fichiers.
        repo = Repo(self)
        for index in range(45):
            repo.write("src/pkg/m%02d.py" % index, "def f%02d():\n    return 0\n" % index)
        repo.write("tests/test_dernier.py", "from pkg import m44\n\nm44.f44()\n")
        base = repo.commit("45 fichiers")
        for index in range(45):
            repo.write("src/pkg/m%02d.py" % index, "def f%02d():\n    return 1\n" % index)
        head = repo.commit("tous changent")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(len(chosen.symbols), 45)
        self.assertEqual(chosen.all, ["test_dernier"])

    def test_helper_de_tests_importe_relativement(self) -> None:
        # B mty-amh-qa-01 (0d8704fae) : `from .support import …` et
        # `from . import support` n'étaient pas lus comme des imports.
        repo = Repo(self)
        repo.write("tests/__init__.py", "")
        repo.write("tests/support.py", "def legacy_split(x):\n    return x\n")
        repo.write("tests/test_relatif.py",
                   "from .support import legacy_split\n\nlegacy_split(1)\n")
        repo.write("tests/test_paquet.py",
                   "from . import support\n\nsupport.legacy_split(1)\n")
        repo.write("tests/test_absolu.py",
                   "from tests.support import legacy_split\n\nlegacy_split(1)\n")
        repo.write("tests/test_deux_points.py",
                   "from ..support import legacy_split\n\nlegacy_split(1)\n")
        base = repo.commit("support")
        repo.write("tests/support.py", "def legacy_split(x):\n    return [x]\n")
        head = repo.commit("support change")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(chosen.symbols, {"tests.support": ["legacy_split"]})
        self.assertEqual(sorted(chosen.all),
                         ["test_absolu", "test_paquet", "test_relatif"])

    def test_renommage_dans_un_hunk_nomme_l_ancien_nom(self) -> None:
        # B mty-amh-impl-11 (0d8704fae) : un hunk mixte ne lisait que le côté
        # ajouté ; les appelants de l'ancien nom, qui cassent, étaient ignorés.
        repo = Repo(self)
        repo.write("src/pkg/nommage.py", "def ancien():\n    return 1\n")
        repo.write("tests/test_ancien.py",
                   "from pkg import nommage\n\nnommage.ancien()\n")
        base = repo.commit("ancien")
        repo.write("src/pkg/nommage.py", "def nouveau():\n    return 1\n")
        head = repo.commit("renommage")
        chosen = callers.select(str(repo.path), base, head, budget=1000)
        self.assertEqual(chosen.symbols, {"pkg.nommage": ["ancien", "nouveau"]})
        self.assertEqual(chosen.all, ["test_ancien"])

    def test_lecture_impossible_rend_une_selection_vide(self) -> None:
        chosen = callers.select("/nonexistent", "a", "b", budget=100)
        self.assertEqual((chosen.callers, chosen.over), ([], []))


class FailuresTest(unittest.TestCase):
    def test_noms_pointes_de_la_ci(self) -> None:
        out = ("ERROR: test_a (tests.test_x.T.test_a)\n"
               "FAIL: test_b (tests.test_y.U)\n")
        self.assertEqual(callers.failures(out),
                         ["tests.test_x.T.test_a", "tests.test_y.U.test_b"])


class PlayTest(unittest.TestCase):
    def test_une_voie_coupee_garde_les_lots_deja_joues(self) -> None:
        # 0d8704fae : un seul appel par voie coupé à 900 s rendait 0/201 joué.
        repo = Repo(self)
        modules = ["test_%02d" % index for index in range(12)]
        seen = []

        def runner(cmd, **_kw):
            chunk = [arg for arg in cmd if arg.startswith("tests.")]
            seen.append(chunk)
            if len(seen) == 1:
                return subprocess.CompletedProcess(cmd, 0, "OK\n", "")
            raise subprocess.TimeoutExpired(cmd, 1)

        with mock.patch.object(callers, "CHUNK_MODULES", 8):
            result = callers.play(str(repo.path), repo.base, modules,
                                  python="py", lanes=1, runner=runner)
        self.assertEqual(len(seen), 2)
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(result["played"],
                         [name[len("tests."):] for name in seen[0]])
        self.assertEqual(len(result["played"]), 8)

    def test_un_rouge_d_un_lot_suffit(self) -> None:
        repo = Repo(self)

        def runner(cmd, **_kw):
            return subprocess.CompletedProcess(
                cmd, 1, "", "FAIL: test_x (tests.test_00.T.test_x)\n")

        result = callers.play(str(repo.path), repo.base, ["test_00"],
                              python="py", lanes=1, runner=runner)
        self.assertEqual(result["state"], "red")
        self.assertEqual(result["failed"], ["tests.test_00.T.test_x"])


def _red(label, modules, test):
    return auto.TestRun(label, list(modules), 1,
                        "FAIL: test_x (%s)\nAssertionError\n" % test, 0.1)


def _green(label, modules):
    return auto.TestRun(label, list(modules), 0, "Ran 1 test in 0.1s\n\nOK", 0.1)


class ComposerTest(unittest.TestCase):
    """La série de l'unité sur son préfixe composé, appelants en tête."""

    def setUp(self) -> None:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="paquet-11831-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for name in ("test_propre_1", "test_appelant"):
            (tmp / "tests").mkdir(exist_ok=True)
            (tmp / "tests" / (name + ".py")).write_text("", encoding="utf-8")
        self.prefix = tmp
        self.composition = auto.Composition(
            units=[auto.Unit(1, "a" * 40, "1" * 40)], discarded=[],
            head="3" * 40)

    def check(self, result):
        self.calls = []

        def fake_run(_worktree, label, modules, *, timeout, **_kw):
            self.calls.append((label, list(modules)))
            return result(label, modules)

        rows = [{"module": "tests.test_appelant", "reason": "appelant",
                 "files": ["pkg.mod.dispatch"]}]
        with mock.patch.object(auto, "local_commits",
                               return_value={"1" * 40}), \
                mock.patch.object(auto, "unit_delta_paths",
                                  return_value=["src/pkg/mod.py",
                                                "tests/test_propre_1.py"]), \
                mock.patch.object(auto, "unit_callers",
                                  return_value=(rows, 2)) as found, \
                mock.patch.object(auto, "remove_worktree"), \
                mock.patch.object(auto, "contract_modules", return_value=[]), \
                mock.patch.object(auto.shutil, "which", return_value=None), \
                mock.patch.object(auto, "run_tests", side_effect=fake_run):
            out = auto.check_local_tests(
                pathlib.Path("."), self.composition, timeout=60, parallel=1,
                log=lambda _line: None, base_sha="4" * 40,
                unit_tree=lambda *_a: self.prefix,
                attribute=lambda *_a: {"status": "ok", "tests": []},
                on_base=lambda *_a, **_k: set(),
                owned_on_base=lambda *_a, **_k: {})
        found.assert_called_once()
        self.assertEqual(found.call_args.kwargs["exclude"],
                         ["tests.test_propre_1"])
        return out

    def test_appelants_en_tete_de_la_serie(self) -> None:
        runs, faulty, removals = self.check(
            lambda label, modules: _green(label, modules))
        self.assertEqual((faulty, removals), ([], []))
        self.assertEqual(self.calls[0], ("unité #1", [
            "tests.test_appelant", "tests.test_propre_1"]))
        lines = auto._caller_lines(self.composition, runs)
        self.assertIn("#1 : 1 joué(s), 2 au gel", lines[-1])

    def test_appelant_rouge_retire_l_unite_sans_rejeu_de_prefixes(self) -> None:
        runs, faulty, removals = self.check(
            lambda label, modules: _red(label, modules,
                                        "tests.test_appelant.T.test_x")
            if label == "unité #1" else _green(label, modules))
        self.assertEqual(faulty, [1])
        self.assertEqual(removals[0].tests, ["tests.test_appelant.T.test_x"])
        self.assertNotEqual(removals[0].proof, "prefixes")

    def test_sans_appelant_le_manifeste_le_dit(self) -> None:
        run = _green("unité #1", ["tests.test_propre_1"])
        self.assertEqual(auto._caller_lines(self.composition, [run])[-1],
                         "Appelants des fonctions changées (#11831) : aucun.")


class AtFreezeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Repo(self)
        self.repo.write("src/pkg/mod.py",
                        MODULE.replace("return item", "return [item]"))
        self.head = self.repo.commit("dispatch")
        _git(self.repo.path, "branch", "-f", "main", self.repo.base)
        self.notes = []

    def freeze(self, outcome, *, budget=10.0):
        from ameesh import packet_unit_red, prevalidation_calls, work
        item = {"id": 7, "branch": "lot/7-x", "app": "ameesh"}
        played = []

        def player(repo, sha, modules, **_kw):
            played.append((sha, list(modules)))
            return dict(outcome)

        with mock.patch.object(work, "get", return_value=item), \
                mock.patch.object(work, "note",
                                  side_effect=lambda _db, lot, text, **_k:
                                  self.notes.append((lot, text))), \
                mock.patch.object(prevalidation_calls, "repository",
                                  return_value=str(self.repo.path)), \
                mock.patch.object(prevalidation_calls, "target_base",
                                  return_value="main"), \
                mock.patch.object(callers, "PACKET_BUDGET_S", budget), \
                mock.patch.object(packet_unit_red, "return_to_build",
                                  return_value=(True, "")) as back:
            result = callers.at_freeze(None, object(), 7, self.head,
                                       python="py", player=player)
        return result, played, back

    def test_rien_au_dela_du_budget_rien_n_est_joue(self) -> None:
        result, played, back = self.freeze({}, budget=100.0)
        self.assertEqual((result["state"], played), ("skipped", []))
        back.assert_not_called()

    def test_appelant_rouge_renvoie_le_lot_en_build(self) -> None:
        red = {"state": "red", "played": ["test_appelle"],
               "failed": ["tests.test_cher.T.test_x"], "why": ""}
        result, played, back = self.freeze(red)
        self.assertEqual(played, [(self.head, ["test_appelle", "test_cher"])])
        back.assert_called_once()
        self.assertEqual(back.call_args.kwargs["tests"],
                         ["tests.test_cher.T.test_x"])
        self.assertEqual(back.call_args.kwargs["reason"], callers.RETURN_REASON)
        self.assertIn("callers red", self.notes[0][1])
        line = callers.freeze_line(result)
        self.assertIn("ROUGES", line)
        self.assertIn("hors composition", line)

    def test_non_concluant_ne_retient_rien(self) -> None:
        result, _played, back = self.freeze(
            {"state": "unavailable", "played": [], "failed": [],
             "why": "voie(s) sans issue"})
        back.assert_not_called()
        self.assertIn("NON CONCLUANTS", callers.freeze_line(result))

    def test_un_porteur_de_paquet_n_est_pas_joue(self) -> None:
        from ameesh import work
        with mock.patch.object(work, "get", return_value={
                "id": 7, "branch": "integration/paquet-h-1"}):
            result = callers.at_freeze(None, object(), 7, self.head,
                                       player=lambda *_a, **_k: 1 / 0)
        self.assertEqual(result["state"], "skipped")


def _has(commit: str) -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e",
                           commit + "^{commit}"],
                          capture_output=True).returncode == 0


class CasReelsTest(unittest.TestCase):
    """Les deux rouges de h-20270102-02, quand leurs commits sont présents."""

    def test_11716_dispatch_selectionne_4515_et_4602_en_tete(self) -> None:
        if not _has("6735c9576"):
            self.skipTest("commit de #11716 absent du clone")
        chosen = callers.select(str(ROOT), "6735c9576^1", "6735c9576",
                                budget=callers.PACKET_BUDGET_S)
        self.assertEqual(chosen.symbols, {"ameesh.runner": ["dispatch"]})
        self.assertEqual(chosen.callers[:2], ["test_4515_runner_repos",
                                              "test_4602_admission_priority"])

    def test_11724_answer_selectionne_4323(self) -> None:
        if not _has("ec3a85f2f"):
            self.skipTest("commit de #11724 absent du clone")
        chosen = callers.select(str(ROOT), "ec3a85f2f^1", "ec3a85f2f",
                                budget=callers.PACKET_BUDGET_S)
        self.assertIn("answer", chosen.symbols["ameesh.decisions"])
        self.assertIn("test_4323_backend_administrateur", chosen.all)


if __name__ == "__main__":
    unittest.main()
