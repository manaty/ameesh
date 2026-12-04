# SPDX-License-Identifier: AGPL-3.0-only
"""#9793 — un check requis rouge d'un run annulé et remplacé sur la même tête
ne retient pas la fusion.

Constat (04/12, paquet h-20261204-09, PR #7086, tête 8d82f6fbcc3b) : le run
47337934035, annulé, laisse un check requis `tests` FAILURE ; son remplaçant
47348185472 conclut `tests` SUCCESS sur la même tête, et GitHub tient la
protection pour satisfaite (`mergeStateStatus=CLEAN`). La garde d'auto-merge
lisait le rouge périmé et retenait la fusion.

La règle : un check requis négatif dont l'exécution Actions est
`completed`/`cancelled` est remplacé par le check run **plus récent** du même
nom, de la même application et du même workflow, `SUCCESS` sur la même tête —
et dont l'exécution est `completed`/`success`. Le remplaçant doit en outre
être le **dernier** check run pertinent du nom : un rouge plus récent ou un
check encore en cours, même du même workflow, ne se masque pas derrière un
vert intermédiaire quand le rollup est en retard (B de cx2 et de l'auditeur).
Tout le reste garde la porte fermée : un vrai rouge de test, un workflow
homonyme, une date absente, un remplaçant encore en cours, une lecture
impossible. Le témoin couvre aussi le passage complet de l'auto-merge d'un
paquet, la porte lisant parfois un rollup de PR en retard de quelques secondes.
"""
from __future__ import annotations

import json
import types
import unittest

from ameesh import fire

from . import test_2813_packet_auto_merge as auto

SLUG = "manaty/ameesh"
SHA = "8d82f6fbcc3bf6bb4ae37b9512568789216b1643"
APP = 15368
WORKFLOW = 374908092
OLD_RUN = 47337934035
NEW_RUN = 47348185472
OLD_JOB = 145085331872
NEW_JOB = 145119962922

OLD_CHECK = {
    "name": "tests", "id": OLD_JOB, "status": "completed",
    "conclusion": "failure", "head_sha": SHA, "app": {"id": APP},
    "check_suite": {"id": 128013673890},
    "started_at": "2026-12-04T13:39:21Z",
    "completed_at": "2026-12-04T13:39:32Z",
    "details_url": "https://github.com/%s/actions/runs/%d/job/%d"
                   % (SLUG, OLD_RUN, OLD_JOB),
}
NEW_CHECK = {
    "name": "tests", "id": NEW_JOB, "status": "completed",
    "conclusion": "success", "head_sha": SHA, "app": {"id": APP},
    "check_suite": {"id": 128041551381},
    "started_at": "2026-12-04T14:37:03Z",
    "completed_at": "2026-12-04T14:37:15Z",
    "details_url": "https://github.com/%s/actions/runs/%d/job/%d"
                   % (SLUG, NEW_RUN, NEW_JOB),
}
INTERMEDIATE_RUN = 47344000000
LATEST_RUN = 47347000000
INTERMEDIATE_JOB = 145105000000
LATEST_JOB = 145110000000


def check(run, job, conclusion, started, completed, *, status="completed"):
    """Un check run de la tête, dans la forme REST de `_head_check_runs`."""
    return {
        "name": "tests", "id": job, "status": status,
        "conclusion": conclusion, "head_sha": SHA, "app": {"id": APP},
        "check_suite": {"id": job},
        "started_at": started,
        "completed_at": completed,
        "details_url": "https://github.com/%s/actions/runs/%d/job/%d"
                       % (SLUG, run, job),
    }


# Le vert intermédiaire du B de cx2 : postérieur au rouge annulé, mais pas le
# dernier état du nom sur la tête.
INTERMEDIATE_CHECK = check(INTERMEDIATE_RUN, INTERMEDIATE_JOB, "success",
                           "2026-12-04T13:50:00Z", "2026-12-04T13:50:12Z")
# Le dernier rouge, même workflow : sans la règle du dernier check, il serait
# masqué par le vert intermédiaire quand le rollup ne montre que le rouge annulé.
LATEST_RED_CHECK = check(LATEST_RUN, LATEST_JOB, "failure",
                         "2026-12-04T14:00:00Z", "2026-12-04T14:00:12Z")
LATEST_GREEN_CHECK = check(LATEST_RUN, LATEST_JOB, "success",
                           "2026-12-04T14:00:00Z", "2026-12-04T14:00:12Z")
LATEST_PENDING_CHECK = check(LATEST_RUN, LATEST_JOB, "",
                             "2026-12-04T14:00:00Z", None,
                             status="in_progress")
RUN = {
    OLD_RUN: {"id": OLD_RUN, "status": "completed", "conclusion": "cancelled",
              "head_sha": SHA, "workflow_id": WORKFLOW,
              "path": ".github/workflows/tests.yml"},
    NEW_RUN: {"id": NEW_RUN, "status": "completed", "conclusion": "success",
              "head_sha": SHA, "workflow_id": WORKFLOW,
              "path": ".github/workflows/tests.yml"},
}


def run_proof(run, conclusion, *, status="completed"):
    return {"id": run, "status": status, "conclusion": conclusion,
            "head_sha": SHA, "workflow_id": WORKFLOW,
            "path": ".github/workflows/tests.yml"}


def rollup(check, *, suite=None):
    """L'entrée `statusCheckRollup` de `check` (forme `gh pr view`)."""
    return {"__typename": "CheckRun", "workflowName": "tests",
            "name": check["name"], "status": check["status"].upper(),
            "conclusion": check["conclusion"].upper(),
            "startedAt": check["started_at"],
            "completedAt": check["completed_at"],
            "checkSuiteId": suite,
            "detailsUrl": check["details_url"]}


class HeadGh:
    """Le `gh` des check runs de la tête et des exécutions Actions."""

    def __init__(self, *, check_runs=(OLD_CHECK, NEW_CHECK), runs=None,
                 check_error=False):
        self.check_runs = list(check_runs)
        self.runs = dict(RUN if runs is None else runs)
        self.check_error = check_error
        self.calls: list[list[str]] = []

    def __call__(self, args, timeout=60.0):
        args = list(args)
        self.calls.append(args)
        if args[:1] != ["api"]:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="unexpected")
        if "--paginate" in args:
            if self.check_error:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="gh: Not Found (HTTP 404)")
            return types.SimpleNamespace(
                returncode=0, stderr="",
                stdout=json.dumps([{"total_count": len(self.check_runs),
                                    "check_runs": self.check_runs}]))
        path = args[-1]
        if "/actions/runs/" in path:
            run = self.runs.get(int(path.rsplit("/", 1)[1]))
            if run is None:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="not found")
            return types.SimpleNamespace(returncode=0, stderr="",
                                         stdout=json.dumps(run))
        return types.SimpleNamespace(returncode=1, stdout="", stderr="unexpected")


def _gate(rollup_entries, gh, *, required=(("tests", None),), provenance=None):
    return fire._required_gate(required, list(rollup_entries), provenance,
                               slug=SLUG, gh=gh, head=SHA)


class CancelledCheckSupersessionTest(unittest.TestCase):
    """La porte du feu et de `merge-pr` sur un run annulé et remplacé."""

    def test_the_incident_opens_on_a_stale_rollup(self):
        # le rollup de la PR ne montre encore que le rouge du run annulé : la
        # lecture fraîche de la tête prouve le vert plus récent.
        gh = HeadGh()
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh), ([], []))
        # un vrai rouge ne paie d'abord que la lecture de son exécution ; la
        # tête n'est relue qu'une fois l'annulation prouvée.
        self.assertEqual(gh.calls[0][-1],
                         "repos/%s/actions/runs/%d" % (SLUG, OLD_RUN))
        self.assertEqual(len([call for call in gh.calls
                              if "--paginate" in call]), 1)
        self.assertTrue(any("/actions/runs/%d" % NEW_RUN in call[-1]
                            for call in gh.calls))

    def test_the_incident_opens_with_both_check_runs_in_the_rollup(self):
        # deux suites distinctes : `latest_rollup` les garde toutes les deux,
        # c'est la preuve du remplacement qui départage.
        gh = HeadGh()
        self.assertEqual(
            _gate([rollup(OLD_CHECK, suite=1), rollup(NEW_CHECK, suite=2)], gh),
            ([], []))

    def test_the_same_proof_serves_an_imposed_application(self):
        gh = HeadGh()
        provenance = fire._head_check_runs(SLUG, SHA, gh=gh)
        self.assertEqual(
            _gate([rollup(OLD_CHECK)], gh,
                  required=(("tests", APP),), provenance=provenance),
            ([], []))

    def test_the_strict_gap_used_by_merge_pr_also_opens(self):
        # `merge-pr` lit `_required_gap` (strict) : la même preuve de
        # remplacement doit y passer, pas seulement à la porte des paquets.
        self.assertEqual(
            fire._required_gap((("tests", None),), [rollup(OLD_CHECK)],
                               None, slug=SLUG, gh=HeadGh(), head=SHA),
            [])

    def test_a_run_that_was_not_cancelled_keeps_the_gate_closed(self):
        runs = dict(RUN)
        runs[OLD_RUN] = dict(RUN[OLD_RUN], conclusion="failure")
        gh = HeadGh(runs=runs)
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh)[0],
                         ["tests (FAILURE)"])
        # un rouge non annulé ne déclenche pas la lecture des check runs de la
        # tête : une seule lecture d'exécution suffit à refuser.
        self.assertFalse([call for call in gh.calls if "--paginate" in call])

    def test_a_later_green_of_another_workflow_does_not_replace(self):
        runs = dict(RUN)
        runs[NEW_RUN] = dict(RUN[NEW_RUN], workflow_id=777,
                             path=".github/workflows/tests-copy.yml")
        self.assertEqual(_gate([rollup(OLD_CHECK)], HeadGh(runs=runs))[0],
                         ["tests (FAILURE)"])

    def test_a_cancelled_run_without_a_later_green_keeps_the_gate_closed(self):
        self.assertEqual(
            _gate([rollup(OLD_CHECK)], HeadGh(check_runs=[OLD_CHECK]))[0],
            ["tests (FAILURE)"])

    def test_a_later_check_that_did_not_conclude_does_not_replace(self):
        runs = dict(RUN)
        runs[NEW_RUN] = dict(RUN[NEW_RUN], status="in_progress", conclusion="")
        self.assertEqual(_gate([rollup(OLD_CHECK)], HeadGh(runs=runs))[0],
                         ["tests (FAILURE)"])

    def test_a_later_red_does_not_replace(self):
        runs = dict(RUN)
        runs[NEW_RUN] = dict(RUN[NEW_RUN], conclusion="failure")
        self.assertEqual(_gate([rollup(OLD_CHECK)], HeadGh(runs=runs))[0],
                         ["tests (FAILURE)"])

    def test_a_latest_red_masks_an_intermediate_green(self):
        # B de cx2 : le rollup en retard ne montre que le rouge annulé ; la
        # provenance porte l'ancien rouge, un vert intermédiaire et le dernier
        # rouge du même workflow. Le vert intermédiaire ne doit pas ouvrir la
        # porte à la place du dernier état.
        runs = {OLD_RUN: run_proof(OLD_RUN, "cancelled"),
                INTERMEDIATE_RUN: run_proof(INTERMEDIATE_RUN, "success"),
                LATEST_RUN: run_proof(LATEST_RUN, "failure")}
        gh = HeadGh(check_runs=[OLD_CHECK, INTERMEDIATE_CHECK, LATEST_RED_CHECK],
                    runs=runs)
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh)[0],
                         ["tests (FAILURE)"])

    def test_a_latest_pending_check_masks_an_intermediate_green(self):
        runs = {OLD_RUN: run_proof(OLD_RUN, "cancelled"),
                INTERMEDIATE_RUN: run_proof(INTERMEDIATE_RUN, "success"),
                LATEST_RUN: run_proof(LATEST_RUN, "", status="in_progress")}
        gh = HeadGh(check_runs=[OLD_CHECK, INTERMEDIATE_CHECK,
                                LATEST_PENDING_CHECK], runs=runs)
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh)[0],
                         ["tests (FAILURE)"])

    def test_a_pending_check_started_before_the_green_finished_masks_it(self):
        # B de l'auditeur : le vert 13:50:00→13:50:12, l'attente démarre à
        # 13:50:06 et court encore. Comparer le début de l'attente à la fin du
        # vert la ferait passer pour antérieure ; GitHub, lui, attend sa
        # conclusion. Tout check en cours du nom ferme la porte.
        pending = check(LATEST_RUN, LATEST_JOB, "",
                        "2026-12-04T13:50:06Z", None, status="in_progress")
        runs = {OLD_RUN: run_proof(OLD_RUN, "cancelled"),
                INTERMEDIATE_RUN: run_proof(INTERMEDIATE_RUN, "success"),
                LATEST_RUN: run_proof(LATEST_RUN, "", status="in_progress")}
        gh = HeadGh(check_runs=[OLD_CHECK, INTERMEDIATE_CHECK, pending],
                    runs=runs)
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh)[0],
                         ["tests (FAILURE)"])

    def test_the_latest_green_is_the_replacement(self):
        # Le dernier état vert, lui, remplace bien l'ancien rouge annulé.
        runs = {OLD_RUN: run_proof(OLD_RUN, "cancelled"),
                INTERMEDIATE_RUN: run_proof(INTERMEDIATE_RUN, "success"),
                LATEST_RUN: run_proof(LATEST_RUN, "success")}
        gh = HeadGh(check_runs=[OLD_CHECK, INTERMEDIATE_CHECK,
                                LATEST_GREEN_CHECK], runs=runs)
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh), ([], []))

    def test_a_later_green_of_another_app_does_not_mask_a_latest_red(self):
        # Sans app imposée, le dernier check pertinent se lit toutes
        # applications confondues : un vert d'une autre source ne masque pas un
        # rouge plus récent du nom.
        other = dict(LATEST_PENDING_CHECK, app={"id": 999},
                     conclusion="failure", status="completed",
                     completed_at="2026-12-04T14:10:00Z")
        runs = {OLD_RUN: run_proof(OLD_RUN, "cancelled"),
                INTERMEDIATE_RUN: run_proof(INTERMEDIATE_RUN, "success"),
                LATEST_RUN: run_proof(LATEST_RUN, "success")}
        gh = HeadGh(check_runs=[OLD_CHECK, INTERMEDIATE_CHECK,
                                LATEST_GREEN_CHECK, other], runs=runs)
        self.assertEqual(_gate([rollup(OLD_CHECK)], gh)[0],
                         ["tests (FAILURE)"])

    def test_an_unreadable_head_keeps_the_gate_closed(self):
        self.assertEqual(
            _gate([rollup(OLD_CHECK)], HeadGh(check_error=True))[0],
            ["tests (FAILURE)"])

    def test_without_a_reader_nothing_is_replaced(self):
        self.assertEqual(_gate([rollup(OLD_CHECK)], None)[0],
                         ["tests (FAILURE)"])

    def test_a_missing_date_is_not_an_order_proof(self):
        newer = dict(NEW_CHECK)
        newer.pop("started_at")
        newer.pop("completed_at")
        newer["id"] = OLD_CHECK["id"]
        self.assertEqual(
            _gate([rollup(OLD_CHECK)], HeadGh(check_runs=[OLD_CHECK, newer]))[0],
            ["tests (FAILURE)"])

    def test_ready_pr_opens_on_the_stale_rollup(self):
        view = {"number": 7086, "draft": False, "base": "main", "head": SHA,
                "branch": "integration/paquet-h-20261204-09",
                "rollup": [rollup(OLD_CHECK)], "ci": "red", "ci_rule": "red"}
        self.assertEqual(
            fire.ready_pr(view, target="main", project=None, frozen=SHA,
                          required=(("tests", None),), slug=SLUG, gh=HeadGh()),
            (True, ""))

    def test_ready_pr_keeps_a_real_red(self):
        runs = dict(RUN)
        runs[OLD_RUN] = dict(RUN[OLD_RUN], conclusion="failure")
        view = {"number": 7086, "draft": False, "base": "main", "head": SHA,
                "branch": "integration/paquet-h-20261204-09",
                "rollup": [rollup(OLD_CHECK)], "ci": "red", "ci_rule": "red"}
        ok, why = fire.ready_pr(view, target="main", project=None, frozen=SHA,
                                required=(("tests", None),), slug=SLUG,
                                gh=HeadGh(runs=runs))
        self.assertFalse(ok)
        self.assertIn("tests (FAILURE)", why)


class ReplacedRunFakeGh(auto.FakeGh):
    """La forme exacte du constat : la vue de la PR est en retard (le rouge du
    run annulé seul), la tête porte le rouge et le vert plus récent."""

    def __init__(self, *, old_conclusion="cancelled"):
        super().__init__(tests="success")
        self.old_conclusion = old_conclusion

    def answer(self, args):
        args = list(args)
        path = args[-1] if args else ""
        if args[:1] == ["api"] and "/commits/" in path \
                and "/check-runs" in path:
            return 0, json.dumps([
                {"total_count": 2,
                 "check_runs": [dict(check, head_sha=auto.HEAD)
                                for check in (OLD_CHECK, NEW_CHECK)]}]), ""
        if args[:1] == ["api"] and path.endswith("/actions/runs/%d" % OLD_RUN):
            return 0, json.dumps(dict(RUN[OLD_RUN], head_sha=auto.HEAD,
                                      conclusion=self.old_conclusion)), ""
        if args[:1] == ["api"] and path.endswith("/actions/runs/%d" % NEW_RUN):
            return 0, json.dumps(dict(RUN[NEW_RUN], head_sha=auto.HEAD)), ""
        if args[:2] == ["pr", "view"]:
            return 0, json.dumps({
                "state": "OPEN", "headRefOid": auto.HEAD,
                "headRefName": "integration/paquet-h-20261020-0500",
                "baseRefName": "main", "isDraft": False,
                "autoMergeRequest": None,
                "statusCheckRollup": [rollup(OLD_CHECK)]}), ""
        return super().answer(args)


class CancelledRunPassTest(auto.Journal):
    """Le passage complet de l'auto-merge fusionne la tête remplacée."""

    def check(self, gh, **kw):
        from ameesh import packet_automerge
        return packet_automerge.check(None, None, auto.LOT, gh=gh, **kw)

    def test_a_cancelled_red_is_replaced_by_a_later_green_on_the_same_head(self):
        self.armed()
        gh = ReplacedRunFakeGh()
        out = self.check(gh)
        self.assertEqual(out["result"], "merged", out)
        self.assertEqual(gh.landed, [("main", auto.HEAD)])

    def test_a_real_red_run_still_holds_the_pass(self):
        self.armed()
        gh = ReplacedRunFakeGh(old_conclusion="failure")
        out = self.check(gh)
        self.assertEqual(out["result"], "pending", out)
        self.assertEqual(gh.landed, [])


if __name__ == "__main__":
    unittest.main()
