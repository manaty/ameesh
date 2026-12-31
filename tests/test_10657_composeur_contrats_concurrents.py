# SPDX-License-Identifier: AGPL-3.0-only
"""#10657 — composeur après #10383 : contrats déportés rendus, joués avec les séries.

Mesure du 16/12 (12 porteurs, #10594 à #10653) : 2 sur 12 sous les 15 min
visées par #10383. Chaque passe de contrats rendait 40 délais dépassés sur
43 et exactement 17 tests : ceux de `test_5947`, le seul module joué ici ;
les 40 modules déportés ne rendaient aucun test.

Cause vérifiée : sur le guest, le flux de la part n'est rendu (`cat`) qu'à
la fin de `test-parts.py run`. Le job coupé à sa borne n'arrive jamais au
`cat` : aucun événement ne revient, chaque module est « délai dépassé »,
même ceux que le guest a joués jusqu'au bout. Puis les séries directes ne
partaient qu'après la passe (360 + 540 s bout à bout).

Témoins :

* reproduction réelle du script du guest (`prevalidation.remote_script` et
  la retouche du composeur) sous `timeout`, lanceur factice qui ne finit
  qu'à son `--echeance` : le flux revient, le module terminé est vert, le
  module restant non concluant ;
* `split_flow` crédite un module absent des `restants` d'une part
  interrompue, jamais un module restant ni une fin sans liste ;
* les contrats déportés partent en même temps que les séries
  (`contract_pending`), joués ici ils les précèdent toujours (#9820) ;
* le témoin de contention est relevé au départ de chaque série directe et
  dit avec le motif d'une série coupée.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from unittest import mock

from tests.test_4304_paquet_poussee_precoce import Flux, green, paquet_auto as auto
from tests.test_8291_nocturne_parts import POPEN, REPO, parts

NAMES = {"test_a": "tests.test_a", "test_b": "tests.test_b", "test_c": "tests.test_c"}


def event(**fields):
    return json.dumps(dict(schema="ameesh-test-event/1", **fields))


def interrupted(*tests, restants=("test_b",)):
    lines = ["ameesh-prevalidation-part=psycopg:1", event(type="debut")]
    for module, name, statut in tests:
        lines.append(event(type="test", module=module, test=name, statut=statut))
    fin = {"type": "fin", "statut": "interrompu", "raison": "echeance"}
    if restants is not None:
        fin["restants"] = list(restants)
    lines.append(event(**fin))
    return "\n".join(lines) + "\n"


def split(events, returncode=1, timed_out=False):
    with mock.patch.object(auto, "save_test_log", side_effect=lambda run: run):
        return {run.modules[0]: run for run in auto.split_flow(
            events, NAMES, host="ameesh-agents-3", seconds=300.0,
            returncode=returncode, timed_out=timed_out, output="")}


class PartInterrompueTest(unittest.TestCase):
    def test_un_module_hors_des_restants_est_credite(self):
        runs = split(interrupted(("test_a", "test_a.T.test_1", "succes"),
                                 ("test_b", "test_b.T.test_1", "succes"),
                                 ("test_c", "test_c.T.test_1", "echec")))
        self.assertTrue(runs["tests.test_a"].green)
        # joué en partie, encore dans les restants : jamais vert
        self.assertTrue(runs["tests.test_b"].inconclusive)
        self.assertFalse(runs["tests.test_b"].green)
        self.assertTrue(runs["tests.test_c"].real_failure)

    def test_une_fin_sans_restants_ne_credite_rien(self):
        runs = split(interrupted(("test_a", "test_a.T.test_1", "succes"),
                                 restants=None))
        self.assertTrue(all(run.inconclusive for run in runs.values()))

    def test_un_job_coupe_reste_non_concluant(self):
        runs = split(interrupted(("test_a", "test_a.T.test_1", "succes")),
                     returncode=None, timed_out=True)
        self.assertTrue(all(run.inconclusive and not run.real_failure
                            for run in runs.values()))


#: lanceur factice : un module joué, puis attente de son échéance, comme une
#: part dont les modules suivants ne finissent pas dans la borne
FAKE_PARTS = r'''
import json, sys, time
args = sys.argv[1:]
flow = args[args.index("--flow") + 1]
deadline = float(args[args.index("--echeance") + 1]) if "--echeance" in args else None
def write(**fields):
    with open(flow, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(schema="ameesh-test-event/1", **fields)) + "\n")
write(type="debut")
write(type="test", module="test_a", test="test_a.T.test_1", statut="succes")
while deadline is None or time.time() < deadline:
    time.sleep(0.05)
write(type="fin", statut="interrompu", raison="echeance", restants=["test_b"])
sys.exit(1)
'''


class ScriptDuGuestTest(unittest.TestCase):
    """Le chemin réel : le script envoyé au guest, joué par bash sous borne."""

    def script(self, wait, margin, captured=None):
        captured = captured if captured is not None else {}

        def call(_worktree, _host, script, **kwargs):
            captured["script"] = script
            captured.update(kwargs)
            return None, "run-incomplete"

        with mock.patch.object(auto, "_offload_snapshot", return_value="f" * 40), \
                mock.patch.object(auto, "git", return_value=subprocess.CompletedProcess(
                    [], 0, b"a" * 40, b"")), \
                mock.patch.object(auto, "save_test_log", side_effect=lambda run: run), \
                mock.patch.object(auto, "OFFLOAD_FLOW_MARGIN_S", margin), \
                mock.patch.object(auto, "_offload_call", side_effect=call), \
                contextlib.redirect_stdout(io.StringIO()):
            auto.offload_contract_flow(
                pathlib.Path("."), list(NAMES.values())[:2],
                end=time.monotonic() + wait, host="ameesh-agents-3", parallel=2)
        return captured["script"]

    def play(self, script, cap):
        tmp = tempfile.mkdtemp(prefix="guest-10657-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", tmp], check=False))
        launcher = pathlib.Path(tmp) / "scripts" / "test-parts.py"
        launcher.parent.mkdir()
        launcher.write_text(FAKE_PARTS, encoding="utf-8")
        env = dict(os.environ, AMEESH_TEST_VENV="")
        script = script.replace('py=python3', 'py=%s' % sys.executable)
        # `timeout` tient lieu de la borne du job (`offload --timeout`)
        return subprocess.run(["timeout", str(cap), "bash", "-c", script], cwd=tmp,
                              env=env, capture_output=True, text=True)

    def test_la_part_rend_son_flux_avant_la_borne_du_job(self):
        script = self.script(wait=5, margin=3)
        self.assertRegex(script, r"--echeance \$\(\( debut\+\d+ \)\) --flow ")
        proc = self.play(script, cap=5)
        self.assertNotEqual(proc.returncode, 124, proc.stderr)
        runs = split(proc.stdout, returncode=proc.returncode)
        self.assertTrue(runs["tests.test_a"].green, runs["tests.test_a"].motive())
        self.assertTrue(runs["tests.test_b"].inconclusive)

    def test_l_echeance_et_l_attente_sortent_de_la_borne_de_la_serie(self):
        """#11599 : l'attente du créneau et la préparation du guest sont
        exclues de la série (ready_file/prepare_file/deadline, #11540/#11555)."""
        captured = {}
        self.script(wait=30, margin=3, captured=captured)
        self.assertTrue(captured["ready_file"].endswith("creneau-pret"))
        self.assertTrue(captured["prepare_file"].endswith("preparation-commencee"))
        self.assertIsNotNone(captured["deadline"])
        self.assertEqual(captured["timeout"], captured["wall"])
        self.assertRegex(captured["script"],
                         r"--echeance \$\(\( debut\+\d+ \)\) --flow ")

    def test_sans_echeance_le_job_coupe_ne_rend_rien(self):
        # le constat du 16/12 : la ligne d'avant #10657, coupée par la borne
        script = self.script(wait=5, margin=3)
        script = script.replace(script[script.index(" --echeance"):
                                       script.index(" --flow ")], "")
        proc = self.play(script, cap=2)
        self.assertEqual(proc.returncode, 124)
        self.assertNotIn('"type": "test"', proc.stdout)


class ContratsPendantLesSeriesTest(unittest.TestCase):
    def check(self, pending, seen):
        composition = auto.Composition(
            units=[auto.Unit(1, "%040x" % 1, "%040x" % 11)], discarded=[], head="e" * 40)

        def fake(_tree, label, modules, *, timeout, heavy=False, wall=None,
                 deadline=None):
            seen.append(label)
            return auto.TestRun(label, list(modules), 0, "Ran 1 test in 0.1s\n\nOK\n", 0.1)

        logs: list[str] = []
        with mock.patch.object(auto, "unit_test_modules",
                               side_effect=lambda _w, unit, **_k: ["tests.test_u1"]), \
                mock.patch.object(auto, "local_commits", return_value=set()), \
                mock.patch.object(auto, "contract_modules",
                                  side_effect=AssertionError("passe rejouée")), \
                mock.patch.object(auto.shutil, "which", return_value=None), \
                mock.patch.object(auto, "verify_contract_scope"), \
                mock.patch.object(auto, "run_tests", side_effect=fake):
            runs, faulty, _removals = auto.check_local_tests(
                pathlib.Path("."), composition, timeout=900, base_sha="b" * 40,
                parallel=2, deadline=time.monotonic() + 600,
                contract_pending=pending, legacy_contracts=False,
                select=lambda *_: ({}, ""), log=logs.append)
        return runs, faulty, logs

    def test_la_passe_en_vol_est_attendue_apres_les_series(self):
        pending: Future = Future()
        seen: list[str] = []

        def finish():
            # la passe finit après le départ de la série
            while not seen:
                time.sleep(0.01)
            pending.set_result(auto.ContractPass("d" * 40, "e" * 40, green("contrats")))
        threading.Thread(target=finish, daemon=True).start()
        runs, faulty, logs = self.check(pending, seen)
        self.assertEqual(seen, ["unité #1"])
        self.assertEqual([run.label for run in runs], ["unité #1", "contrats"])
        self.assertEqual(faulty, [])
        self.assertTrue(any("contrats déportés en vol" in line for line in logs), logs)


class FluxComposeurTest(unittest.TestCase):
    def run_flux(self, host):
        seen = {}

        def contracts(*_args, **kwargs):
            seen["local_parallel"] = kwargs.get("local_parallel")
            return auto.ContractPass("d" * 40, "e" * 40, green("contrats"))

        def tests(**kwargs):
            seen["pending"] = kwargs.get("contract_pending")
            seen["report"] = kwargs.get("contract_report")
            return ([green("unité #1")], [], [])

        composition = auto.Composition(
            units=[auto.Unit(1, "%040x" % 1, "%040x" % 11)], discarded=[], head="e" * 40)
        flux = Flux(self, tests=[tests], compositions=[composition], local=True,
                    contracts=contracts, tests_budget=540, contracts_budget=360)
        with mock.patch.object(auto, "offload_host", return_value=host), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(flux.run(), 0)
        return seen

    def test_des_contrats_deportes_partent_avec_les_series(self):
        seen = self.run_flux("ameesh-agents-3")
        self.assertIsNone(seen["report"])
        self.assertIsNotNone(seen["pending"])
        self.assertEqual(seen["pending"].result().run.label, "contrats")
        # les modules exclus du guest, joués ici, n'y prennent qu'une voie
        self.assertEqual(seen["local_parallel"], 1)

    def test_des_contrats_joues_ici_precedent_les_series(self):
        seen = self.run_flux("")
        self.assertIsNone(seen["pending"])
        self.assertIsNotNone(seen["report"])
        self.assertIsNone(seen["local_parallel"])


class TemoinDeContentionTest(unittest.TestCase):
    def test_creneaux_et_charge(self):
        status = {"schema": "ameesh-heavy/1", "limit": 2,
                  "slots": [{"slot": 0, "busy": True}, {"slot": 1, "busy": False}]}
        runner = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, json.dumps(status), ""))
        with mock.patch.object(auto.shutil, "which", return_value="/bin/ameesh"):
            text = auto.contention_witness(contracts_in_flight=True, runner=runner)
        self.assertIn("créneaux heavy 1/2 occupés", text)
        self.assertIn("par cœur", text)
        self.assertIn("contrats déportés en vol", text)

    def test_un_releve_illisible_est_dit(self):
        runner = mock.Mock(side_effect=subprocess.TimeoutExpired("ameesh", 10))
        with mock.patch.object(auto.shutil, "which", return_value="/bin/ameesh"):
            text = auto.contention_witness(runner=runner)
        self.assertIn("créneaux heavy illisibles", text)

    def test_le_motif_d_une_serie_coupee_le_porte(self):
        run = auto.TestRun("unité #1", ["tests.test_u1"], None, "", 220.0,
                           timed_out=True, deadline_cut=212,
                           contention="créneaux heavy 2/2 occupés, charge 0.90 par cœur")
        self.assertIn("au départ : créneaux heavy 2/2 occupés", run.motive())




class PartSerieSousEcheanceTest(unittest.TestCase):
    """B/P1 mty-amh-impl-11 : une part série (une unité, `--parallel 1`) ne
    lisait pas `--echeance` ; coupée par le job, elle perdait son flux."""

    MODULE = "test_940_agregat_bash"

    def jouer(self, popen, echeance):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        chemin = pathlib.Path(tmp.name) / "plan.json"
        chemin.write_text(json.dumps({"parts": {"psycopg": [
            {"part": 1, "of": 1, "label": "contrats", "modules": [self.MODULE]}]},
            "classes": {}}), encoding="utf-8")
        flux = pathlib.Path(tmp.name) / "flux.jsonl"
        args = argparse.Namespace(
            plan=str(chemin), measure=None, driver="psycopg", part=1, parts=1,
            label=None, parallel=1, flow=str(flux), output_durations=None,
            echeance=echeance, module_timeout=None)
        env = {k: v for k, v in os.environ.items()
               if k not in ("AMEESH_TEST_DSN", "AGENT_MESH_TEST_DSN", parts.PARALLEL_ENV)}
        lances = []

        def lancer(commande, **kw):
            lances.append(commande)
            return popen(commande, **kw)
        self.addCleanup(os.chdir, os.getcwd())
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(parts.subprocess, "Popen", side_effect=lancer), \
                contextlib.redirect_stdout(io.StringIO()):
            code = parts.run(args)
        evenements = [json.loads(line) for line in
                      flux.read_text(encoding="utf-8").splitlines()]
        fins = [e for e in evenements if e["type"] == "fin"]
        self.assertEqual(len(fins), 1, evenements)
        self.assertEqual(len(lances), 1, "un seul processus enfant : la part reste série")
        return code, fins[0]

    def test_la_part_serie_s_arrete_a_son_echeance_avec_ses_restants(self):
        def bloquant(*_a, **kw):
            return POPEN([sys.executable, "-c", "import time; time.sleep(60)"],
                         cwd=kw.get("cwd"))
        debut = time.monotonic()
        code, fin = self.jouer(bloquant, time.time() + 1.0)
        # hermeticity: allow — borne haute anti-blocage, pas une mesure de performance
        self.assertLess(time.monotonic() - debut, 30)
        self.assertEqual(code, 1)
        self.assertEqual((fin["statut"], fin["raison"], fin["restants"]),
                         ("interrompu", "echeance", [self.MODULE]))

    def test_la_part_serie_terminee_finit_en_succes(self):
        def termine(commande, **kw):
            script = (
                "import json, sys\n"
                "cmd = sys.argv[1:]\n"
                "plan = json.load(open(cmd[cmd.index('--plan') + 1], encoding='utf-8'))\n"
                "flux = cmd[cmd.index('--flow') + 1]\n"
                "with open(flux, 'a', encoding='utf-8') as fh:\n"
                "    for e in plan['parts']['psycopg']:\n"
                "        for t in e.get('tests', []):\n"
                "            fh.write(json.dumps({'type': 'test', 'module': t.split('.')[1],\n"
                "                                 'test': t, 'statut': 'succes'}) + '\\n')\n")
            return POPEN([sys.executable, "-c", script, *commande[2:]], cwd=kw.get("cwd"))
        os.chdir(REPO)
        code, fin = self.jouer(termine, time.time() + 30.0)
        self.assertEqual(code, 0)
        self.assertEqual(fin["statut"], "succes")


class FileEtTransfertTest(unittest.TestCase):
    """B/P1 mty-amh-impl-11 : file d'attente et transfert avant le départ du
    script sur le guest. L'échéance, évaluée par bash comme sur le guest, doit
    laisser la grâce d'arrêt et le `cat` avant l'annulation du client.
    #11599 : l'attente et la préparation sortent de la borne de la série
    (ready_file/prepare_file) : l'échéance suit le `debut` du script, pas
    l'instant absolu du client."""

    WAIT = 340
    CLIENT = 1_800_000_000.0

    def echeance(self, file_s):
        expression = auto.offload_flow_deadline(self.WAIT, now=self.CLIENT)
        debut = int(self.CLIENT) + file_s
        proc = subprocess.run(["bash", "-c", "debut=%d; echo %s" % (debut, expression)],
                              capture_output=True, text=True, check=True)
        return int(proc.stdout)

    def test_l_echeance_tient_avant_l_annulation_du_client(self):
        grace = 20  # scripts/test-parts.py GRACE_ECHEANCE_S
        for file_s in (0, 25, 45, 120):
            with self.subTest(file_s=file_s):
                echeance = self.echeance(file_s)
                # avec ready_file, le client annule à partir du start du guest
                annulation = (int(self.CLIENT) + file_s + self.WAIT
                              - auto.OFFLOAD_WALL_GRACE_S)
                self.assertLessEqual(echeance + grace + 5, annulation)
                # ni plus tard que la borne du job depuis le départ du script
                self.assertLessEqual(echeance, int(self.CLIENT) + file_s + self.WAIT)

    def test_le_temps_de_serie_ne_depend_pas_de_l_attente(self):
        self.assertEqual(self.echeance(0),
                         int(self.CLIENT) + self.WAIT - auto.OFFLOAD_FLOW_MARGIN_S)
        for file_s in (25, 45, 120):
            self.assertEqual(self.echeance(file_s),
                             int(self.CLIENT) + file_s + self.WAIT
                             - auto.OFFLOAD_FLOW_MARGIN_S)

if __name__ == "__main__":
    unittest.main()
