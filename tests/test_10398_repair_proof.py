# SPDX-License-Identifier: AGPL-3.0-only
"""#10398 (R4, étude #6308) : preuve avant/après liée au plan R3 (A8).

Témoins demandés par le lot : rouge puis vert, vert avant (témoin non
probant), arbre changé après preuve, non-concluant, absence ; aucune porte
affectée.
"""
from __future__ import annotations

import inspect
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from ameesh import fire, freeze_gate, merge_pr, packet_candidates, repair_report
from ameesh import review_designation_pg as designation
from ameesh import repair_proof as rpf
from ameesh import reproduction_plan as rp
from ameesh import work

from .support import PgTestCase

HEAD = "a" * 40
FROZEN = "b" * 40
REFROZEN = "c" * 40
WITNESS = "tests/test_toy_witness.py::Toy::test_double"


def plan(lot=1, head=HEAD, witness=WITNESS):
    return rp.build_plan(lot=lot, symptom_kind="wrong-result", witness=witness,
                         scope=["src/toy_mod.py"], head=head)


def run(state, reason="x"):
    return {"state": state, "reason": reason, "result": {}}


def proof(lot=1, *, before=rpf.RED, after=rpf.GREEN, sha=FROZEN, the_plan=None,
          fallback=False):
    return rpf.build_proof(lot=lot, plan=the_plan or plan(lot),
                           freeze={"id": 9, "sha": sha}, base=HEAD,
                           base_source="gel:9", fallback=fallback,
                           runs={"before": run(before), "after": run(after)})


def report(**overrides):
    at = time.time()
    values = dict(
        project="ameesh", at=at, start=at - 7 * 86400, end=at,
        cohort={"lots": 0, "empreinte_lots": 0, "empreinte_cles": 0,
                "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0},
        alerts=[], occurrences={"notes": 0, "lots": 0}, open_duplicates=[],
        duplicate_links={"lots": 0}, qa_returns={"reprises": 0, "lots": 0},
        staging=[], signal_alerts=[], active={}, journal=[], plans=None)
    values.update(overrides)
    return repair_report.build(**values)


def a8(report_obj):
    return next(cap for cap in report_obj["capabilities"] if cap["id"] == "A8")


class StateTest(unittest.TestCase):
    """Un jeu rend rouge, vert ou non-concluant ; le doute n'est jamais vert."""

    def test_etats_d_un_jeu(self):
        self.assertEqual(rpf.run_state({"loaded": True, "ran": 2, "failures": 1})[0],
                         rpf.RED)
        self.assertEqual(rpf.run_state({"loaded": True, "ran": 1, "errors": 1})[0],
                         rpf.RED)
        self.assertEqual(rpf.run_state({"loaded": True, "ran": 2})[0], rpf.GREEN)
        for doubt in (None, {"timeout": True}, {"loaded": False, "reason": "x"},
                      {"loaded": True, "ran": 0},
                      {"loaded": True, "ran": 2, "skipped": 2}):
            self.assertEqual(rpf.run_state(doubt)[0], rpf.INCONCLUSIVE, doubt)

    def test_verdicts(self):
        self.assertEqual(rpf.verdict(rpf.RED, rpf.GREEN), rpf.PROVEN)
        self.assertEqual(rpf.verdict(rpf.GREEN, rpf.GREEN), rpf.NOT_PROVEN)
        self.assertEqual(rpf.verdict(rpf.RED, rpf.RED), rpf.RED_AFTER)
        for pair in ((rpf.INCONCLUSIVE, rpf.GREEN), (rpf.RED, rpf.INCONCLUSIVE),
                     (rpf.GREEN, rpf.INCONCLUSIVE)):
            self.assertEqual(rpf.verdict(*pair), rpf.INCONCLUSIVE, pair)
        # base repliée : jamais probant, même rouge puis vert
        self.assertEqual(rpf.verdict(rpf.RED, rpf.GREEN, fallback=True),
                         rpf.INCONCLUSIVE)

    def test_nom_pointe_du_temoin(self):
        self.assertEqual(rpf.dotted("tests/test_x.py::Classe::test_cas"),
                         "tests.test_x.Classe.test_cas")
        self.assertEqual(rpf.dotted("tests/sous/test_y.py"), "tests.sous.test_y")


class ClassifyTest(unittest.TestCase):
    """La lecture A8 : dernière preuve, dernier gel, dernier plan."""

    def test_rouge_puis_vert_est_probante(self):
        self.assertEqual(rpf.classify(proof(), freeze_sha=FROZEN, plan=plan()),
                         rpf.PROVEN)
        # lue en texte (pilote psql), la preuve reste la même
        self.assertEqual(rpf.classify(json.dumps(proof()), freeze_sha=FROZEN,
                                      plan=json.dumps(plan())), rpf.PROVEN)

    def test_vert_avant_n_est_pas_probant(self):
        self.assertEqual(rpf.classify(proof(before=rpf.GREEN), freeze_sha=FROZEN,
                                      plan=plan()), rpf.NOT_PROVEN)

    def test_arbre_change_apres_preuve_est_perimee(self):
        self.assertEqual(rpf.classify(proof(), freeze_sha=REFROZEN, plan=plan()),
                         rpf.STALE)
        self.assertEqual(rpf.classify(proof(), freeze_sha=None, plan=plan()),
                         rpf.STALE)
        # un plan changé depuis la preuve : elle ne prouve plus ce plan
        self.assertEqual(rpf.classify(proof(), freeze_sha=FROZEN,
                                      plan=plan(head=REFROZEN)), rpf.STALE)

    def test_non_concluant_reste_distinct(self):
        self.assertEqual(rpf.classify(proof(before=rpf.INCONCLUSIVE),
                                      freeze_sha=FROZEN, plan=plan()),
                         rpf.INCONCLUSIVE)
        # une preuve illisible n'est jamais probante
        self.assertEqual(rpf.classify({"schema": rpf.SCHEMA, "verdict": "vert"},
                                      freeze_sha=FROZEN, plan=plan()),
                         rpf.INCONCLUSIVE)

    def test_base_repliee_ou_non_dite_n_est_jamais_probante(self):
        self.assertEqual(rpf.classify(proof(fallback=True), freeze_sha=FROZEN,
                                      plan=plan()), rpf.INCONCLUSIVE)
        # une preuve qui se dit probante sans base du gel ne l'est pas
        forged = dict(proof(), base={"sha": HEAD, "source": "?"})
        self.assertEqual(forged["verdict"], rpf.PROVEN)
        self.assertEqual(rpf.classify(forged, freeze_sha=FROZEN, plan=plan()),
                         rpf.INCONCLUSIVE)

    def test_absence(self):
        self.assertEqual(rpf.classify(None, freeze_sha=FROZEN, plan=plan()),
                         rpf.ABSENT)

    def test_compteurs_et_lecture_partielle(self):
        rows = [
            {"proof": proof(1), "freeze_sha": FROZEN, "plan": plan(1)},
            {"proof": proof(2, before=rpf.GREEN), "freeze_sha": FROZEN,
             "plan": plan(2)},
            {"proof": proof(3, after=rpf.RED), "freeze_sha": FROZEN, "plan": plan(3)},
            {"proof": proof(4, after=rpf.INCONCLUSIVE), "freeze_sha": FROZEN,
             "plan": plan(4)},
            {"proof": proof(5), "freeze_sha": REFROZEN, "plan": plan(5)},
            {"proof": None, "freeze_sha": None, "plan": None},
        ]
        self.assertEqual(rpf.counts(rows, total=6), {
            "lots": 6, "probantes": 1, "non_probantes": 1, "rouges_apres": 1,
            "non_concluants": 1, "perimees": 1, "sans_preuve": 1,
            "lots_avec_plan": 5, "probantes_sur_plans": 1,
            "part_preuves_probantes_pct": 20.0})
        self.assertIsNone(rpf.counts(rows, total=7))

    def test_rapport_publie_a8_et_n_moins_1_garde_l_inconnue(self):
        cohort = {"lots": 2, "empreinte_lots": 0, "empreinte_cles": 0,
                  "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0}
        rows = [{"proof": proof(1), "freeze_sha": FROZEN, "plan": plan(1)},
                {"proof": None, "freeze_sha": None, "plan": None}]
        cap = a8(report(cohort=cohort, proofs=rows))
        self.assertEqual(cap["counters"]["preuves_verification"], 1)
        self.assertEqual(cap["counters"]["lots_sans_preuve"], 1)
        self.assertEqual(cap["counters"]["non_concluants"], 0)
        # #11145 : part des lots avec plan qui ont une preuve probante
        self.assertEqual(cap["counters"]["lots_avec_plan"], 1)
        self.assertEqual(cap["counters"]["part_preuves_probantes_pct"], 100.0)
        self.assertNotIn("preuves_verification", cap["unknown"])
        legacy = a8(report(cohort=cohort))
        self.assertIsNone(legacy["counters"]["preuves_verification"])
        self.assertIn("preuves_verification", legacy["unknown"])
        partial = a8(report(cohort=cohort, proofs=rows[:1]))
        self.assertIsNone(partial["counters"]["preuves_verification"])

    def test_aucune_porte_ne_lit_la_preuve(self):
        # Aucune condition de fusion : ni gel, ni avis, ni paquet, ni fusion.
        for module in (freeze_gate, packet_candidates, fire, merge_pr):
            self.assertNotIn("repair_proof", inspect.getsource(module), module)


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class ToyRepo:
    """Un dépôt jouet : `double` est faux sur la base, corrigé ensuite."""

    TEST = (
        "import unittest\n"
        "import toy_mod\n\n"
        "class Toy(unittest.TestCase):\n"
        "    def test_double(self):\n"
        "        self.assertEqual(toy_mod.double(3), 6)\n\n"
        "    @unittest.skip('jamais joué')\n"
        "    def test_saute(self):\n"
        "        pass\n")

    def __init__(self, root):
        self.root = root
        _git(root, "init", "-q", "-b", "main")
        _git(root, "config", "user.email", "t@ameesh.invalid")
        _git(root, "config", "user.name", "t")
        os.makedirs(os.path.join(root, "src"))
        os.makedirs(os.path.join(root, "tests"))
        self.write("tests/__init__.py", "")
        self.write("src/toy_mod.py", "def double(x):\n    return x + 2\n")
        self.base = self.commit("base")
        self.write("tests/test_toy_witness.py", self.TEST)
        self.write("src/toy_mod.py", "def double(x):\n    return x * 2\n")
        self.fixed = self.commit("fix")

    def write(self, path, text):
        with open(os.path.join(self.root, path), "w", encoding="utf-8") as fh:
            fh.write(text)

    def commit(self, message):
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", message)
        return _git(self.root, "rev-parse", "HEAD")


class EstablishTest(unittest.TestCase):
    """Les deux jeux réels du témoin, sur des worktrees détachés."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = ToyRepo(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def states(self, runs):
        return runs["before"]["state"], runs["after"]["state"]

    def test_rouge_avant_vert_apres(self):
        runs = rpf.establish(self.repo.root, witness=WITNESS, base=self.repo.base,
                             frozen=self.repo.fixed, timeout_s=120)
        self.assertEqual(self.states(runs), (rpf.RED, rpf.GREEN))
        self.assertEqual(rpf.verdict(*self.states(runs)), rpf.PROVEN)
        # les worktrees du jeu sont retirés
        self.assertNotIn("repair-proof-", _git(self.repo.root, "worktree", "list"))

    def test_temoin_vert_avant(self):
        runs = rpf.establish(self.repo.root, witness=WITNESS, base=self.repo.fixed,
                             frozen=self.repo.fixed, timeout_s=120)
        self.assertEqual(rpf.verdict(*self.states(runs)), rpf.NOT_PROVEN)

    def test_tout_saute_est_non_concluant(self):
        runs = rpf.establish(self.repo.root,
                             witness="tests/test_toy_witness.py::Toy::test_saute",
                             base=self.repo.base, frozen=self.repo.fixed,
                             timeout_s=120)
        self.assertEqual(self.states(runs), (rpf.INCONCLUSIVE, rpf.INCONCLUSIVE))

    def test_temoin_absent_de_l_arbre_gele(self):
        with self.assertRaises(rpf.RepairProofError):
            rpf.establish(self.repo.root, witness="tests/test_absent.py",
                          base=self.repo.base, frozen=self.repo.fixed,
                          timeout_s=120)


class DatabaseTest(PgTestCase):
    """La commande, la preuve déposée et sa lecture A8 en base."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = ToyRepo(self.tmp.name)
        self.at = time.time() + 60
        self.start = self.at - 7 * 86400

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def bug(self, *, with_plan=True, sha=None, base="recorded"):
        lot = work.add(self.db, title="défaut", app="ameesh", type="bug",
                       actor="auteur")["id"]
        if with_plan:
            rp.deposit(self.db, work.get(self.db, lot),
                       plan(lot, head=self.repo.base), actor="auteur")
        if sha:
            self.freeze(lot, sha,
                        base=self.repo.base if base == "recorded" else base)
        return lot

    def freeze(self, lot, sha, *, base=None):
        """Le jalon de gel et, si `base`, la marque de désignation de ce gel
        telle que l'écrit la désignation (#6365 : sa base)."""
        freeze_id = self.db.query(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', %s, 'test', '') RETURNING id", (lot, sha))[0]["id"]
        if base:
            work.note(self.db, lot, designation._mark_note(
                lot, freeze_id, state="designated", required=1, reviewers=(),
                missing=0, why="", authors=(), policy_ref="canon@x", sha=sha,
                base=base), actor="ameesh")
        return freeze_id

    def args(self, lot, **over):
        values = dict(id=lot, repo=self.repo.root,
                      remote="origin", timeout=120, json=True, actor="auteur")
        values.update(over)
        return SimpleNamespace(**values)

    def command(self, lot, **over):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rpf.run(None, self.db, self.args(lot, **over)), 0)
        return json.loads(out.getvalue())

    def read(self):
        return a8(repair_report.read(
            self.db, project="ameesh", now=self.at,
            start=repair_report.iso_z(self.start),
            end=repair_report.iso_z(self.at)))

    def test_commande_depose_une_preuve_probante(self):
        lot = self.bug(sha=self.repo.fixed)
        payload = self.command(lot)
        self.assertEqual(payload["verdict"], rpf.PROVEN)
        self.assertEqual(payload["freeze"]["sha"], self.repo.fixed)
        self.assertEqual(payload["base"]["sha"], self.repo.base)
        self.assertFalse(payload["base"]["fallback"])
        self.assertTrue(payload["base"]["source"].startswith("gel:"))
        self.assertEqual(rpf.latest_for(self.db, lot)["verdict"], rpf.PROVEN)
        cap = self.read()
        self.assertEqual(cap["counters"]["preuves_verification"], 1)
        self.assertEqual(cap["counters"]["lots_sans_preuve"], 0)

    def test_regel_apres_preuve_la_rend_perimee(self):
        lot = self.bug(sha=self.repo.fixed)
        self.command(lot)
        self.freeze(lot, "d" * 40, base=self.repo.base)
        cap = self.read()
        self.assertEqual(cap["counters"]["preuves_perimees"], 1)
        self.assertEqual(cap["counters"]["preuves_verification"], 0)

    def test_base_illisible_repli_non_concluant(self):
        # aucune marque lisible au gel : repli sur le merge-base de la cible,
        # dit « base repliée », compté non concluant malgré rouge puis vert
        _git(self.repo.root, "update-ref", "refs/remotes/origin/main", self.repo.base)
        lot = self.bug(sha=self.repo.fixed, base=None)
        work.note(self.db, lot, designation.mark_prefix(
            lot, self.db.query("SELECT max(id) AS id FROM work_item_milestones"
                               " WHERE work_item_id = %s", (lot,))[0]["id"])
            + " {illisible", actor="ameesh")
        payload = self.command(lot)
        self.assertTrue(payload["base"]["fallback"])
        self.assertEqual(payload["base"]["sha"], self.repo.base)
        self.assertEqual(payload["before"]["state"], rpf.RED)
        self.assertEqual(payload["after"]["state"], rpf.GREEN)
        self.assertEqual(payload["verdict"], rpf.INCONCLUSIVE)
        self.assertIn(rpf.FALLBACK_REASON, rpf.note_for(payload))
        cap = self.read()
        self.assertEqual(cap["counters"]["non_concluants"], 1)
        self.assertEqual(cap["counters"]["preuves_verification"], 0)

    def test_base_lue_sur_la_marque_du_dernier_gel(self):
        lot = self.bug(sha=self.repo.fixed)
        freeze_id = self.db.query(
            "SELECT max(id) AS id FROM work_item_milestones WHERE work_item_id = %s",
            (lot,))[0]["id"]
        self.assertEqual(rpf.recorded_base(self.db, lot, freeze_id), self.repo.base)
        # la marque d'un autre gel ne fournit pas la base de celui-ci
        self.assertIsNone(rpf.recorded_base(self.db, lot, freeze_id + 1000))

    def test_absences_comptees_sans_ecriture(self):
        without_plan = self.bug(with_plan=False, sha=self.repo.fixed)
        without_freeze = self.bug()
        for lot in (without_plan, without_freeze):
            with self.assertRaises(rpf.RepairProofError):
                rpf.run(None, self.db, self.args(lot))
            self.assertIsNone(rpf.latest_for(self.db, lot))
        evolution = work.add(self.db, title="évolution", app="ameesh",
                             type="evolution", actor="auteur")["id"]
        with self.assertRaises(rpf.RepairProofError):
            rpf.run(None, self.db, self.args(evolution))
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_sans_preuve"], 2)
        self.assertEqual(cap["counters"]["preuves_verification"], 0)

    def test_non_concluant_depose_et_compte_a_part(self):
        lot = self.bug(sha=self.repo.fixed)
        stub = lambda tree, witness, timeout_s: {"timeout": True}  # noqa: E731
        out = io.StringIO()
        with redirect_stdout(out):
            rpf.run(None, self.db, self.args(lot), player=stub)
        self.assertEqual(json.loads(out.getvalue())["verdict"], rpf.INCONCLUSIVE)
        cap = self.read()
        self.assertEqual(cap["counters"]["non_concluants"], 1)
        self.assertEqual(cap["counters"]["preuves_verification"], 0)


if __name__ == "__main__":
    unittest.main()
