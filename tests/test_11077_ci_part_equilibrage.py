# SPDX-License-Identifier: AGPL-3.0-only
"""#11077 — parts équilibrées sur la durée mesurée par module, poussée main hors pool.

Les paquets h-02 à h-05 (23/12) durent 53 à 79 min, la part psycopg 3/12 seule
50 à 59 min : la table de découpage était périmée (288 modules psycopg absents)
et `split_weights()` multipliait toute la table par le `surcout` de la carte
dès qu'un module manquait ; la poussée main de repli prenait en plus le pool
de 24 runners et retenait les parts d'un paquet. Ici : la table est remesurée
par module depuis les flux de paquets, les poids des classes d'une part
conservent la masse mesurée de leur module, psql ne dépend que du plan et
tourne en parallèle de psycopg sur le pool, et la poussée main tourne
hébergée hors pool sans réserver ni bloquer de parts.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from ameesh import canon

from . import test_1468_ci_prio as ci_prio

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
NOW = datetime.datetime(2026, 12, 24, 12, 0, tzinfo=datetime.timezone.utc)
HOSTS = json.dumps({"ameesh-ci-1": {"runners": 8, "speed": 1.0},
                    "ameesh-ci-2": {"runners": 8, "speed": 0.66},
                    "ameesh-ci-3": {"runners": 8, "speed": 0.66}})


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = _load("test_plan_11077", "test-plan.py")
parts = _load("test_parts_11077", "test-parts.py")
gate = _load("test_conclusion_11077", "ci-conclusion.py")
queue = _load("test_queue_wait_11077", "ci-queue-wait.py")


def _card(modules: dict, surcout: dict | None = None) -> dict:
    return {
        "schema": "ameesh-carte/1", "commit": "abc",
        "genere": "2026-12-23T04:00:00+00:00",
        "outils": {"python": "3.12", "coverage": "7"},
        "measure": {"parts": 1, "processus": 2,
                    "processus_sans_contexte": 0,
                    "sous_processus_sans_mesure": {},
                    "surcout": surcout or {}},
        "modules": modules,
        "blocs": {}, "donnees": {}, "dossiers": {}, "tables": {},
        "migrations": {}, "sans_test": [],
    }


class TableMesureeTest(unittest.TestCase):
    """La table `durees.json` est la mesure par module des paquets h-04/h-05."""

    def test_table_psycopg_couvre_la_suite_par_module(self):
        table = json.loads((ROOT / "tests" / "parts" / "durees.json")
                           .read_text(encoding="utf-8"))
        self.assertIn("_source_11077", table)
        source = table["_source_11077"]
        self.assertIn("51248820896", source)
        self.assertIn("51334844000", source)
        self.assertGreaterEqual(len(table["psycopg"]), 2100)
        self.assertTrue(all(isinstance(v, (int, float)) and not isinstance(v, bool)
                            and v >= 0 for v in table["psycopg"].values()))
        # Le module qui dominait l'ancienne part 3/12 est mesuré, plus estimé
        # par son nombre de tests ni par l'ancienne valeur de 1 558 s.
        self.assertGreater(table["psycopg"]["test_1155_staging"], 1000.0)


class SplitWeights11077Test(unittest.TestCase):
    """Un trou de la carte ne fait plus changer d'échelle toute la table."""

    def setUp(self):
        self._dossier = tempfile.TemporaryDirectory()
        self.chemin = pathlib.Path(self._dossier.name) / "durees.json"
        self.chemin.write_text(json.dumps({
            "_generated": "2026-12-24T02:00:00Z",
            "psycopg": {"test_l116_parts": 100.0, "test_l161e_map": 200.0},
        }), encoding="utf-8")
        self._table = plan.parts.TABLE
        plan.parts.TABLE = self.chemin

    def tearDown(self):
        plan.parts.TABLE = self._table
        self._dossier.cleanup()

    def test_surcout_de_la_carte_ne_retrecit_plus_la_table_quand_un_module_manque(self):
        # Le 23/12, `surcout.psycopg = 0.26` avec un module absent ramenait
        # test_l116_parts à 26 s et test_l161e_map à 52 s : parts estimées
        # 4-5x trop légères puis lentes à l'exécution.
        card = _card({
            "test_l116_parts": {"durations": {"psycopg": 50.0}},
            "test_canon": {"durations": {"psycopg": 30.0}},
        }, surcout={"psycopg": 0.26})
        weighed = plan.split_weights(["test_l116_parts", "test_l161e_map",
                                      "test_canon"], "psycopg", card)
        self.assertAlmostEqual(weighed["test_l116_parts"], 100.0)
        self.assertAlmostEqual(weighed["test_l161e_map"], 200.0)
        # Seule la durée de carte du module absent est ramenée à l'échelle du
        # job (30 / 0.26), sans toucher aux mesures de la table.
        self.assertAlmostEqual(weighed["test_canon"], 30.0 / 0.26)

    def test_weights_table_fraiche_convertit_seulement_le_trou(self):
        card = _card({
            "test_l116_parts": {"durations": {"psycopg": 50.0}},
            "test_canon": {"durations": {"psycopg": 30.0}},
        }, surcout={"psycopg": 0.26})
        self.assertAlmostEqual(
            plan.weights(["test_l116_parts", "test_l161e_map"], "psycopg", card)
            ["test_l161e_map"], 200.0)
        self.assertAlmostEqual(
            plan.weights(["test_l116_parts", "test_canon"], "psycopg", card)
            ["test_canon"], 30.0 / 0.26)


class PoidsParTest11077Test(unittest.TestCase):
    """La masse d'un module reste sa durée mesurée, répartie par test."""

    def test_un_module_lourd_ne_pese_plus_son_nombre_de_tests(self):
        leger = [f"tests.test_leger.Classe.test_{i}" for i in range(10)]
        unites = {
            "tests.test_lourd.Lourd": ["tests.test_lourd.Lourd.test_a"],
            "tests.test_leger.Classe": leger,
        }
        # Le module lourd a 1000 s mesurées pour 1 test, le léger 10 s pour
        # 10 tests : les durées par test périmées (1 s chacune) ne doivent pas
        # l'emporter sur la masse mesurée de chaque module.
        par_test = {"tests.test_lourd.Lourd.test_a": 1.0, **{t: 1.0 for t in leger}}
        with mock.patch.object(
                parts, "weight",
                return_value=({"test_lourd": 1000.0, "test_leger": 10.0}, [])):
            poids = parts._poids_test_normalises(
                unites, "psycopg", ["test_lourd", "test_leger"], par_test)
        self.assertAlmostEqual(poids["tests.test_lourd.Lourd.test_a"], 1000.0)
        self.assertAlmostEqual(sum(poids[t] for t in leger), 10.0)
        self.assertAlmostEqual(sum(poids.values()), 1010.0)


class WorkflowPartsTest(unittest.TestCase):
    """psql ne dépend que du plan, en parallèle de psycopg ; main est hébergée."""

    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.jobs = canon.load_yaml(cls.text)["jobs"]

    def test_psql_ne_depend_que_du_plan(self):
        needs = self.jobs["psql"]["needs"]
        needs = set(needs if isinstance(needs, list) else [needs])
        self.assertEqual(needs, {"plan"})
        # `always()` garde le fail-open : un plan en échec ne saute pas psql.
        self.assertIn("always()", self.jobs["psql"]["if"])
        apres_needs = self.jobs["psycopg-apres"]["needs"]
        apres_needs = set(apres_needs if isinstance(apres_needs, list)
                          else [apres_needs])
        self.assertTrue({"plan", "attente"} <= apres_needs, apres_needs)

    def test_poussee_main_est_hebergee_paquet_reste_sur_le_pool(self):
        exprs = ci_prio.runs_on_by_job(self.text)
        main = ci_prio.push("main", ci_prio.ON)
        self.assertEqual(ci_prio.evaluate(exprs["plan"], main), ci_prio.HOSTED)
        for driver in ("psycopg", "psql"):
            ctx = ci_prio.part(main, driver, 1, {"1": "ameesh-ci-1"})
            self.assertEqual(ci_prio.evaluate(exprs[driver], ctx),
                             ci_prio.HOSTED)
            pkg = ci_prio.push("integration/paquet-h-20261224-01", ci_prio.ON)
            self.assertEqual(ci_prio.evaluate(exprs[driver],
                                              ci_prio.part(pkg, driver, 1, None)),
                             ci_prio.POOL)
        self.assertEqual(ci_prio.evaluate(exprs["plan"],
                                          ci_prio.push("integration/paquet-h-20261224-01",
                                                       ci_prio.ON)),
                         ci_prio.POOL)


class PorteEtPlan11077Test(unittest.TestCase):
    """La poussée main ne réserve, ne bloque et n'attend aucune part de paquet."""

    def test_gate_et_file_ignorent_la_poussee_main(self):
        run = {"id": 10, "path": ".github/workflows/tests.yml", "event": "push",
               "head_branch": "main", "status": "in_progress"}
        self.assertFalse(gate.is_priority_full_run(run, "manaty/ameesh"))
        self.assertEqual(gate.blockers(11, [run], "manaty/ameesh"), [])
        for branch in ("integration/paquet-h-1", "release/2.47"):
            rel = dict(run, head_branch=branch)
            self.assertTrue(gate.is_priority_full_run(rel, "manaty/ameesh"))
        self.assertEqual(queue.run_class({"event": "push", "head_branch": "main"}),
                         "ordinary")
        self.assertEqual(queue.run_class({"event": "push",
                                          "head_branch": "integration/paquet-h-1"}),
                         "prio")

    def test_plan_main_sans_reservation_et_paquet_reserve(self):
        mods = plan.parts.modules()
        contract = plan.read_list(plan.ALWAYS_FILE, mods)
        state = {
            "map": {"commit": "c" * 40, "generated": NOW.isoformat(),
                    "age_h": 0.0, "used": True, "problem": "", "stale": False},
            "sure": True, "phase2_safe": True, "lot_safe": True,
            "phase2_why": "", "unsure": [], "untested": [],
            "unknown_blocks": [], "foundation": [], "changed": 1,
            "always": [], "contract": list(contract),
            "classes": {m: ["P3", ""] for m in mods},
        }
        # #11381 : un paquet qui touche le pilote psql garde la liste pilote,
        # donc la forme 12 + 12 que ce test route (le contrat seul : test_3749).
        nature = {"version_only": False, "docs_only": False, "why": "",
                  "files": ["src/ameesh/db.py"]}

        def make(ref):
            with mock.patch.object(plan, "classify", return_value=dict(state)), \
                    mock.patch.object(plan, "nature", return_value=nature):
                return plan.make_plan("push", {}, NOW, contract_policy=None,
                                      base_ref="", head_ref="", priority=True,
                                      ref=ref, hosts=HOSTS)

        main = make("refs/heads/main")
        out = plan.outputs(main)
        self.assertEqual(main["conclusion"]["reserve"], 0)
        self.assertFalse(main["conclusion"]["priority_pool"])
        self.assertEqual(out["psycopg_apres"], "[]")
        self.assertEqual(out["psycopg_avant"], out["psycopg"])
        self.assertFalse(main["routing"]["routed"])

        pkg = make("refs/heads/integration/paquet-h-20261224-01")
        out_pkg = plan.outputs(pkg)
        self.assertEqual(pkg["conclusion"]["reserve"], plan.CONCLUSION_RESERVE)
        self.assertTrue(pkg["conclusion"]["priority_pool"])
        self.assertTrue(pkg["routing"]["routed"])
        self.assertEqual(len(json.loads(out_pkg["psycopg_apres"])), 5)
        self.assertEqual(len(json.loads(out_pkg["psql"])), 12)


if __name__ == "__main__":
    unittest.main()
