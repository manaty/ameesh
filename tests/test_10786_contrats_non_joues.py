# SPDX-License-Identifier: AGPL-3.0-only
"""#10786 — contrats non concluants : travail non joué ou événement perdu.

Mesure du 18/12 (9 passes, #10766 à #10785) : 381 non concluants sur 387,
dont 189 « module demandé sans test au flux » et 45 « non concluant
(code 0) ». Témoin rejoué sur ameesh-agents-3 (les 43 modules de #10785,
part déportée de 360 s, `--parallel 4 --module-timeout 120 --echeance`) :
la part s'arrête à son échéance, 22 modules dans ses `restants` ; chacun
sortait « sans test au flux » ou « code 0 », aucun n'avait perdu
d'événement. `split_flow` leur donne désormais la raison d'arrêt de la part
(non joué / inachevé) ; « sans test attribué » ne reste qu'à une part
finie. La projection compte les causes (`causes`) pour la mesure
avant/après. Un code zéro, un saut ou une absence de flux ne suffisent
jamais à un vert.
"""
from __future__ import annotations

import json
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from ameesh import packet_contract_proof as proof
from tests.test_8291_nocturne_parts import parts
from tests.test_10657_composeur_contrats_concurrents import NAMES, event, split
from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto


def flow(*tests, fin=None):
    lines = ["ameesh-prevalidation-part=psycopg:1", event(type="debut")]
    for module, name, statut in tests:
        lines.append(event(type="test", module=module, test=name, statut=statut))
    if fin is not None:
        lines.append(event(type="fin", **fin))
    return "\n".join(lines)


STOPPED = {"statut": "interrompu", "raison": "echeance", "duree_s": 354.0,
           "restants": ["test_b", "test_c"]}


class PartArreteeTest(unittest.TestCase):
    def test_restants_nommes_par_la_raison_d_arret(self):
        runs = split(flow(("test_a", "test_a.T.test_1", "succes"),
                          ("test_b", "test_b.T.test_1", "succes"), fin=STOPPED))
        self.assertTrue(runs["tests.test_a"].green)
        started, unstarted = runs["tests.test_b"], runs["tests.test_c"]
        for run in (started, unstarted):
            self.assertTrue(run.inconclusive)
            self.assertNotIn("sans test attribué", run.motive())
            self.assertIn("part arrêtée (echeance) après 354 s", run.motive())
        self.assertTrue(unstarted.motive().startswith("non joué : "))
        self.assertEqual(unstarted.cause(), "part-arretee-avant")
        self.assertTrue(started.motive().startswith("inachevé : "))
        self.assertEqual(started.cause(), "part-arretee-pendant")

    def test_sans_test_attribue_seulement_a_une_part_finie(self):
        runs = split(flow(("test_a", "test_a.T.test_1", "succes"),
                          fin={"statut": "succes", "duree_s": 12.0}), returncode=0)
        self.assertTrue(runs["tests.test_a"].green)
        lost = runs["tests.test_b"]
        self.assertTrue(lost.inconclusive)
        self.assertEqual(lost.cause(), "non-attribue")
        self.assertIn("événements perdus ou mal attribués", lost.motive())

    def test_fin_interrompue_sans_liste_reste_non_jouee(self):
        fin = {key: value for key, value in STOPPED.items() if key != "restants"}
        runs = split(flow(("test_a", "test_a.T.test_1", "succes"), fin=fin))
        self.assertEqual({run.cause() for run in runs.values()},
                         {"part-arretee-avant", "part-arretee-pendant"})

    def test_code_zero_saut_ou_flux_absent_ne_suffisent_pas(self):
        no_flow = split("", returncode=0)
        self.assertTrue(all(run.inconclusive for run in no_flow.values()))
        self.assertEqual({run.cause() for run in no_flow.values()}, {"sans-fin"})
        skipped = split(flow(("test_a", "test_a.T.test_1", "saute"),
                             fin={"statut": "succes"}), returncode=0)
        self.assertFalse(skipped["tests.test_a"].green)
        self.assertEqual(skipped["tests.test_a"].cause(), "saute")


class ProjectionTest(unittest.TestCase):
    def test_causes_comptees_par_feuille(self):
        runs = split(flow(("test_a", "test_a.T.test_1", "succes"),
                          ("test_b", "test_b.T.test_1", "succes"), fin=STOPPED))
        report = auto.ContractPass(
            "h" * 40, "t" * 40,
            auto.merge_contract_runs(sorted(runs), list(runs.values()),
                                     executor="ameesh-agents-3"))
        out = proof.projection(report, base="b" * 40, target="main")
        self.assertEqual(out["causes"], {"part-arretee-avant": 1,
                                         "part-arretee-pendant": 1})
        leaves = {child["modules"][0]: child for child in out["result"]["children"]}
        self.assertNotIn("cause", leaves["tests.test_a"])
        self.assertEqual(leaves["tests.test_c"]["cause"], "part-arretee-avant")
        # la note reste lisible par `read` (clés en plus tolérées)
        item = {"events": [{"id": 1, "note": proof.encode(
            report, base="b" * 40, target="main")}]}
        self.assertIsNotNone(proof.read(item, head="h" * 40, tree="t" * 40,
                                        target="main"))
        json.dumps(out)

    def test_testrun_local_coupe_par_sa_part(self):
        run = auto.TestRun("contrats tests.test_a", ["tests.test_a"], None, "", 1.0,
                           timed_out=True, share_cut=120)
        self.assertEqual(proof.cause(run), "coupe-part")


class RestantsEtRapportTest(unittest.TestCase):
    """#11599 : restants = modules vraiment non joués ; le rapport ne compte
    comme joués jusqu'au bout que les modules sortis de l'interruption."""

    def test_restants_et_inacheves_sont_lus_ensemble(self):
        fin = {"statut": "interrompu", "raison": "echeance", "duree_s": 38.4,
               "restants": ["test_c"], "inacheves": ["test_b"]}
        runs = split(flow(("test_a", "test_a.T.test_1", "succes"),
                          ("test_b", "test_b.T.test_1", "succes"), fin=fin))
        self.assertTrue(runs["tests.test_a"].green)
        self.assertTrue(runs["tests.test_b"].finished is False)
        self.assertTrue(runs["tests.test_b"].inconclusive)
        self.assertEqual(runs["tests.test_b"].cause(), "part-arretee-pendant")
        self.assertTrue(runs["tests.test_c"].inconclusive)
        self.assertEqual(runs["tests.test_c"].cause(), "part-arretee-avant")

    def test_le_rapport_compte_les_modules_finis_sans_la_serie_coupee(self):
        runs = split(flow(("test_a", "test_a.T.test_1", "succes"),
                          ("test_b", "test_b.T.test_1", "succes"), fin=STOPPED))
        merged = auto.merge_contract_runs(sorted(runs), list(runs.values()),
                                          executor="ameesh-agents-3")
        self.assertFalse(merged.finished)
        self.assertEqual(sorted(merged.finished_modules), ["tests.test_a"])
        summary = auto._tests_summary([merged])
        self.assertIn("3 modules dont 1 joués jusqu'au bout", summary)
        self.assertIn("1 non concluant(s)", summary)

    def test_flux_reel_h10_coherent_avec_la_fin(self):
        fixture = pathlib.Path(__file__).with_name("fixtures") / "11599_h10_flow.jsonl"
        lines = fixture.read_text(encoding="utf-8").splitlines()
        meta = json.loads(lines[0])
        events = "\n".join(lines[1:])
        names = {module.removeprefix("tests."): module
                 for module in meta["modules"]}
        with mock.patch.object(auto, "save_test_log", side_effect=lambda run: run):
            runs = auto.split_flow(events, names, host="ameesh-agents-3",
                                   seconds=62.621, returncode=1, timed_out=False,
                                   output="")
        by_module = {run.modules[0]: run for run in runs}
        self.assertEqual(len(runs), 46)
        restants = {"tests." + module for module in meta["restants"]}
        self.assertEqual(len(restants), 34)
        finished = {module for module, run in by_module.items() if run.finished}
        self.assertEqual(finished, set(meta["modules"]) - restants)
        self.assertEqual(len(finished), 12)
        # module entamé du flux réel : non concluant, jamais vert ni « non joué »
        partiel = by_module["tests.test_6085_avatar_connectors"]
        self.assertFalse(partiel.finished)
        self.assertTrue(partiel.inconclusive)
        self.assertEqual(partiel.cause(), "part-arretee-pendant")
        self.assertIn("inachevé", partiel.motive())
        self.assertIn("21 test(s)", partiel.motive())
        # module jamais commencé
        jamais = by_module["tests.test_10831_credential_probe_scope"]
        self.assertEqual(jamais.cause(), "part-arretee-avant")
        self.assertTrue(jamais.motive().startswith("non joué :"))
        merged = auto.merge_contract_runs(meta["modules"], list(runs))
        self.assertEqual(merged.output.count('"type": "fin"'), 1)
        summary = auto._tests_summary([merged])
        self.assertIn("46 modules dont 12 joués jusqu'au bout", summary)
        self.assertNotIn("46 joués jusqu'au bout", summary)
        self.assertIn("part arrêtée (echeance) après 38.4 s", merged.motive())
        self.assertIn("30 module(s) non joué(s)", merged.motive())
        self.assertIn("4 module(s) inachevé(s)", merged.motive())


class CapaciteTest(unittest.TestCase):
    """La cause : une part chargée au-delà de sa borne (sélection, ordre)."""

    def worktree(self, durations):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = pathlib.Path(temporary.name)
        (root / "tests/parts").mkdir(parents=True)
        (root / "tests/parts/durees.json").write_text(json.dumps({"psycopg": durations}))
        return root

    def test_un_contrat_plus_long_que_la_passe_n_est_pas_lance(self):
        root = self.worktree({"test_a": 10.0, "test_long": 3331.0, "test_b": 1178.0})
        with mock.patch.object(auto, "test_driver", return_value="psycopg"):
            over = auto.contract_over_capacity(
                root, ["tests.test_a", "tests.test_long", "tests.test_b"],
                budget=360, lanes=4)
        self.assertEqual(over, {"tests.test_long": 3331.0})

    def test_passe_deportee_sans_le_contrat_hors_capacite(self):
        root = self.worktree({"test_long": 3331.0})
        played = auto.ContractTestRun(
            "contrats", ["tests.test_a"], 0, "", 1.0, executor="ameesh-agents-3",
            children=[auto.TestRun("contrats tests.test_a", ["tests.test_a"], 0,
                                   "Ran 1 test in 0.1s\n\nOK\n", 1.0)])
        tooling = auto.Tooling()
        with mock.patch.object(auto, "test_driver", return_value="psycopg"), \
                mock.patch.object(auto, "run_offloaded_contracts",
                                  return_value=played) as offloaded:
            run = auto.run_contract_modules(
                root, ["tests.test_a", "tests.test_long"], end=time.monotonic() + 360,
                parallel=2, host="ameesh-agents-3", tooling=tooling)
        self.assertEqual(offloaded.call_args.args[1], ["tests.test_a"])
        self.assertEqual(run.executor, "ameesh-agents-3")
        self.assertTrue(run.inconclusive and not run.real_failure)
        skipped = [child for child in run.children if child.over_capacity]
        self.assertEqual([child.modules for child in skipped], [["tests.test_long"]])
        self.assertEqual(skipped[0].cause(), "hors-capacite")
        self.assertIn("4 voie(s)", skipped[0].motive())

    def test_sous_echeance_les_modules_legers_d_abord(self):
        pesees = {"tests.test_503.A": 900.0, "tests.test_503.B": 800.0,
                  "tests.test_l50.C": 1.0, "tests.test_m.D": 5.0}
        shard = sorted(pesees)
        self.assertEqual(parts.legers_d_abord(shard, pesees),
                         ["tests.test_l50.C", "tests.test_m.D",
                          "tests.test_503.A", "tests.test_503.B"])


if __name__ == "__main__":
    unittest.main()
