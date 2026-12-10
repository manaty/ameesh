# SPDX-License-Identifier: AGPL-3.0-only
"""#10223 — une recomposition ne rejoue pas une série dont la portée est intacte.

h-20261210-05 : chaque recomposition (lot retiré, cible avancée) repartait de
zéro et rejouait 30 à 80 min de séries locales avant la poussée. Le préfixe
composé des unités antérieures au lot retiré n'avait pourtant pas changé, et
un commit d'incident de la cible ne touchait pas les modules des unités.

Témoins :

* le retrait d'une unité ne rejoue pas les séries des unités placées avant
  elle (le critère du lot) ;
* une portée inchangée est relue depuis le cache privé, y compris par une
  nouvelle instance (relance du même hôte) ;
* dès qu'un fichier de la portée change (module direct, import de dépôt,
  workflow ou script non importé), la série est rejouée : le cache ne
  transforme pas un arbre neuf en vert ;
* un import dynamique non résolu dans le code applicatif (`src/`) fait
  entrer tout `src/` dans la portée : une avancée de `src/` rejoue la série ;
  un import dynamique non résolu dans `tests/` rend la portée illisible.

Aucune base, aucun réseau : les préfixes sont des répertoires de banc et
`run_tests` est simulé.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "test_10223_paquet_auto", ROOT / "scripts" / "paquet-auto.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_10223_paquet_auto"] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script()

#: Deux tests de deux unités différentes, dont l'un importe du code du dépôt.
TEST_ONE = """import unittest

class T(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
"""
TEST_TWO = """import unittest

from ameesh.value import VALUE

class T(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(VALUE, 1)
"""
TEST_THREE = """import unittest

class T(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
"""

GREEN = ("Ran 1 test in 0.1s\n\nOK\n")


def _green(label, modules, **_kwargs):
    return paquet_auto.TestRun(label, list(modules), 0, GREEN, 0.1)


def _composition(lots):
    return paquet_auto.Composition(
        units=[paquet_auto.Unit(lot, "%040x" % lot, "%040x" % (lot + 10))
               for lot in lots],
        discarded=[], head="e" * 40)


class SeriesReuseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="paquet-10223-")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.cache_root = self.root / "cache"
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.logs: list[str] = []

    def prefix(self, name: str, files: dict[str, str]) -> pathlib.Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        for rel, text in files.items():
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return path

    def checks(self, composition, prefixes, *, cache=None):
        commits = {unit.commit for unit in composition.units}
        contract = paquet_auto.ContractPass(
            "a" * 40, "b" * 40,
            paquet_auto.TestRun("contrats", ["tests.test_contract"], 0,
                                GREEN, 0.1))
        with mock.patch.object(paquet_auto, "local_commits",
                               return_value=set(commits)), \
                mock.patch.object(paquet_auto, "unit_delta_paths",
                                  side_effect=lambda _w, unit: [
                                      "tests/test_u%d.py" % unit.lot]), \
                mock.patch.object(paquet_auto, "run_tests",
                                  side_effect=self.run_tests), \
                mock.patch.object(paquet_auto, "verify_contract_scope"), \
                mock.patch.object(paquet_auto, "remove_worktree"), \
                mock.patch.object(paquet_auto.shutil, "which",
                                  return_value=None):
            return paquet_auto.check_local_tests(
                self.root, composition, timeout=60, parallel=1,
                select=lambda *_args: ({}, ""),
                contract_report=contract,
                series_cache=cache or paquet_auto.SeriesCache(
                    root=self.cache_root),
                unit_tree=lambda _w, commit, _lot: prefixes[commit],
                log=self.logs.append)

    def run_tests(self, _worktree, label, modules, **_kwargs):
        self.calls.append((label, tuple(modules)))
        return _green(label, modules)

    def test_le_retrait_d_une_unite_ne_rejoue_pas_les_series_anterieures(self):
        """Le critère du lot : unités 1 et 2 vertes, unité 3 retirée."""
        p1 = self.prefix("p1", {"tests/test_u1.py": TEST_ONE})
        p2 = self.prefix("p2", {
            "tests/test_u1.py": TEST_ONE,
            "tests/test_u2.py": TEST_TWO,
            "src/ameesh/__init__.py": "",
            "src/ameesh/value.py": "VALUE = 1\n",
        })
        p3 = self.prefix("p3", {
            "tests/test_u1.py": TEST_ONE,
            "tests/test_u2.py": TEST_TWO,
            "tests/test_u3.py": TEST_THREE,
            "src/ameesh/__init__.py": "",
            "src/ameesh/value.py": "VALUE = 1\n",
        })
        three = _composition((1, 2, 3))
        two = _composition((1, 2))
        prefixes = {unit.commit: path for unit, path in
                    zip(three.units, (p1, p2, p3))}

        first, faulty, _ = self.checks(three, prefixes)
        self.assertEqual([call[0] for call in self.calls],
                         ["unité #1", "unité #2", "unité #3"])
        self.assertEqual(faulty, [])
        self.assertTrue(all(not run.reused for run in first))

        self.calls.clear()
        second, faulty, _ = self.checks(
            two, prefixes, cache=paquet_auto.SeriesCache(root=self.cache_root))
        # #10223 : aucune des deux séries restantes n'est rejouée.
        self.assertEqual(self.calls, [])
        unit_runs = [run for run in second if run.label.startswith("unité #")]
        self.assertEqual([run.label for run in unit_runs],
                         ["unité #1", "unité #2"])
        self.assertTrue(all(run.reused and run.green for run in unit_runs))
        self.assertIn("2 réutilisée(s) d'une portée inchangée (#10223)",
                      paquet_auto._tests_summary(second))
        self.assertTrue(any("RÉUTILISÉE" in line for line in self.logs))

    def test_un_fichier_de_la_portee_change_rejoue_la_serie(self):
        """La portée est le contenu lu, pas le numéro de l'unité."""
        p1 = self.prefix("q1", {"tests/test_u1.py": TEST_ONE})
        p2 = self.prefix("q2", {
            "tests/test_u1.py": TEST_ONE,
            "tests/test_u2.py": TEST_TWO,
            "src/ameesh/__init__.py": "",
            "src/ameesh/value.py": "VALUE = 1\n",
        })
        p3 = self.prefix("q3", {
            "tests/test_u1.py": TEST_ONE,
            "tests/test_u2.py": TEST_TWO,
            "tests/test_u3.py": TEST_THREE,
            "src/ameesh/__init__.py": "",
            "src/ameesh/value.py": "VALUE = 1\n",
        })
        three = _composition((1, 2, 3))
        prefixes = {unit.commit: path for unit, path in
                    zip(three.units, (p1, p2, p3))}
        self.checks(three, prefixes)
        self.calls.clear()

        # La cible avance : l'import de l'unité 2 change de contenu. L'unité 1
        # et l'unité 3 (qui ne joue pas ce module) gardent leur portée.
        (p2 / "src/ameesh/value.py").write_text("VALUE = 2\n", encoding="utf-8")
        p3b = self.prefix("q3b", {
            "tests/test_u1.py": TEST_ONE,
            "tests/test_u2.py": TEST_TWO,
            "tests/test_u3.py": TEST_THREE,
            "src/ameesh/__init__.py": "",
            "src/ameesh/value.py": "VALUE = 2\n",
        })
        bumped = _composition((1, 2, 3))
        bumped_prefixes = {
            bumped.units[0].commit: p1,
            bumped.units[1].commit: p2,
            bumped.units[2].commit: p3b,
        }
        runs, _faulty, _ = self.checks(
            bumped, bumped_prefixes,
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #2"])
        by_label = {run.label: run for run in runs}
        self.assertTrue(by_label["unité #1"].reused)
        self.assertFalse(by_label["unité #2"].reused)
        # L'unité 3 n'a pas `tests.test_u2` dans sa série : sa portée ne
        # contient pas `value.py`, le changement ne la rejoue pas.
        self.assertTrue(by_label["unité #3"].reused)

    def test_une_cible_avancee_hors_portee_ne_rejoue_pas_les_series(self):
        """Un commit d'incident qui ne touche pas la portée ne rejoue rien.

        #10217 a ajouté `src/ameesh/train_runner.py` et un module de test :
        aucun n'est importé par les séries de cette pile.
        """
        def stack(prefix: str):
            common = {
                "src/ameesh/__init__.py": "",
                "src/ameesh/value.py": "VALUE = 1\n",
                "src/ameesh/train_runner.py": "LEASE = 2\n",
                "tests/test_other.py": TEST_THREE,
            }
            p1 = self.prefix(prefix + "-1", {
                **common, "tests/test_u1.py": TEST_ONE})
            p2 = self.prefix(prefix + "-2", {
                **common, "tests/test_u1.py": TEST_ONE,
                "tests/test_u2.py": TEST_TWO})
            p3 = self.prefix(prefix + "-3", {
                **common, "tests/test_u1.py": TEST_ONE,
                "tests/test_u2.py": TEST_TWO,
                "tests/test_u3.py": TEST_THREE})
            return p1, p2, p3

        before = _composition((1, 2, 3))
        self.checks(before, {unit.commit: path for unit, path in
                             zip(before.units, stack("avant"))})
        self.calls.clear()

        # La cible avance : nouveaux commits de composition, mêmes deltas
        # d'unités et un incident hors de leur portée.
        after = paquet_auto.Composition(
            units=[paquet_auto.Unit(lot, "%040x" % lot, "%040x" % (lot + 20))
                   for lot in (1, 2, 3)],
            discarded=[], head="f" * 40)
        runs, _faulty, _ = self.checks(
            after, {unit.commit: path for unit, path in
                    zip(after.units, stack("apres"))},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual(self.calls, [])
        unit_runs = [run for run in runs if run.label.startswith("unité #")]
        self.assertTrue(all(run.reused for run in unit_runs))

    def test_un_fichier_non_python_change_rejoue_la_serie(self):
        """Un workflow ou un script lu sans import entre dans la portée."""
        def stack(name: str, script: str):
            return self.prefix(name, {
                "tests/test_u1.py": TEST_ONE,
                "deploy/mise-a-jour.sh": script,
                ".github/workflows/tests.yml": "jobs:\n  test:\n    steps: []\n",
            })

        one = _composition((1,))
        original = stack("n1", "#!/bin/sh\necho un\n")
        self.checks(one, {one.units[0].commit: original})
        self.calls.clear()

        same = stack("n2", "#!/bin/sh\necho un\n")
        reused, _faulty, _ = self.checks(
            one, {one.units[0].commit: same},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual(self.calls, [])
        self.assertTrue(reused[0].reused)

        changed = stack("n3", "#!/bin/sh\necho deux\n")
        replayed, _faulty, _ = self.checks(
            one, {one.units[0].commit: changed},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(replayed[0].reused)

    def test_un_import_dynamique_non_resolu_couvre_tout_src(self):
        """Le code applicatif charge des modules par nom : tout src/ compte."""
        plugin = ("import importlib\n"
                  "def load(name):\n"
                  "    return importlib.import_module(name)\n")
        consumer = ("import unittest\n\n"
                    "from ameesh.plugin import load\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(callable(load))\n")
        p1 = self.prefix("s1", {"tests/test_u1.py": consumer,
                                "src/ameesh/plugin.py": plugin,
                                "src/ameesh/value.py": "VALUE = 1\n"})
        one = _composition((1,))
        self.checks(one, {one.units[0].commit: p1})
        self.calls.clear()

        # Même arbre : la portée reste lisible, tout src/ étant couvert.
        reused, _faulty, _ = self.checks(
            one, {one.units[0].commit: p1},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual(self.calls, [])
        self.assertTrue(reused[0].reused)
        self.assertIsNotNone(paquet_auto.series_scope_digest(
            p1, ["tests.test_u1"]))

        # Un module que le nom calculé pourrait atteindre change : rejouer.
        p2 = self.prefix("s2", {"tests/test_u1.py": consumer,
                                "src/ameesh/plugin.py": plugin,
                                "src/ameesh/value.py": "VALUE = 2\n"})
        runs, _faulty, _ = self.checks(
            one, {one.units[0].commit: p2},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(runs[0].reused)

    def test_un_import_dynamique_litteral_entre_dans_la_portee(self):
        """`import_module(TABLE[...])` d'un dictionnaire littéral est suivi."""
        plugin = ("import importlib\n"
                  "SOURCES = {'value': 'ameesh.value'}\n"
                  "def load(name):\n"
                  "    return importlib.import_module(SOURCES[name])\n")
        consumer = ("import unittest\n\n"
                    "from ameesh.plugin import load\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(callable(load))\n")
        p1 = self.prefix("lit1", {"tests/test_u1.py": consumer,
                                  "src/ameesh/plugin.py": plugin,
                                  "src/ameesh/value.py": "VALUE = 1\n"})
        one = _composition((1,))
        self.checks(one, {one.units[0].commit: p1})
        self.calls.clear()

        # Le module chargé dynamiquement change : la portée le couvre.
        p2 = self.prefix("lit2", {"tests/test_u1.py": consumer,
                                  "src/ameesh/plugin.py": plugin,
                                  "src/ameesh/value.py": "VALUE = 2\n"})
        runs, _faulty, _ = self.checks(
            one, {one.units[0].commit: p2},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(runs[0].reused)

    def test_un_import_continue_entre_dans_la_portee(self):
        """Un import continué par barre oblique inverse n'est pas tronqué."""
        continued = ("import unittest\n"
                     "from ameesh import value, \\\n"
                     "    other\n\n"
                     "class T(unittest.TestCase):\n"
                     "    def test_ok(self):\n"
                     "        self.assertEqual(value.VALUE + other.OTHER, 3)\n")
        p1 = self.prefix("c1", {"tests/test_u1.py": continued,
                                "src/ameesh/__init__.py": "",
                                "src/ameesh/value.py": "VALUE = 1\n",
                                "src/ameesh/other.py": "OTHER = 2\n"})
        one = _composition((1,))
        self.checks(one, {one.units[0].commit: p1})
        self.calls.clear()

        p2 = self.prefix("c2", {"tests/test_u1.py": continued,
                                "src/ameesh/__init__.py": "",
                                "src/ameesh/value.py": "VALUE = 1\n",
                                "src/ameesh/other.py": "OTHER = 3\n"})
        runs, _faulty, _ = self.checks(
            one, {one.units[0].commit: p2},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(runs[0].reused)

    def test_un_fichier_de_tests_non_importe_entre_dans_la_portee(self):
        """Des tests lisent tests/*.py sans les importer (garde, énumération)."""
        reader = ("import pathlib\nimport unittest\n\n"
                  "REPO = pathlib.Path(__file__).resolve().parents[1]\n\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_ok(self):\n"
                  "        (REPO / 'tests' / 'test_cluster.py').read_text()\n")
        p1 = self.prefix("t1", {"tests/test_u1.py": reader,
                                "tests/test_cluster.py": "A\n"})
        one = _composition((1,))
        self.checks(one, {one.units[0].commit: p1})
        self.calls.clear()

        p2 = self.prefix("t2", {"tests/test_u1.py": reader,
                                "tests/test_cluster.py": "B\n"})
        runs, _faulty, _ = self.checks(
            one, {one.units[0].commit: p2},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(runs[0].reused)

    def test_un_init_de_paquet_parent_entre_dans_la_portee(self):
        """`import a.b.c` exécute les __init__.py des paquets parents."""
        consumer = ("import unittest\n\n"
                    "from ameesh.modules.dev.merge import MERGE\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertEqual(MERGE, 1)\n")
        tree = {"tests/test_u1.py": consumer,
                "src/ameesh/__init__.py": "# racine\n",
                "src/ameesh/modules/__init__.py": "# modules\n",
                "src/ameesh/modules/dev/__init__.py": "# dev\n",
                "src/ameesh/modules/dev/merge.py": "MERGE = 1\n"}
        p1 = self.prefix("i1", tree)
        one = _composition((1,))
        self.checks(one, {one.units[0].commit: p1})
        self.calls.clear()

        bumped = dict(tree)
        bumped["src/ameesh/modules/dev/__init__.py"] = "# dev v2\n"
        p2 = self.prefix("i2", bumped)
        runs, _faulty, _ = self.checks(
            one, {one.units[0].commit: p2},
            cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(runs[0].reused)

    def test_une_portee_illisible_n_est_pas_reutilisee(self):
        """Un import dynamique peut lire hors graphe : la série se rejoue."""
        dynamic = ("import importlib\nimport os\n"
                   "value = importlib.import_module(os.environ['AMEESH_MODULE'])\n")
        p1 = self.prefix("d1", {"tests/test_u1.py": dynamic,
                                "src/ameesh/__init__.py": "",
                                "src/ameesh/value.py": "VALUE = 1\n"})
        one = _composition((1,))
        prefixes = {one.units[0].commit: p1}
        self.checks(one, prefixes)
        self.calls.clear()
        runs, _faulty, _ = self.checks(
            one, prefixes, cache=paquet_auto.SeriesCache(root=self.cache_root))
        self.assertEqual([call[0] for call in self.calls], ["unité #1"])
        self.assertFalse(runs[0].reused)
        self.assertIsNone(paquet_auto.series_scope_digest(
            p1, ["tests.test_u1"]))


if __name__ == "__main__":
    unittest.main()
