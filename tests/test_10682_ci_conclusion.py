# SPDX-License-Identifier: AGPL-3.0-only
"""#10682 — la matrice du paquet suivant ne bloque plus la conclusion.

Constat (16/12 16:00:37 UTC, run main 49829924783) : 34 jobs des runners
terminés au vert, l'agrégat requis `tests` et `bilan des impactés` créés et
encore en file à 16:17:24 UTC (23 à 26 min d'attente) : les 24 runners du pool
étaient occupés par les 24 parts du paquet suivant (run 49834804719). Sur les
runs 49805350121 et 49819207080, ces deux jobs démarrent en 4 s et durent
11 à 15 s.

À capacité constante (24 runners, aucune VM en plus, aucune part supprimée),
un run complet du pool prioritaire (12 psql + 12 psycopg) diffère les 5 parts
psycopg les plus légères estimées derrière une porte hébergée
(`scripts/ci-conclusion.py`, `attente`) qui attend la conclusion des runs
complets plus anciens. Les 19 parts immédiates (12 psql + 7 psycopg) + au plus
3 petits jobs (`version` sur PR, `profil nu`, `préflight N-1`) = 22 places :
2 places restent libres pour `tests` et `bilan` du run précédent (11 à 15 s).
La porte libère ensuite les 5 parts ; sans recouvrement elle passe en
quelques secondes, les 24 parts tournent comme avant. Témoins ci-dessous :
plan (répartition), agrégat (refus part rouge/annulée/sautée), porte (lecture
seule, bornée, fail-open), workflow (places, droits, agrégat requis).
"""
from __future__ import annotations

import contextlib
import datetime
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from ameesh import canon

from . import test_940_agregat_bash as t940

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
agregat = t940.agregat


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = _load("test_plan_10682", "test-plan.py")
gate = _load("test_conclusion_10682", "ci-conclusion.py")

PSYCOPG_PARTS = "[%s]" % ", ".join(str(i) for i in range(1, 13))
PSQL_PARTS = "[%s]" % ", ".join(str(i) for i in range(1, 13))
DEFERRED_PARTS = "[%s]" % ", ".join(str(i) for i in range(8, 13))


def _part_jobs(total: int, successes: int) -> list[dict]:
    return [{"name": "psycopg %d/12" % index, "status": "completed",
             "conclusion": "success" if index <= successes else "cancelled"}
            for index in range(1, total + 1)]


def _classify(**over):
    values = dict(event="pull_request", plan="success", version="success",
                  version_only="false", docs_only="false", doc_readers="skipped",
                  psycopg="success", psycopg_parts=PSYCOPG_PARTS,
                  psycopg_apres="success", psycopg_apres_parts=DEFERRED_PARTS,
                  psql="success", psql_parts=PSQL_PARTS)
    values.update(over)
    return agregat.classify(**values)


class PlanSplitTest(unittest.TestCase):
    """Le plan diffère 5 parts psycopg sur un run complet prioritaire."""

    NOW = datetime.datetime(2026, 12, 16, 16, 0,
                            tzinfo=datetime.timezone.utc)

    def setUp(self):
        mods = plan.parts.modules()
        contract = plan.read_list(plan.ALWAYS_FILE, mods)
        self.state = {
            "map": {"commit": "c" * 40, "generated": self.NOW.isoformat(),
                    "age_h": 0.0, "used": True, "problem": "",
                    "stale": False},
            "sure": True, "phase2_safe": True, "lot_safe": True,
            "phase2_why": "", "unsure": [], "untested": [],
            "unknown_blocks": [], "foundation": [], "changed": 1,
            "always": [], "contract": list(contract),
            "classes": {m: ["P3", ""] for m in mods}}

    def _plan(self, event="push", **kw):
        kw.setdefault("base_ref", "")
        kw.setdefault("head_ref", "")
        kw.setdefault("priority", True)
        nature = {"version_only": False, "docs_only": False, "why": "",
                  "files": []}
        shared = {"contracts": list(self.state["contract"]),
                  "full_suite_required": False, "fallback_reasons": []}
        with mock.patch.object(plan, "classify",
                               return_value=dict(self.state)), \
                mock.patch.object(plan, "nature", return_value=nature), \
                mock.patch.object(plan.contract_plan, "build",
                                  return_value=shared):
            return plan.make_plan(event, {}, self.NOW, contract_policy=None, **kw)

    def test_full_priority_run_defers_the_five_lightest_psycopg_parts(self):
        p = self._plan(ref="refs/heads/integration/paquet-h-1")
        out = plan.outputs(p)
        avant = json.loads(out["psycopg_avant"])
        apres = json.loads(out["psycopg_apres"])
        # #11381 : un paquet au contrat psql seul répartit autrement les 24
        # parts (plus de psycopg, moins de psql) ; l'invariant est le pool.
        n_psycopg, n_psql = int(out["psycopg_parts"]), len(json.loads(out["psql"]))
        self.assertEqual(n_psycopg + n_psql, 24)
        self.assertEqual(len(apres), 5)
        self.assertEqual(sorted(avant + apres), list(range(1, n_psycopg + 1)))
        self.assertEqual(json.loads(out["psycopg"]), list(range(1, n_psycopg + 1)))
        self.assertEqual(json.loads(out["psql"]), list(range(1, n_psql + 1)))
        self.assertEqual(p["conclusion"]["reserve"], plan.CONCLUSION_RESERVE)
        self.assertTrue(p["conclusion"]["priority_pool"])
        # Places du pool : 19 parts immédiates + 3 petits jobs au plus = 22,
        # il reste 2 places pour l'agrégat et le bilan du run précédent.
        self.assertEqual(len(avant) + len(json.loads(out["psql"])), 19)
        self.assertEqual(24 - 19 - 3, 2)
        self.assertIn("conclusion gate (#10682)", plan.summary(p))

    def test_lightest_estimates_are_deferred_and_ties_keep_lower_numbers(self):
        psycopg = [
            {"part": i, "of": 12, "label": "psycopg %d/12" % i,
             "modules": ["m"], "estimate_s": float(i * 100)}
            for i in range(1, 13)]
        doc = {"version_only": False, "docs_only": False, "doc_readers": [],
               "parts": {"psycopg": psycopg,
                         "psql": [{"part": i, "of": 12, "modules": ["m"],
                                   "estimate_s": 1.0} for i in range(1, 13)]},
               "conclusion": {"reserve": 5}}
        out = plan.outputs(doc)
        self.assertEqual(json.loads(out["psycopg_avant"]),
                         list(range(6, 13)))
        self.assertEqual(json.loads(out["psycopg_apres"]),
                         list(range(1, 6)))
        # À égalité, les numéros les plus élevés sont différés.
        tie = [dict(part=i, of=5, modules=["m"], estimate_s=10.0)
               for i in range(1, 6)]
        doc["parts"] = {"psycopg": tie, "psql": []}
        doc["conclusion"] = {"reserve": 2}
        out = plan.outputs(doc)
        self.assertEqual(json.loads(out["psycopg_apres"]), [4, 5])

    def test_main_push_is_hosted_and_reserves_nothing(self):
        # #11077 : la poussée main est hébergée hors pool ; elle ne diffère
        # aucune part et ne retient pas les paquets.
        p = self._plan(ref="refs/heads/main")
        out = plan.outputs(p)
        self.assertEqual(out["psycopg_apres"], "[]")
        self.assertEqual(out["psycopg_avant"], out["psycopg"])
        self.assertEqual(p["conclusion"]["reserve"], 0)
        self.assertFalse(p["conclusion"]["priority_pool"])

    def test_every_priority_full_shape_reserves_even_without_host_routing(self):
        cases = {
            "appel paquet": dict(event="workflow_call",
                                 ref="refs/heads/integration/paquet-h-1"),
            "poussée release": dict(event="push", ref="refs/heads/release/2.37"),
            "PR paquet": dict(event="pull_request", ref="refs/pull/700/merge",
                              base_ref="main",
                              head_ref="integration/paquet-h-1", mode="full"),
            "PR release": dict(event="pull_request", ref="refs/pull/701/merge",
                               base_ref="main", head_ref="release/2.37",
                               mode="full"),
            "PR marquée prioritaire": dict(
                event="pull_request", ref="refs/pull/1500/merge",
                base_ref="main", head_ref="lot/1500-x", mode="full"),
        }
        for name, kw in cases.items():
            with self.subTest(name), mock.patch.dict(
                    "os.environ", {"AMEESH_CI_PRIO_PRS": "[1500]"}):
                p = self._plan(**kw)
                out = plan.outputs(p)
                immediate = (len(json.loads(out["psycopg_avant"]))
                             + len(json.loads(out["psql"])))
                self.assertEqual(immediate, 19, name)
                self.assertEqual(len(json.loads(out["psycopg_apres"])), 5, name)
        # Sans routage d'hôte (variable off), le run reste prioritaire : la
        # réservation ne dépend pas de `routing.routed`.
        p = self._plan(ref="refs/heads/integration/paquet-h-1",
                       hosts="off")
        out = plan.outputs(p)
        self.assertNotIn("routing", p)
        self.assertEqual(len(json.loads(out["psycopg_apres"])), 5)

    def test_other_runs_keep_the_whole_matrix_immediately(self):
        cases = {
            "interrupteur off": dict(ref="refs/heads/main", priority=False),
            "PR de lot ordinaire": dict(
                event="pull_request", ref="refs/pull/2/merge",
                base_ref="main", head_ref="lot/2-x"),
            "poussée lot": dict(ref="refs/heads/lot/2-x"),
            "dispatch main": dict(event="workflow_dispatch",
                                  ref="refs/heads/main"),
            "nuit psql": dict(event="schedule",
                              ref="refs/heads/integration/paquet-h-1",
                              psql_full=True),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                p = self._plan(**kw)
                out = plan.outputs(p)
                self.assertEqual(out["psycopg_apres"], "[]", name)
                self.assertEqual(out["psycopg_avant"], out["psycopg"], name)
                self.assertEqual(p["conclusion"]["reserve"], 0, name)

    def test_pull_request_marked_in_prio_prs_only_when_listed(self):
        kw = dict(event="pull_request", ref="refs/pull/1500/merge",
                  base_ref="main", head_ref="lot/1500-x", mode="full")
        with mock.patch.dict("os.environ", {"AMEESH_CI_PRIO_PRS": "[]"}):
            p = self._plan(**kw)
            self.assertEqual(p["conclusion"]["reserve"], 0)
        with mock.patch.dict("os.environ", {"AMEESH_CI_PRIO_PRS": "[1500]"}):
            p = self._plan(**kw)
            self.assertEqual(p["conclusion"]["reserve"], 5)


class AggregateRefusalTest(unittest.TestCase):
    """La famille psycopg reste la somme des deux jobs : jamais de vert muet."""

    def test_both_psycopg_jobs_green_give_green(self):
        result = _classify()
        self.assertEqual(result["state"], agregat.GREEN, result)

    def test_deferred_part_red_or_cancelled_or_timed_out_or_skipped_is_red(self):
        for value in ("failure", "cancelled", "timed_out", "skipped",
                      "abandoned"):
            with self.subTest(value):
                result = _classify(psycopg_apres=value)
                self.assertEqual(result["state"], agregat.RED, result)
                self.assertTrue(any("psycopg" in item for item in
                                    result["red"] + result["missing"]),
                                (result["red"], result["missing"]))

    def test_cancelled_deferred_job_keeps_the_count_of_twelve_planned_parts(self):
        result = _classify(psycopg="success", psycopg_apres="cancelled",
                           psycopg_jobs=_part_jobs(12, 7))
        self.assertEqual(result["state"], agregat.RED)
        self.assertTrue(any("5/12 part(s) annulée(s)" in gap
                            for gap in result["red"]), result["red"])

    def test_principal_red_stays_red_even_with_deferred_green(self):
        result = _classify(psycopg="failure", psycopg_apres="success")
        self.assertEqual(result["state"], agregat.RED)
        self.assertTrue(any(item.startswith("psycopg (")
                            for item in result["red"]), result["red"])

    def test_without_deferred_parts_the_old_classification_is_unchanged(self):
        result = _classify(psycopg_apres="skipped", psycopg_apres_parts="[]")
        self.assertEqual(result["state"], agregat.GREEN, result)


class GateLogicTest(unittest.TestCase):
    """`scripts/ci-conclusion.py` : lecture seule, bornée, fail-open."""

    def test_priority_run_classification_matches_workflow_routing(self):
        def run(path="tests.yml", event="push", branch="main", **extra):
            payload = {"id": 1, "path": ".github/workflows/" + path,
                       "event": event, "head_branch": branch,
                       "display_title": "t", "status": "in_progress"}
            payload.update(extra)
            return payload
        # #11077 : la poussée main est hébergée, jamais prioritaire du pool.
        self.assertFalse(gate.is_priority_full_run(run()))
        self.assertTrue(gate.is_priority_full_run(run(branch="release/2.37")))
        self.assertTrue(gate.is_priority_full_run(
            run(path="paquet.yml", branch="integration/paquet-h-1")))
        self.assertTrue(gate.is_priority_full_run(
            run(event="workflow_dispatch", branch="integration/paquet-h-1")))
        self.assertTrue(gate.is_priority_full_run(
            run(event="pull_request", branch="integration/paquet-h-1")))
        self.assertTrue(gate.is_priority_full_run(
            run(event="pull_request", branch="lot/1-x",
                pull_requests=[{"number": 1, "base": {"ref": "release/2.37"},
                                "head": {"repo": {"full_name": "manaty/ameesh"}}}])))
        self.assertTrue(gate.is_priority_full_run(
            run(event="pull_request", branch="lot/1500-x",
                pull_requests=[{"number": 1500, "base": {"ref": "main"},
                                "head": {"repo": {"full_name": "manaty/ameesh"}}}]),
            prio_prs=frozenset({1500})))
        # Non prioritaires : PR de lot ordinaire, dispatch main, autre workflow.
        for payload in (
                run(event="pull_request", branch="lot/2-x",
                    pull_requests=[{"number": 2, "base": {"ref": "main"},
                                    "head": {"repo": {"full_name": "manaty/ameesh"}}}]),
                run(event="push", branch="main"),
                run(event="workflow_dispatch", branch="main"),
                run(path="psql-nocturne.yml", event="schedule", branch="main"),
                run(path="macos.yml", event="push", branch="release/2.37"),
                run(path="paquet.yml", event="push", branch="main")):
            with self.subTest(payload=payload):
                self.assertFalse(gate.is_priority_full_run(payload))
        # Une PR de fourche est hébergée : jamais comptée.
        fork = run(event="pull_request", branch="integration/paquet-x",
                   head_repository={"full_name": "other/ameesh"})
        self.assertFalse(gate.is_priority_full_run(fork, repo="manaty/ameesh"))
        fork_pr = run(event="pull_request", branch="release/2.37",
                      pull_requests=[{"number": 3,
                                      "base": {"ref": "main"},
                                      "head": {"repo": {"full_name": "o/f"}}}])
        self.assertFalse(gate.is_priority_full_run(fork_pr, repo="manaty/ameesh"))

    def test_blockers_only_older_active_priority_runs_sorted_and_deduped(self):
        runs = [
            {"id": 450, "path": ".github/workflows/tests.yml", "event": "push",
             "head_branch": "release/2.37", "status": "completed"},
            {"id": 400, "path": ".github/workflows/tests.yml", "event": "push",
             "head_branch": "release/2.37", "status": "in_progress"},
            {"id": 400, "path": ".github/workflows/tests.yml", "event": "push",
             "head_branch": "release/2.37", "status": "queued"},
            {"id": 350, "path": ".github/workflows/paquet.yml", "event": "push",
             "head_branch": "integration/paquet-h-1", "status": "queued"},
            {"id": 300, "path": ".github/workflows/tests.yml",
             "event": "request", "head_branch": "lot/x",
             "status": "in_progress"},
            {"id": 420, "path": ".github/workflows/tests.yml", "event": "push",
             "head_branch": "main", "status": "in_progress"},
            {"id": 600, "path": ".github/workflows/tests.yml", "event": "push",
             "head_branch": "main", "status": "in_progress"},
        ]
        found = gate.blockers(500, runs, repo="")
        self.assertEqual([item["id"] for item in found], [350, 400])

    def test_wait_returns_immediately_without_blocker(self):
        calls = []
        result = gate.wait_for_older(
            500, lambda: calls.append(1) or [], sleep=lambda _s: None,
            clock=lambda: 0.0)
        self.assertEqual(result["state"], "libre")
        self.assertEqual(result["waited_s"], 0.0)
        self.assertEqual(len(calls), 1)

    def test_wait_releases_once_older_run_completes(self):
        older = {"id": 400, "path": ".github/workflows/tests.yml",
                 "event": "push", "head_branch": "release/2.37",
                 "display_title": "tests [release/2.37]", "status": "in_progress"}
        sequence = [[older], [older], []]
        now = [0.0]
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            now[0] += seconds

        logs = []
        result = gate.wait_for_older(
            500, lambda: sequence.pop(0), interval=20.0, max_wait=600.0,
            sleep=sleep, clock=lambda: now[0], log=logs.append)
        self.assertEqual(result["state"], "libre")
        self.assertEqual(result["waited_s"], 40.0)
        self.assertEqual(slept, [20.0, 20.0])
        self.assertEqual(len([line for line in logs if "attente" in line]), 1)
        self.assertTrue(any("aucun run complet" in line for line in logs))

    def test_wait_bounded_timeout_fails_open(self):
        older = {"id": 400, "path": ".github/workflows/tests.yml",
                 "event": "push", "head_branch": "release/2.37",
                 "display_title": "tests [release]", "status": "in_progress"}
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        result = gate.wait_for_older(
            500, lambda: [older], interval=2.0, max_wait=5.0,
            sleep=sleep, clock=lambda: now[0])
        self.assertEqual(result["state"], "timeout")
        self.assertGreaterEqual(result["waited_s"], 5.0)
        self.assertTrue(any("#400" in item for item in result["blockers"]))

    def test_persistent_api_error_fails_open_after_grace_and_transient_recovers(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        def failing():
            raise gate.GateError("HTTP 503")

        result = gate.wait_for_older(
            500, failing, interval=1.0, max_wait=100.0, error_grace=3.0,
            sleep=sleep, clock=lambda: now[0])
        self.assertEqual(result["state"], "error")
        self.assertGreaterEqual(result["waited_s"], 3.0)
        self.assertIn("HTTP 503", result["error"])
        now[0] = 0.0
        calls = [0]

        def flaky():
            calls[0] += 1
            if calls[0] == 1:
                raise gate.GateError("panne passagère")
            return []

        result = gate.wait_for_older(
            500, flaky, interval=1.0, max_wait=100.0, error_grace=5.0,
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
            clock=lambda: now[0])
        self.assertEqual(result["state"], "libre")
        self.assertEqual(calls[0], 2)

    def test_priority_pr_list_parsing(self):
        self.assertEqual(gate.parse_prio_prs("[1500, \"1501\", true, 7]"),
                         frozenset({1500, 1501, 7}))
        self.assertEqual(gate.parse_prio_prs(""), frozenset())
        self.assertEqual(gate.parse_prio_prs("not json"), frozenset())

    def test_main_fail_open_summary_and_bad_arguments(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(["--repo", "o/r", "--run-id", "abc"]), 2)
        with tempfile.TemporaryDirectory() as tmp:
            summary = pathlib.Path(tmp, "summary.md")
            timeout_result = {"state": "timeout", "waited_s": 3600.0,
                              "blockers": [], "error": ""}
            out = io.StringIO()
            with mock.patch.object(gate, "wait_for_older",
                                   return_value=timeout_result), \
                    mock.patch.dict("os.environ", {"GH_TOKEN": "x"}), \
                    contextlib.redirect_stdout(out):
                code = gate.main(["--repo", "o/r", "--run-id", "500",
                                  "--interval", "1", "--max-wait", "1",
                                  "--error-grace", "1",
                                  "--summary", str(summary)])
            self.assertEqual(code, 0)
            self.assertIn("::warning", out.getvalue())
            self.assertIn("fail-open", out.getvalue())
            self.assertIn("Délai maximal atteint", summary.read_text(
                encoding="utf-8"))
            # Un run sans aîné rend la main sans attente.
            out = io.StringIO()
            fake = mock.Mock()
            fake.active_runs.return_value = []
            with mock.patch.object(gate, "GitHubReader", return_value=fake), \
                    mock.patch.dict("os.environ", {"GH_TOKEN": "x"}), \
                    contextlib.redirect_stdout(out):
                code = gate.main(["--repo", "o/r", "--run-id", "500",
                                  "--interval", "1", "--max-wait", "1",
                                  "--error-grace", "1"])
            self.assertEqual(code, 0)
            self.assertIn("Aucun run complet plus ancien", out.getvalue())

    def test_gate_is_read_only_and_never_interrupts_a_run(self):
        source = (ROOT / "scripts" / "ci-conclusion.py").read_text(encoding="utf-8")
        self.assertIn('method="GET"', source)
        self.assertNotIn("method=\"POST\"", source)
        self.assertNotIn("/cancel", source)
        self.assertNotIn("cancel-in-progress", source)



class WorkflowWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = canon.load_yaml(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
        cls.psycopg = cls.jobs["psycopg"]
        cls.apres = cls.jobs["psycopg-apres"]
        cls.attente = cls.jobs["attente"]

    def test_plan_publishes_the_split_outputs_and_reads_marked_prs(self):
        outputs = self.jobs["plan"]["outputs"]
        self.assertEqual(outputs["psycopg_avant"],
                         "${{ steps.plan.outputs.psycopg_avant }}")
        self.assertEqual(outputs["psycopg_apres"],
                         "${{ steps.plan.outputs.psycopg_apres }}")
        self.assertIn("AMEESH_CI_PRIO_PRS",
                      json.dumps(self.jobs["plan"]["steps"]))

    def test_matrix_split_keeps_all_twelve_parts_and_same_job_definition(self):
        self.assertEqual(self.psycopg["strategy"]["matrix"]["part"],
                         "${{ fromJSON(needs.plan.outputs.psycopg_avant) }}")
        self.assertEqual(self.apres["strategy"]["matrix"]["part"],
                         "${{ fromJSON(needs.plan.outputs.psycopg_apres) }}")
        self.assertEqual(self.apres["name"], self.psycopg["name"])
        self.assertEqual(self.apres["runs-on"], self.psycopg["runs-on"])
        self.assertEqual(self.apres["steps"], self.psycopg["steps"])
        self.assertEqual(self.apres["timeout-minutes"],
                         self.psycopg["timeout-minutes"])
        self.assertEqual(self.apres["needs"], ["plan", "attente"])
        cond = self.apres["if"]
        self.assertIn("always()", cond)
        self.assertIn("!cancelled()", cond)
        self.assertIn("needs.plan.outputs.psycopg_apres != '[]'", cond)
        # Même emplacement que l'autre job, placements et contrat inchangés.
        self.assertIn("psycopg_hosts", self.apres["runs-on"])
        self.assertEqual(self.apres["permissions"]["checks"], "write")

    def test_gate_job_is_hosted_read_only_and_fail_open(self):
        job = self.attente
        self.assertEqual(job["runs-on"], "ubuntu-24.04")
        self.assertTrue(job["continue-on-error"])
        self.assertGreaterEqual(job["timeout-minutes"], 62)
        self.assertEqual(job["permissions"],
                         {"contents": "read", "actions": "read"})
        self.assertEqual(job["needs"], "plan")
        self.assertIn("needs.plan.result == 'success'", job["if"])
        steps = json.dumps(job["steps"], ensure_ascii=False)
        self.assertIn("scripts/ci-conclusion.py", steps)
        self.assertIn("GITHUB_API_URL", steps)
        self.assertIn("GITHUB_STEP_SUMMARY", steps)
        self.assertIn("AMEESH_CI_PRIO_PRS", json.dumps(job.get("env")))
        self.assertNotIn("contents: write", json.dumps(job))
        self.assertNotIn("actions: write", json.dumps(job))

    def test_aggregate_bilan_and_fs_class_wait_for_the_deferred_matrix(self):
        self.assertIn("psycopg-apres", self.jobs["tests"]["needs"])
        self.assertIn("always()", self.jobs["tests"]["if"])
        self.assertIn("'tests'", self.jobs["tests"]["name"])
        bilan = self.jobs["bilan"]
        self.assertIn("psycopg-apres", bilan["needs"])
        self.assertIn("always()", bilan["if"])
        fs = self.jobs["fs-class"]
        self.assertEqual(fs["needs"], ["plan", "attente"])
        self.assertIn("always()", fs["if"])
        run_tests = next(step["run"] for step in self.jobs["tests"]["steps"]
                         if "bilan des parts" in str(step.get("name")))
        self.assertIn('--psycopg-apres "${{ needs.psycopg-apres.result }}"',
                      run_tests)
        self.assertIn("--psycopg-apres-parts '${{ needs.plan.outputs.psycopg_apres }}'",
                      run_tests)
        # L'arrêt anticipé et la porte restent hors des needs de `tests`.
        self.assertNotIn("arret-anticipe", self.jobs["tests"]["needs"])
        self.assertNotIn("attente", self.jobs["tests"]["needs"])


if __name__ == "__main__":
    unittest.main()
