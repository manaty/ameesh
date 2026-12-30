# SPDX-License-Identifier: AGPL-3.0-only
"""#11381 — un paquet ne passe que le contrat sous psql, le nocturne veille.

Mesure du 29/12 (9 paquets verts) : les 216 modules psql d'un paquet (liste
pilote ~75 000 s + contrat ~12 500 s) pesaient autant que les 2 219 modules
psycopg ; la CI d'un paquet restait à 38-75 min contre 30 (canon §6).
Décision mesh-design (option a, courrier 271975) :

* un paquet passe le contrat seul sous psql, sauf s'il touche le pilote psql,
  le stockage ou la liste pilote (ou si son diff est inconnu) ;
* les 24 places du pool se partagent alors au poids mesuré des deux pilotes ;
* une nuit psql rouge ouvre seule un lot de cause racine au pilote, une nuit
  sans résultat aussi : jamais de rouge muet, jamais d'absence lue verte.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import psql_nocturne as nocturne

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("test_plan_11381", REPO / "scripts" / "test-plan.py")
plan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plan)


class PacketRuleTest(unittest.TestCase):
    def test_package_without_psql_change_runs_the_contract_only(self):
        ok, why = plan.psql_packet_contract_only(
            ("refs/pull/1/merge", "main", "integration/paquet-h-1"),
            ["src/ameesh/work.py", "tests/test_x.py"])
        self.assertTrue(ok)
        self.assertIn("contract only", why)

    def test_doubt_keeps_the_pilot_list(self):
        branches = ("refs/pull/1/merge", "main", "integration/paquet-h-1")
        cases = {
            "pilote psql": ["src/ameesh/db.py"],
            "stockage": ["src/ameesh/storage/postgres/work.py"],
            "interface": ["src/ameesh/storage/interface.py"],
            "liste pilote": ["tests/parts/pilote-psql.txt"],
        }
        for why, files in cases.items():
            with self.subTest(why):
                ok, reason = plan.psql_packet_contract_only(branches, files)
                self.assertFalse(ok)
                self.assertIn(files[0], reason)
        self.assertFalse(plan.psql_packet_contract_only(branches, None)[0])
        self.assertFalse(plan.psql_packet_contract_only(
            ("refs/heads/main", "", ""), [])[0])
        self.assertFalse(plan.psql_packet_contract_only(
            ("refs/pull/2/merge", "release/2.54", "integration/paquet-h-1"), [])[0])
        self.assertFalse(plan.psql_packet_contract_only(
            ("refs/pull/3/merge", "main", "lot/11381-x"), [])[0])

    def test_pool_is_shared_by_measured_weight(self):
        counts = plan.packet_driver_counts(
            {"psycopg": {"a": 86000.0}, "psql": {"b": 12500.0}}, 24)
        self.assertEqual(counts, {"psycopg": 21, "psql": 3})
        self.assertEqual(plan.packet_driver_counts(
            {"psycopg": {"a": 1000.0}, "psql": {}}, 24), {"psycopg": 23, "psql": 1})
        self.assertEqual(plan.packet_driver_counts(
            {"psycopg": {}, "psql": {"b": 1000.0}}, 24), {"psycopg": 1, "psql": 23})


def _run(rid, created, conclusion="success", status="completed", sha=None):
    return {"id": rid, "created_at": created, "status": status,
            "conclusion": conclusion, "head_sha": sha or ("%040d" % rid),
            "html_url": "https://github.com/acme/tool/actions/runs/%d" % rid}


def _job(name, conclusion="success", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


def _suite(total=16):
    """Jobs of a night run whose psql suite actually executed green."""
    prefix = "suite psql complète (nocturne) / "
    return ([_job("fenêtre du nocturne")]
            + [_job("%spsql %d/%d" % (prefix, part, total))
               for part in range(1, total + 1)]
            + [_job("%stests (dispatch)" % prefix)])


REFUSED_GATE_JOBS = [_job("fenêtre du nocturne"),
                     _job("suite psql complète (nocturne)", "skipped")]


class FakeGh:
    def __init__(self, runs, jobs=(), compare=None, jobs_by_run=None):
        self.runs, self.jobs, self.compare, self.calls = list(runs), list(jobs), compare, []
        self.jobs_by_run = dict(jobs_by_run or {})

    def run(self, argv, stdin=None):
        self.calls.append(argv)
        path = argv[-1]
        if "/contents/" in path:
            return 0, "{}", ""
        if "/workflows/psql-nocturne.yml/runs" in path:
            return 0, json.dumps({"workflow_runs": self.runs}), ""
        if path.endswith("/jobs?per_page=100"):
            match = re.search(r"/actions/runs/(\d+)/jobs", path)
            run_id = int(match.group(1)) if match else None
            return 0, json.dumps({"jobs": self.jobs_by_run.get(run_id, self.jobs)}), ""
        if "/compare/" in path:
            return 0, json.dumps(self.compare or {}), ""
        return 1, "", "unexpected %s" % path


DAY = dt.date(2026, 12, 30)
NOW = dt.datetime(2026, 12, 30, 7, 15, tzinfo=dt.timezone.utc)


class NightReadTest(unittest.TestCase):
    def test_green_night(self):
        gh = FakeGh([_run(2, "2026-12-30T01:47:03Z"), _run(1, "2026-12-29T01:47:03Z")],
                    jobs=_suite(16))
        rep = nocturne.report(gh, "acme/tool", "main", DAY)
        self.assertEqual(rep["verdict"], "green")
        self.assertTrue(rep["proof"])
        self.assertEqual(rep["run"]["id"], 2)

    def test_refused_gate_success_run_is_missing_not_green(self):
        """#11381 relecture : la garde horaire refuse le lancement, `suite` est
        sauté et le run conclut success sans aucun test psql ; la preuve se lit
        sur les jobs, jamais sur la seule conclusion du run."""
        gh = FakeGh([_run(2, "2026-12-30T05:59:30Z")], jobs=REFUSED_GATE_JOBS)
        rep = nocturne.report(gh, "acme/tool", "main", DAY)
        self.assertEqual(rep["verdict"], "missing")
        self.assertFalse(rep["proof"])
        ref, title, body = nocturne.lot_text(rep)
        self.assertEqual(ref, "psql-nocturne-absent:acme/tool:2026-12-30")
        self.assertIn("sans preuve d'exécution psql", title)
        self.assertIn("sans preuve d'exécution psql", body)

    def test_partial_psql_parts_are_not_green_proof(self):
        jobs = [_job("suite / psql 1/2"), _job("suite / psql 2/2", "skipped")]
        gh = FakeGh([_run(2, "2026-12-30T01:47:03Z")], jobs=jobs)
        self.assertEqual(nocturne.report(gh, "acme/tool", "main", DAY)["verdict"], "missing")

    def test_late_refused_run_does_not_shadow_a_green_night(self):
        gh = FakeGh(
            [_run(3, "2026-12-30T06:10:00Z"), _run(2, "2026-12-30T01:47:03Z")],
            jobs_by_run={2: _suite(16), 3: REFUSED_GATE_JOBS})
        rep = nocturne.report(gh, "acme/tool", "main", DAY)
        self.assertEqual(rep["verdict"], "green")
        self.assertEqual(rep["run"]["id"], 2)

    def test_no_run_cancelled_or_running_is_missing_not_green(self):
        cases = {
            "aucun run": [_run(1, "2026-12-29T01:47:03Z")],
            "annulé": [_run(2, "2026-12-30T01:47:03Z", "cancelled")],
            "en cours": [_run(2, "2026-12-30T01:47:03Z", None, "in_progress")],
            "hors fenêtre": [_run(2, "2026-12-30T09:00:00Z")],
        }
        for why, runs in cases.items():
            with self.subTest(why):
                self.assertEqual(nocturne.report(FakeGh(runs), "acme/tool", "main", DAY)["verdict"],
                                 "missing")

    def test_red_night_carries_jobs_commits_and_likely_units(self):
        compare = {
            "commits": [{"sha": "a" * 40, "commit": {"message": "#1 : storage change\n\nbody"}},
                        {"sha": "b" * 40, "commit": {"message": "#2 : doc"}}],
            "files": [{"filename": "docs/x.md"}, {"filename": "src/ameesh/work.py"},
                      {"filename": "src/ameesh/storage/postgres/work.py"}],
        }
        jobs = [{"name": "suite / psql 3/16", "conclusion": "failure"},
                {"name": "suite / psql 4/16", "conclusion": "success"}]
        gh = FakeGh([_run(3, "2026-12-30T01:47:03Z", "failure", sha="c" * 40),
                     _run(2, "2026-12-29T01:47:03Z", "failure"),
                     _run(1, "2026-12-28T01:47:03Z", sha="d" * 40)],
                    compare=compare, jobs_by_run={3: jobs, 1: _suite(16)})
        rep = nocturne.report(gh, "acme/tool", "main", DAY)
        self.assertEqual(rep["verdict"], "red")
        self.assertEqual(rep["green"]["id"], 1)
        self.assertIn("repos/acme/tool/compare/%s...%s" % ("d" * 40, "c" * 40), gh.calls[-1][-1])
        self.assertEqual(rep["jobs"], ["suite / psql 3/16"])
        self.assertEqual(rep["units"], ["src/ameesh/storage/postgres/work.py", "src/ameesh/work.py"])
        ref, title, body = nocturne.lot_text(rep)
        self.assertEqual(ref, "psql-nocturne:acme/tool:3")
        self.assertIn("rouge", title)
        self.assertIn("aaaaaaaaa #1 : storage change", body)
        self.assertIn("suite / psql 3/16", body)


class WatchTest(unittest.TestCase):
    def _watch(self, gh, add, pilot="pilote"):
        settings = types.SimpleNamespace(projects={"ameesh": "acme/tool"},
                                         bases_for=lambda repo: ("main",))
        args = types.SimpleNamespace(repo=[], dry_run=False)
        with mock.patch("ameesh.plan_github.settings_of", return_value=settings), \
                mock.patch("ameesh.component_drift.pilot_of", return_value=pilot), \
                mock.patch("ameesh.work.add", side_effect=add):
            return nocturne._watch_main(args, gh=gh, cfg=object(), now=NOW, db=object())

    def test_red_night_opens_one_root_cause_lot_for_the_pilot(self):
        calls = []

        def add(db, **fields):
            calls.append(fields)
            return {"id": 42}
        gh = FakeGh([_run(3, "2026-12-30T01:47:03Z", "failure"),
                     _run(1, "2026-12-29T01:47:03Z")],
                    compare={}, jobs_by_run={1: _suite(16)})
        self.assertEqual(self._watch(gh, add), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["assignee"], "pilote")
        self.assertEqual(calls[0]["unique_ref"], "psql-nocturne:acme/tool:3")
        self.assertEqual(calls[0]["priority"], 1)

    def test_missing_night_opens_a_lot_too_and_a_green_night_nothing(self):
        calls = []

        def add(db, **fields):
            calls.append(fields)
            return {"id": 43}
        self.assertEqual(self._watch(FakeGh([_run(1, "2026-12-29T01:47:03Z")]), add), 0)
        self.assertEqual(calls[0]["unique_ref"], "psql-nocturne-absent:acme/tool:2026-12-30")
        self.assertIn("sans résultat", calls[0]["title"])
        calls.clear()
        self.assertEqual(self._watch(FakeGh([_run(2, "2026-12-30T01:47:03Z")],
                                            jobs=_suite(16)), add), 0)
        self.assertEqual(calls, [])

    def test_refused_gate_run_opens_an_absence_lot_not_green(self):
        calls = []

        def add(db, **fields):
            calls.append(fields)
            return {"id": 45}
        gh = FakeGh([_run(2, "2026-12-30T05:59:30Z")], jobs=REFUSED_GATE_JOBS)
        self.assertEqual(self._watch(gh, add), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["unique_ref"],
                         "psql-nocturne-absent:acme/tool:2026-12-30")
        self.assertEqual(calls[0]["priority"], 2)
        self.assertIn("sans preuve d'exécution psql", calls[0]["body"])

    def test_refused_assignee_never_loses_the_lot(self):
        calls = []

        def add(db, **fields):
            calls.append(fields)
            if fields.get("assignee"):
                raise RuntimeError("assignee has a lot not started")
            return {"id": 44}
        self.assertEqual(self._watch(FakeGh([]), add), 0)
        self.assertEqual([c.get("assignee") for c in calls], ["pilote", None])

    def test_unwritten_lot_exits_1(self):
        def add(db, **fields):
            raise RuntimeError("db down")
        self.assertEqual(self._watch(FakeGh([]), add, pilot=None), 1)


if __name__ == "__main__":
    unittest.main()
