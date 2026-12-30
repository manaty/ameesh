# SPDX-License-Identifier: AGPL-3.0-only
"""#10571 — recalibrage automatique des vitesses d'hôtes CI ; #10593 lissage.

Quand le placement des VM change (réveil, retour sur un autre CPU), les
vitesses du fichier `tests/parts/hotes.json` deviennent fausses : les parts
de l'hôte lent deviennent le mur. Le plan lit les paquets déjà terminés
(API Actions, lecture seule), calcule la charge par seconde de chaque hôte
et de chaque pilote (`estimate_s` / durée de l'étape `part`), normalise sur
l'hôte le plus rapide et remplace les vitesses du fichier livré par une
mesure fraîche (24 h). Depuis #10593, deux mesures fraîches consécutives du
même épisode de placement sont lissées par la moyenne de leurs vitesses
relatives ; un changement de matériel (écart important ou hôte le plus
rapide changé) ou un historique absent/périmé garde la dernière mesure
seule. Une mesure absente, périmée ou illisible laisse le fichier livré
décider ; `AMEESH_CI_HOSTS` (y compris `off`) reste prioritaire et aucun
réveil de VM ni run dédié n'est déclenché.
"""
from __future__ import annotations

import datetime
import importlib.util
import io
import json
import pathlib
import unittest
import urllib.error
import zipfile
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "tests.yml"
NOW = datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.timezone.utc)
HOSTS = ("ameesh-ci-1", "ameesh-ci-2", "ameesh-ci-3")


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plan = _load("test_plan_10571", "test-plan.py")

HOSTS_JSON = json.dumps({h: {"runners": 8, "speed": 1.0} for h in HOSTS})


def _ts(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _routed_plan(entries: list[tuple[str, str, str, float]]) -> dict:
    parts: dict[str, list[dict]] = {"psql": [], "psycopg": []}
    totals = {d: sum(1 for e in entries if e[0] == d) for d in ("psql", "psycopg")}
    for driver, label, host, estimate in entries:
        parts[driver].append({
            "part": len(parts[driver]) + 1, "of": totals[driver],
            "label": label, "host": host, "speed": 1.0,
            "estimate_s": estimate, "modules": [],
        })
    return {"routing": {"routed": True, "why": "", "source": "file"},
            "parts": parts}


def _job(label: str, runner: str, start: datetime.datetime, seconds: float,
         *, step: str | None = "part", conclusion: str = "success") -> dict:
    end = start + datetime.timedelta(seconds=seconds)
    steps = []
    if step is not None:
        steps.append({"name": step, "conclusion": conclusion,
                      "started_at": _ts(start), "completed_at": _ts(end)})
    return {"name": label, "runner_name": runner, "conclusion": conclusion,
            "started_at": _ts(start - datetime.timedelta(seconds=30)),
            "completed_at": _ts(end + datetime.timedelta(seconds=10)),
            "steps": steps}


def _measure(speeds: dict[str, float], completed_at: datetime.datetime | None = None,
             run: int = 77) -> dict:
    return {
        "schema": plan.CALIBRATION_SCHEMA,
        "run": run,
        "completed_at": _ts(completed_at or NOW - datetime.timedelta(hours=1)),
        "hosts": {h: {"speed": s, "samples": 4} for h, s in speeds.items()},
        "drivers": {
            "psql": {h: {"charge_per_s": s, "samples": 2} for h, s in speeds.items()},
            "psycopg": {h: {"charge_per_s": s, "samples": 2} for h, s in speeds.items()},
        },
    }


class MeasureRunTest(unittest.TestCase):
    def _entries(self):
        start = NOW - datetime.timedelta(hours=2)
        entries, jobs = [], []
        for driver in ("psql", "psycopg"):
            for i, host in enumerate(("h1", "h2"), 1):
                for j in (1, 2):
                    label = f"{driver} {i * 2 + j - 2}/6"
                    entries.append((driver, label, host, 1000.0))
                    duration = (1000.0, 500.0)[i - 1] * (1 if driver == "psql" else 2)
                    jobs.append(_job(label, f"{host}-{j}", start, duration))
        return entries, jobs, start

    def test_charge_per_second_and_normalization(self):
        entries, jobs, start = self._entries()
        # Une part en échec et un runner du mauvais hôte ne comptent jamais.
        entries.append(("psql", "psql 7/6", "h1", 1000.0))
        jobs.append(_job("psql 7/6", "h1-9", start, 10.0, conclusion="failure"))
        entries.append(("psycopg", "psycopg 7/6", "h1", 1000.0))
        jobs.append(_job("psycopg 7/6", "h2-9", start, 10.0))
        completed = NOW - datetime.timedelta(minutes=10)
        measure = plan.measure_run(
            _routed_plan(entries), jobs, ["h1", "h2"], 42, completed)
        self.assertEqual(measure["schema"], plan.CALIBRATION_SCHEMA)
        self.assertEqual(measure["run"], 42)
        self.assertEqual(measure["completed_at"], _ts(completed))
        # psql : h1 1000/1000 = 1, h2 1000/500 = 2. psycopg : h1 .5, h2 1.
        self.assertEqual(measure["drivers"]["psql"]["h1"]["charge_per_s"], 1.0)
        self.assertEqual(measure["drivers"]["psql"]["h2"]["charge_per_s"], 2.0)
        self.assertEqual(measure["drivers"]["psycopg"]["h1"]["charge_per_s"], 0.5)
        self.assertEqual(measure["drivers"]["psycopg"]["h2"]["charge_per_s"], 1.0)
        for driver in ("psql", "psycopg"):
            for host in ("h1", "h2"):
                self.assertEqual(measure["drivers"][driver][host]["samples"], 2)
        # Normalisation par pilote sur le plus rapide, puis médiane : h1 .5.
        self.assertEqual(measure["hosts"]["h1"]["speed"], 0.5)
        self.assertEqual(measure["hosts"]["h2"]["speed"], 1.0)
        self.assertEqual(measure["hosts"]["h1"]["samples"], 4)
        self.assertEqual(measure["hosts"]["h2"]["samples"], 4)

    def test_falls_back_to_job_duration_without_a_part_step(self):
        entries, jobs, start = self._entries()
        # Le job entier dure `seconds + 40` (mise en place et ménage).
        for job in jobs:
            steps = job["steps"]
            job["steps"] = []
            job.update({k: v for k, v in _job(
                job["name"], job["runner_name"],
                datetime.datetime.fromisoformat(steps[0]["started_at"].replace("Z", "+00:00")),
                960.0 if job["runner_name"].startswith("h1") else 460.0,
                step=None).items()})
        measure = plan.measure_run(
            _routed_plan(entries), jobs, ["h1", "h2"], 43, NOW)
        self.assertEqual(measure["drivers"]["psql"]["h1"]["charge_per_s"], 1.0)
        self.assertEqual(measure["drivers"]["psql"]["h2"]["charge_per_s"], 2.0)

    def test_incomplete_or_unusable_measurement_is_refused(self):
        entries, jobs, start = self._entries()
        plan_doc = _routed_plan(entries)
        bad_cases = {
            "unrouted": ({"routing": {"routed": False}, "parts": plan_doc["parts"]},
                         jobs, ["h1", "h2"]),
            "no labels": (plan_doc, jobs, []),
            "one sample": (plan_doc, [j for j in jobs
                                      if j["name"] not in ("psql 1/6", "psql 2/6")],
                           ["h1", "h2"]),
            "no psql parts": ({"routing": {"routed": True},
                               "parts": {"psql": [], "psycopg": plan_doc["parts"]["psycopg"]}},
                              jobs, ["h1", "h2"]),
            "unknown host": (plan_doc, jobs, ["h1", "h3"]),
        }
        for name, (doc, rows, labels) in bad_cases.items():
            with self.subTest(name=name), self.assertRaises(plan.CalibrationError):
                plan.measure_run(doc, rows, labels, 1, NOW)

    def test_latest_successful_attempt_of_a_part_wins(self):
        entries, jobs, start = self._entries()
        jobs.append(_job("psql 1/6", "h1-1", start + datetime.timedelta(hours=1), 2000.0))
        measure = plan.measure_run(_routed_plan(entries), jobs, ["h1", "h2"], 44, NOW)
        # La tentative la plus récente (2000 s) remplace la première (1000 s) :
        # [0.5, 1] -> médiane 0.75, h2 reste 2.0.
        self.assertEqual(measure["drivers"]["psql"]["h1"]["charge_per_s"], 0.75)


class CpuModelSpeedTest(unittest.TestCase):
    def test_only_hosts_actually_routed_are_probed(self):
        self.assertEqual(plan.routed_hosts({"parts": {"psql": [], "psycopg": []}}), [])
        preliminary = _routed_plan([("psql", "psql 1/2", "ci-2", 1),
                                    ("psql", "psql 2/2", "ci-3", 1),
                                    ("psycopg", "psycopg 1/1", "ci-2", 1)])
        self.assertEqual(plan.routed_hosts(preliminary), ["ci-2", "ci-3"])

    def test_swap_and_unknown_keep_fallback(self):
        fallback = {"ci-1": 0.8, "ci-2": 0.8, "ci-3": 1.0, "ci-4": 0.9}
        models = {"ci-1": "AMD EPYC 7401P 24-Core Processor",
                  "ci-2": "AMD EPYC 7402P 24-Core Processor",
                  "ci-3": "AMD EPYC 7401P 24-Core Processor",
                  "ci-4": "unknown"}
        self.assertEqual(plan.cpu_model_speeds(models, fallback),
                         {"ci-1": 0.75, "ci-2": 1.0, "ci-3": 0.75, "ci-4": 0.9})
        self.assertEqual(fallback["ci-2"], 0.8)

    def test_missing_model_and_unrouted_host(self):
        self.assertEqual(plan.cpu_model_speeds({"other": "AMD EPYC 7402P"},
                                                {"ci-1": 0.7}), {"ci-1": 0.7})


class ApplyCalibrationTest(unittest.TestCase):
    def test_fresh_measurement_replaces_speeds_and_keeps_runners(self):
        spec = json.dumps({h: {"runners": 8, "speed": 1.0} for h in HOSTS})
        merged, info = plan.apply_calibration(
            spec, _measure({"ameesh-ci-1": 0.25, "ameesh-ci-2": 1.0, "ameesh-ci-3": 0.5}),
            NOW)
        self.assertTrue(info["applied"])
        self.assertEqual(info["run"], 77)
        self.assertEqual(info["age_h"], 1.0)
        self.assertEqual(info["speeds"],
                         {"ameesh-ci-1": 0.25, "ameesh-ci-2": 1.0, "ameesh-ci-3": 0.5})
        loaded = json.loads(merged)
        for host in HOSTS:
            self.assertEqual(loaded[host]["runners"], 8)
        self.assertEqual(loaded["ameesh-ci-1"]["speed"], 0.25)
        self.assertEqual(loaded["ameesh-ci-3"]["speed"], 0.5)

    def test_unusable_measurements_leave_the_file_alone(self):
        spec = json.dumps({h: {"runners": 8, "speed": 1.0} for h in HOSTS})
        stale = _measure({h: 1.0 for h in HOSTS},
                         completed_at=NOW - datetime.timedelta(hours=25))
        missing = _measure({"ameesh-ci-1": 1.0, "ameesh-ci-2": 1.0})
        bad_schema = dict(_measure({h: 1.0 for h in HOSTS}), schema="other/1")
        zero = _measure({"ameesh-ci-1": 0.0, "ameesh-ci-2": 1.0, "ameesh-ci-3": 1.0})
        bool_speed = _measure({"ameesh-ci-1": True, "ameesh-ci-2": 1.0, "ameesh-ci-3": 1.0})
        future = _measure({h: 1.0 for h in HOSTS},
                          completed_at=NOW + datetime.timedelta(hours=2))
        no_date = _measure({h: 1.0 for h in HOSTS})
        no_date["completed_at"] = "pas une date"
        for name, meas, needle in (
                ("stale", stale, "périmées"),
                ("missing host", missing, "ameesh-ci-3"),
                ("schema", bad_schema, "schéma"),
                ("zero", zero, "ameesh-ci-1"),
                ("bool", bool_speed, "ameesh-ci-1"),
                ("future", future, "futur"),
                ("no date", no_date, "horodatage")):
            with self.subTest(name=name):
                merged, info = plan.apply_calibration(spec, meas, NOW)
                self.assertFalse(info["applied"])
                self.assertIn(needle, info["why"])
                self.assertEqual(merged, spec)

    def test_unreadable_base_file_is_not_applied(self):
        merged, info = plan.apply_calibration(
            "{broken", _measure({h: 1.0 for h in HOSTS}), NOW)
        self.assertFalse(info["applied"])
        self.assertEqual(merged, "{broken")
        merged, info = plan.apply_calibration(
            "{}", _measure({h: 1.0 for h in HOSTS}), NOW)
        self.assertFalse(info["applied"])
        self.assertIn("vide", info["why"])

    def test_smoothing_info_reaches_the_plan_trace(self):
        spec = json.dumps({h: {"runners": 8, "speed": 1.0} for h in HOSTS})
        meas = _measure({h: 0.8 for h in HOSTS})
        meas["smoothing"] = {"applied": True, "runs": [77, 76]}
        merged, info = plan.apply_calibration(spec, meas, NOW)
        self.assertTrue(info["applied"])
        self.assertEqual(info["smoothing"], {"applied": True, "runs": [77, 76]})


class SmoothingTest(unittest.TestCase):
    def test_averages_two_fresh_measurements_of_the_same_episode(self):
        latest = _measure({"ameesh-ci-1": 0.677, "ameesh-ci-2": 0.8,
                           "ameesh-ci-3": 1.0},
                          completed_at=NOW - datetime.timedelta(hours=1), run=105)
        previous = _measure({"ameesh-ci-1": 0.741, "ameesh-ci-2": 0.71,
                             "ameesh-ci-3": 1.0},
                            completed_at=NOW - datetime.timedelta(hours=2), run=104)
        smoothed = plan.combine_measurements(latest, previous)
        self.assertEqual(smoothed["schema"], plan.CALIBRATION_SCHEMA)
        self.assertEqual(smoothed["run"], 105)
        self.assertEqual(smoothed["completed_at"], latest["completed_at"])
        self.assertEqual(
            {h: smoothed["hosts"][h]["speed"] for h in HOSTS},
            {"ameesh-ci-1": 0.709, "ameesh-ci-2": 0.755, "ameesh-ci-3": 1.0})
        for host in HOSTS:
            self.assertEqual(smoothed["hosts"][host]["samples"], 8)
        self.assertEqual(smoothed["drivers"], latest["drivers"])
        self.assertTrue(smoothed["smoothing"]["applied"])
        self.assertEqual(smoothed["smoothing"]["runs"], [105, 104])
        self.assertEqual(
            smoothed["smoothing"]["speeds"],
            [{"ameesh-ci-1": 0.677, "ameesh-ci-2": 0.8, "ameesh-ci-3": 1.0},
             {"ameesh-ci-1": 0.741, "ameesh-ci-2": 0.71, "ameesh-ci-3": 1.0}])
        self.assertGreater(smoothed["smoothing"]["max_drift"], 0.0)
        # Les deux mesures d'entrée ne sont pas modifiées.
        self.assertEqual(latest["hosts"]["ameesh-ci-1"]["speed"], 0.677)
        self.assertNotIn("smoothing", latest)

    def test_missing_or_unusable_history_keeps_the_latest_measurement(self):
        latest = _measure({h: 0.8 for h in HOSTS}, run=106)
        alone = plan.combine_measurements(latest, None)
        self.assertEqual({h: alone["hosts"][h]["speed"] for h in HOSTS},
                         {h: 0.8 for h in HOSTS})
        self.assertFalse(alone["smoothing"]["applied"])
        self.assertIn("aucune mesure précédente", alone["smoothing"]["why"])
        other_hosts = _measure({"ameesh-ci-1": 0.8, "ameesh-ci-2": 0.8}, run=105)
        alone = plan.combine_measurements(latest, other_hosts)
        self.assertFalse(alone["smoothing"]["applied"])
        self.assertIn("hôtes", alone["smoothing"]["why"])
        self.assertEqual(alone["hosts"]["ameesh-ci-3"]["speed"], 0.8)
        broken = _measure({h: 0.8 for h in HOSTS}, run=105)
        broken["hosts"]["ameesh-ci-1"]["speed"] = 0
        alone = plan.combine_measurements(latest, broken)
        self.assertFalse(alone["smoothing"]["applied"])
        self.assertIn("illisible", alone["smoothing"]["why"])

    def test_hardware_change_keeps_the_latest_measurement_alone(self):
        previous = _measure({"ameesh-ci-1": 0.7, "ameesh-ci-2": 0.8,
                             "ameesh-ci-3": 1.0}, run=104)
        # Inversion de placement : ci-1 passe sur le CPU rapide, ci-3 sur le lent.
        latest = _measure({"ameesh-ci-1": 1.0, "ameesh-ci-2": 0.8,
                           "ameesh-ci-3": 0.7}, run=105)
        alone = plan.combine_measurements(latest, previous)
        self.assertFalse(alone["smoothing"]["applied"])
        self.assertIn("rapide", alone["smoothing"]["why"])
        self.assertEqual(
            {h: alone["hosts"][h]["speed"] for h in HOSTS},
            {"ameesh-ci-1": 1.0, "ameesh-ci-2": 0.8, "ameesh-ci-3": 0.7})
        # Déplacement d'un seul hôte au-delà du seuil, sans changer le plus rapide.
        previous = _measure({"ameesh-ci-1": 0.6, "ameesh-ci-2": 0.7,
                             "ameesh-ci-3": 1.0}, run=104)
        latest = _measure({"ameesh-ci-1": 0.6, "ameesh-ci-2": 0.9,
                           "ameesh-ci-3": 1.0}, run=105)
        alone = plan.combine_measurements(latest, previous)
        self.assertFalse(alone["smoothing"]["applied"])
        self.assertIn("placement", alone["smoothing"]["why"])
        self.assertEqual(
            {h: alone["hosts"][h]["speed"] for h in HOSTS},
            {"ameesh-ci-1": 0.6, "ameesh-ci-2": 0.9, "ameesh-ci-3": 1.0})


class FakeReader:
    def __init__(self, runs, plans=None, jobs=None, broken=()):
        self._runs = runs
        self._plans = plans or {}
        self._jobs = jobs or {}
        self._broken = set(broken)

    def runs(self):
        return self._runs

    def plan(self, run_id):
        if run_id in self._broken:
            raise plan.CalibrationError("plan absent")
        return self._plans[run_id]

    def jobs(self, run_id):
        return self._jobs[run_id]


def _valid_run(run_id: int, branch: str, updated: datetime.datetime,
               speeds: dict[str, float] | None = None):
    speeds = speeds or {"ameesh-ci-1": 0.5, "ameesh-ci-2": 1.0}
    entries, jobs = [], []
    start = updated - datetime.timedelta(hours=1, microseconds=updated.microsecond)
    total = 2 * len(speeds)
    for driver in ("psql", "psycopg"):
        idx = 0
        for host in sorted(speeds):
            for attempt in (1, 2):
                idx += 1
                label = f"{driver} {idx}/{total}"
                entries.append((driver, label, host, 1000.0))
                jobs.append(_job(label, f"{host}-{attempt}", start,
                                 1000.0 / speeds[host]))
    return ({"id": run_id, "head_branch": branch, "updated_at": _ts(updated)},
            _routed_plan(entries), jobs)


class MeasureFromReaderTest(unittest.TestCase):
    def test_picks_latest_fresh_package_run(self):
        records = [
            _valid_run(10, "main", NOW - datetime.timedelta(minutes=5)),
            _valid_run(11, "integration/paquet-a", NOW - datetime.timedelta(hours=2)),
            _valid_run(12, "integration/paquet-b", NOW - datetime.timedelta(hours=1)),
            _valid_run(13, "release/1.40", NOW - datetime.timedelta(hours=3)),
        ]
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records})
        measure = plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertEqual(measure["run"], 12)
        self.assertEqual(measure["hosts"]["ameesh-ci-2"]["speed"], 1.0)
        # Le run courant (celui qui calcule son propre plan) n'est jamais lu.
        measure = plan.measure_from_reader(
            reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW, current_run=12)
        self.assertEqual(measure["run"], 11)

    def test_stale_or_missing_package_runs_are_refused(self):
        stale = _valid_run(20, "integration/paquet-x",
                           NOW - datetime.timedelta(hours=25))
        reader = FakeReader([stale[0]], {20: stale[1]}, {20: stale[2]})
        with self.assertRaises(plan.CalibrationError) as caught:
            plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertIn("périmées", str(caught.exception))
        only_main = _valid_run(21, "main", NOW)
        reader = FakeReader([only_main[0]], {21: only_main[1]}, {21: only_main[2]})
        with self.assertRaises(plan.CalibrationError) as caught:
            plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertIn("aucun run", str(caught.exception))

    def test_falls_back_to_previous_run_and_respects_the_limit(self):
        records = [
            _valid_run(31, "integration/paquet-c", NOW - datetime.timedelta(hours=1)),
            _valid_run(30, "integration/paquet-b", NOW - datetime.timedelta(hours=2)),
            _valid_run(29, "integration/paquet-a", NOW - datetime.timedelta(hours=3)),
        ]
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records},
                            broken={31})
        measure = plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertEqual(measure["run"], 30)
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records},
                            broken={31, 30})
        with self.assertRaises(plan.CalibrationError) as caught:
            plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW, limit=2)
        self.assertIn("run 30", str(caught.exception))
        measure = plan.measure_from_reader(
            reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW, limit=3)
        self.assertEqual(measure["run"], 29)

    def test_two_consecutive_fresh_runs_are_smoothed(self):
        records = [
            _valid_run(41, "integration/paquet-a", NOW - datetime.timedelta(hours=1),
                       {"ameesh-ci-1": 0.7, "ameesh-ci-2": 0.8, "ameesh-ci-3": 1.0}),
            _valid_run(40, "integration/paquet-b", NOW - datetime.timedelta(hours=2),
                       {"ameesh-ci-1": 0.8, "ameesh-ci-2": 0.7, "ameesh-ci-3": 1.0}),
        ]
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records})
        measure = plan.measure_from_reader(
            reader, sorted(HOSTS), NOW)
        self.assertEqual(measure["run"], 41)
        self.assertEqual({h: measure["hosts"][h]["speed"] for h in HOSTS},
                         {"ameesh-ci-1": 0.75, "ameesh-ci-2": 0.75,
                          "ameesh-ci-3": 1.0})
        self.assertTrue(measure["smoothing"]["applied"])
        self.assertEqual(measure["smoothing"]["runs"], [41, 40])

    def test_single_fresh_run_or_stale_history_is_not_smoothed(self):
        single = _valid_run(42, "integration/paquet-a", NOW - datetime.timedelta(hours=1))
        reader = FakeReader([single[0]], {42: single[1]}, {42: single[2]})
        measure = plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertEqual(measure["run"], 42)
        self.assertFalse(measure["smoothing"]["applied"])
        self.assertIn("aucune mesure précédente", measure["smoothing"]["why"])
        records = [
            _valid_run(43, "integration/paquet-a", NOW - datetime.timedelta(hours=1)),
            _valid_run(42, "integration/paquet-b", NOW - datetime.timedelta(hours=25)),
        ]
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records})
        measure = plan.measure_from_reader(reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertEqual(measure["run"], 43)
        self.assertFalse(measure["smoothing"]["applied"])
        self.assertIn("aucune mesure précédente", measure["smoothing"]["why"])
        self.assertEqual(measure["hosts"]["ameesh-ci-2"]["speed"], 1.0)

    def test_valid_broken_valid_keeps_the_latest_measurement_alone(self):
        records = [
            _valid_run(51, "integration/paquet-c", NOW - datetime.timedelta(hours=1),
                       {"ameesh-ci-1": 0.7, "ameesh-ci-2": 1.0}),
            _valid_run(50, "integration/paquet-b", NOW - datetime.timedelta(hours=2),
                       {"ameesh-ci-1": 0.8, "ameesh-ci-2": 1.0}),
            _valid_run(49, "integration/paquet-a", NOW - datetime.timedelta(hours=3),
                       {"ameesh-ci-1": 0.9, "ameesh-ci-2": 1.0}),
        ]
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records},
                            broken={50})
        measure = plan.measure_from_reader(
            reader, ["ameesh-ci-1", "ameesh-ci-2"], NOW)
        self.assertEqual(measure["run"], 51)
        self.assertEqual(
            {h: measure["hosts"][h]["speed"] for h in ("ameesh-ci-1", "ameesh-ci-2")},
            {"ameesh-ci-1": 0.7, "ameesh-ci-2": 1.0})
        self.assertFalse(measure["smoothing"]["applied"])
        self.assertIn("historique immédiat", measure["smoothing"]["why"])
        self.assertIn("illisible", measure["smoothing"]["why"])
        self.assertIn("50", measure["smoothing"]["why"])

    def test_hardware_change_between_runs_is_not_smoothed(self):
        records = [
            _valid_run(45, "integration/paquet-a", NOW - datetime.timedelta(hours=1),
                       {"ameesh-ci-1": 1.0, "ameesh-ci-2": 0.8, "ameesh-ci-3": 0.7}),
            _valid_run(44, "integration/paquet-b", NOW - datetime.timedelta(hours=2),
                       {"ameesh-ci-1": 0.7, "ameesh-ci-2": 0.8, "ameesh-ci-3": 1.0}),
        ]
        reader = FakeReader([r[0] for r in records],
                            {r[0]["id"]: r[1] for r in records},
                            {r[0]["id"]: r[2] for r in records})
        measure = plan.measure_from_reader(reader, sorted(HOSTS), NOW)
        self.assertEqual(measure["run"], 45)
        self.assertFalse(measure["smoothing"]["applied"])
        self.assertEqual({h: measure["hosts"][h]["speed"] for h in HOSTS},
                         {"ameesh-ci-1": 1.0, "ameesh-ci-2": 0.8,
                          "ameesh-ci-3": 0.7})


class GitHubCiReaderTest(unittest.TestCase):
    def _reader(self, **kw):
        return plan.GitHubCiReader("manaty/ameesh", "jeton", **kw)

    def test_runs_and_jobs_validation(self):
        reader = self._reader()
        with mock.patch.object(reader, "_read", return_value=json.dumps(
                {"workflow_runs": [{"id": 1}]}).encode()):
            self.assertEqual(reader.runs(), [{"id": 1}])
        jobs = [{"id": i} for i in range(3)]
        body = {"total_count": 3, "jobs": jobs}
        with mock.patch.object(reader, "_read", return_value=json.dumps(body).encode()):
            self.assertEqual(reader.jobs(9), jobs)
        for bad in ({"total_count": 4, "jobs": jobs},
                    {"total_count": 100, "jobs": [{"id": i} for i in range(100)]},
                    {"jobs": jobs}):
            with self.subTest(total=bad.get("total_count")), \
                    mock.patch.object(reader, "_read",
                                      return_value=json.dumps(bad).encode()):
                with self.assertRaises(plan.CalibrationError):
                    reader.jobs(9)

    def test_plan_artifact_downloads_the_newest_non_expired_plan(self):
        reader = self._reader()
        doc = {"parts": {}, "routing": {"routed": True}}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("plan.json", json.dumps(doc))
        artifacts = {"artifacts": [
            {"id": 5, "name": "plan", "expired": False, "created_at": "2026-12-15T10:00:00Z"},
            {"id": 4, "name": "plan", "expired": False, "created_at": "2026-12-15T09:00:00Z"},
            {"id": 6, "name": "plan", "expired": True, "created_at": "2026-12-15T11:00:00Z"},
            {"id": 7, "name": "autres", "expired": False, "created_at": "2026-12-15T12:00:00Z"},
        ]}
        with mock.patch.object(reader, "_read", return_value=json.dumps(artifacts).encode()), \
                mock.patch.object(reader, "_artifact_zip", return_value=buffer.getvalue()) as zip_:
            self.assertEqual(reader.plan(3), doc)
        zip_.assert_called_once_with(5)
        with mock.patch.object(reader, "_read", return_value=json.dumps(
                {"artifacts": [a for a in artifacts["artifacts"][2:]]}).encode()):
            with self.assertRaises(plan.CalibrationError):
                reader.plan(3)
        with mock.patch.object(reader, "_read", return_value=json.dumps(
                {"artifacts": [artifacts["artifacts"][0]]}).encode()), \
                mock.patch.object(reader, "_artifact_zip", return_value=b"not a zip"):
            with self.assertRaises(plan.CalibrationError):
                reader.plan(3)

    def test_artifact_download_follows_redirect_without_the_token(self):
        reader = self._reader()
        data = b"PK\x03\x04 payload"
        location = "https://objects.githubusercontent.com/artefact?sig=abc"
        error = urllib.error.HTTPError(
            "https://api.github.com/x", 302, "Found", {"Location": location}, None)

        class Opener:
            def open(self, request, timeout=None):
                raise error

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return data if size < 0 else data[:size]

        with mock.patch("urllib.request.build_opener", return_value=Opener()), \
                mock.patch("urllib.request.urlopen",
                           return_value=Response()) as download:
            self.assertEqual(reader._artifact_zip(5), data)
        download.assert_called_once_with(location, timeout=8.0)

    def test_artifact_download_refuses_bad_redirects_and_errors(self):
        reader = self._reader()
        for location in ("http://objects.example/x", "https://u:p@objects.example/x", ""):
            error = urllib.error.HTTPError(
                "https://api.github.com/x", 302, "Found", {"Location": location}, None)

            class Opener:
                def open(self, request, timeout=None):
                    raise error

            with self.subTest(location=location), \
                    mock.patch("urllib.request.build_opener", return_value=Opener()):
                with self.assertRaises(plan.CalibrationError):
                    reader._artifact_zip(5)
        denied = urllib.error.HTTPError(
            "https://api.github.com/x", 403, "Forbidden", {}, None)

        class Opener:
            def open(self, request, timeout=None):
                raise denied

        with mock.patch("urllib.request.build_opener", return_value=Opener()):
            with self.assertRaises(plan.CalibrationError):
                reader._artifact_zip(5)


class MakePlanCalibrationTest(unittest.TestCase):
    def setUp(self):
        mods = plan.parts.modules()
        contract = plan.read_list(plan.ALWAYS_FILE, mods)
        self.state = {
            "map": {"commit": "c" * 40, "generated": NOW.isoformat(), "age_h": 0.0,
                    "used": True, "problem": "", "stale": False},
            "sure": True, "phase2_safe": True, "lot_safe": True, "phase2_why": "",
            "unsure": [], "untested": [], "unknown_blocks": [], "foundation": [],
            "changed": 1, "always": [], "contract": list(contract),
            "classes": {m: ["P3", ""] for m in mods},
        }

    def _plan(self, event, **kw):
        kw.setdefault("base_ref", "")
        kw.setdefault("head_ref", "")
        kw.setdefault("priority", True)
        # #11381 : un paquet qui touche le pilote psql garde la liste pilote,
        # donc la forme 12 + 12 que ce test route (le contrat seul : test_3749).
        nature = {"version_only": False, "docs_only": False, "why": "",
                  "files": ["src/ameesh/db.py"]}
        with mock.patch.object(plan, "classify", return_value=dict(self.state)), \
                mock.patch.object(plan, "nature", return_value=nature):
            return plan.make_plan(event, {}, NOW, contract_policy=None, **kw)

    @staticmethod
    def _modules(p, driver):
        return sorted(m for part in p["parts"][driver] for m in part["modules"])

    def test_cpu_hello_changes_weights_without_changing_routed_hosts(self):
        ref = "refs/heads/integration/paquet-cpu"
        preliminary = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE)
        final = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                           routed_plan=preliminary,
                           cpu_models={"ameesh-ci-2": "AMD EPYC 7402P",
                                       "ameesh-ci-3": "AMD EPYC 7401P"})
        self.assertEqual(plan.routed_hosts(final), plan.routed_hosts(preliminary))
        for driver in ("psql", "psycopg"):
            self.assertEqual(self._modules(final, driver), self._modules(preliminary, driver))
            for part in final["parts"][driver]:
                if part["host"] == "ameesh-ci-2":
                    self.assertEqual(part["speed"], 1.0)
                if part["host"] == "ameesh-ci-3":
                    self.assertEqual(part["speed"], 0.75)

    def test_empty_preliminary_plan_does_not_route(self):
        ref = "refs/heads/integration/paquet-cpu"
        preliminary = self._plan("push", ref=ref, hosts="off", hosts_file=plan.HOSTS_FILE)
        final = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                           routed_plan=preliminary, cpu_models={})
        self.assertEqual(plan.routed_hosts(final), [])

    def test_final_plan_uses_measurements_only_for_matching_cpu_models(self):
        ref = "refs/heads/integration/paquet-cpu"
        models = {"ameesh-ci-1": "AMD EPYC 7401P", "ameesh-ci-2": "AMD EPYC 7402P",
                  "ameesh-ci-3": "AMD EPYC 7401P"}
        speeds = {"ameesh-ci-1": 0.624, "ameesh-ci-2": 1.0, "ameesh-ci-3": 0.655}
        measurement = {**_measure(speeds), "cpu_models": models}
        preliminary = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                                 hosts_measured=measurement)
        final = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                           hosts_measured=measurement, routed_plan=preliminary, cpu_models=models)
        self.assertEqual(final["routing"]["speeds"], speeds)
        self.assertTrue(final["routing"]["calibration"]["applied"])
        self.assertEqual(set(final["routing"]["speed_origins"].values()), {"calibration"})
        for parts in final["parts"].values():
            for part in parts:
                self.assertEqual(part["speed"], speeds[part["host"]])
        self.assertIn("host speeds used", plan.summary(final))
        changed = {**models, "ameesh-ci-1": "AMD EPYC 7402P"}
        final = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                           hosts_measured=measurement, routed_plan=preliminary, cpu_models=changed)
        self.assertFalse(final["routing"]["calibration"]["applied"])
        self.assertEqual(final["routing"]["speeds"],
                         {"ameesh-ci-1": 1.0, "ameesh-ci-2": 1.0, "ameesh-ci-3": 0.75})
        self.assertEqual(set(final["routing"]["speed_origins"].values()), {"cpu_model"})
        restarted = {**models, "ameesh-ci-1": models["ameesh-ci-1"] + "\nnew-boot"}
        final = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                           hosts_measured=measurement, routed_plan=preliminary, cpu_models=restarted)
        self.assertFalse(final["routing"]["calibration"]["applied"])

    def test_fresh_measurement_replaces_file_speeds_and_keeps_both_drivers(self):
        ref = "refs/heads/integration/paquet-h-20261215-01"
        old = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE)
        speeds = {"ameesh-ci-1": 0.25, "ameesh-ci-2": 1.0, "ameesh-ci-3": 1.0}
        new = self._plan("push", ref=ref, hosts_file=plan.HOSTS_FILE,
                         hosts_measured=_measure(speeds))
        self.assertTrue(new["routing"]["routed"])
        self.assertEqual(new["routing"]["source"], "file")
        cal = new["routing"]["calibration"]
        self.assertTrue(cal["applied"])
        self.assertEqual(cal["run"], 77)
        self.assertEqual(cal["speeds"], speeds)
        for driver in ("psql", "psycopg"):
            with self.subTest(driver=driver):
                self.assertEqual(self._modules(new, driver), self._modules(old, driver))
                self.assertEqual(len(new["parts"][driver]), 12)
                self.assertEqual({p["host"] for p in new["parts"][driver]},
                                 set(HOSTS))
                for part in new["parts"][driver]:
                    self.assertEqual(part["speed"], speeds[part["host"]])
        # Sous le placement réel (ci-1 lente à 0,25), l'ancien plan envoyait
        # à ci-1 des parts pesées pour 0,741 : son mur réel dépasse celui du
        # plan recalibré.
        def real_wall(p):
            return max(part["estimate_s"] / speeds[part["host"]]
                       for part in p["parts"]["psql"] + p["parts"]["psycopg"])
        self.assertLess(real_wall(new), real_wall(old))
        self.assertIn("host calibration (#10571, run 77", plan.summary(new))

    def test_fetcher_is_called_with_the_file_spec_in_file_mode(self):
        seen = {}

        def fetcher(spec, now):
            seen["spec"] = spec
            seen["now"] = now
            return _measure({h: 1.0 for h in HOSTS})

        p = self._plan("push", ref="refs/heads/integration/paquet-x",
                       hosts_file=plan.HOSTS_FILE, calibration_fetcher=fetcher)
        self.assertEqual(set(seen["spec"]), set(HOSTS))
        self.assertEqual(seen["spec"]["ameesh-ci-1"]["runners"], 8)
        self.assertEqual(seen["now"].tzinfo, datetime.timezone.utc)
        self.assertTrue(p["routing"]["calibration"]["applied"])

    def test_fetch_error_or_stale_measurement_falls_back_to_the_file(self):
        def broken(spec, now):
            raise plan.CalibrationError("API HTTP 502")

        p = self._plan("push", ref="refs/heads/integration/paquet-x",
                       hosts_file=plan.HOSTS_FILE, calibration_fetcher=broken)
        self.assertTrue(p["routing"]["routed"])
        cal = p["routing"]["calibration"]
        self.assertFalse(cal["applied"])
        self.assertIn("API HTTP 502", cal["why"])
        self.assertIn("not applied (API HTTP 502)", plan.summary(p))
        fallback = {0.741, 0.776, 1.0}
        for driver in ("psql", "psycopg"):
            self.assertEqual({part["speed"] for part in p["parts"][driver]}, fallback)
        stale = _measure({h: 1.0 for h in HOSTS},
                         completed_at=NOW - datetime.timedelta(hours=25))
        p = self._plan("push", ref="refs/heads/integration/paquet-x",
                       hosts_file=plan.HOSTS_FILE, hosts_measured=stale)
        self.assertFalse(p["routing"]["calibration"]["applied"])
        self.assertIn("périmées", p["routing"]["calibration"]["why"])
        self.assertEqual({part["speed"] for part in p["parts"]["psql"]}, fallback)

    def test_explicit_variable_and_kill_switch_never_fetch(self):
        fetcher = mock.Mock(side_effect=AssertionError("ne doit pas être appelé"))
        p = self._plan("push", ref="refs/heads/integration/paquet-x",
                       hosts=HOSTS_JSON, hosts_file=plan.HOSTS_FILE,
                       calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertEqual(p["routing"]["source"], "variable")
        self.assertFalse(p["routing"]["calibration"]["applied"])
        self.assertIn("AMEESH_CI_HOSTS", p["routing"]["calibration"]["why"])
        off = self._plan("push", ref="refs/heads/integration/paquet-x",
                         hosts="off", hosts_file=plan.HOSTS_FILE,
                         calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertNotIn("routing", off)
        for part in off["parts"]["psql"]:
            self.assertNotIn("host", part)

    def test_lot_and_priority_off_never_fetch(self):
        fetcher = mock.Mock(side_effect=AssertionError("ne doit pas être appelé"))
        p = self._plan("push", ref="refs/heads/lot/10571-repartition",
                       hosts_file=plan.HOSTS_FILE, calibration_fetcher=fetcher)
        self.assertNotIn("calibration", p.get("routing") or {})
        p = self._plan("push", ref="refs/heads/integration/paquet-x",
                       hosts_file=plan.HOSTS_FILE, priority=False,
                       calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertFalse(p["routing"]["routed"])
        self.assertIn("priority pool off", p["routing"]["why"])
        full = self._plan("push", ref="refs/heads/main", psql_full=True,
                          hosts_file=plan.HOSTS_FILE, calibration_fetcher=fetcher)
        fetcher.assert_not_called()
        self.assertFalse(full["routing"]["routed"])

    def test_main_push_is_hosted_and_not_calibrated(self):
        # #11077 : la poussée main est hébergée hors pool ; ni routage par
        # hôte ni calibration de flotte pour elle.
        p = self._plan("push", ref="refs/heads/main", hosts_file=plan.HOSTS_FILE,
                       hosts_measured=_measure({h: 1.0 for h in HOSTS}))
        self.assertFalse(p["routing"]["routed"])
        self.assertNotIn("calibration", p["routing"])

    def test_smoothed_measurement_is_traced_and_used(self):
        latest = _measure({"ameesh-ci-1": 0.677, "ameesh-ci-2": 0.8,
                           "ameesh-ci-3": 1.0}, run=77)
        previous = _measure({"ameesh-ci-1": 0.741, "ameesh-ci-2": 0.71,
                             "ameesh-ci-3": 1.0}, run=76)
        smoothed = plan.combine_measurements(latest, previous)
        p = self._plan("push", ref="refs/heads/integration/paquet-h-20261215-01",
                       hosts_file=plan.HOSTS_FILE, hosts_measured=smoothed)
        cal = p["routing"]["calibration"]
        self.assertTrue(cal["applied"])
        self.assertEqual(cal["speeds"],
                         {"ameesh-ci-1": 0.709, "ameesh-ci-2": 0.755,
                          "ameesh-ci-3": 1.0})
        self.assertTrue(cal["smoothing"]["applied"])
        self.assertEqual(cal["smoothing"]["runs"], [77, 76])
        for driver in ("psql", "psycopg"):
            self.assertEqual({part["speed"] for part in p["parts"][driver]},
                             {0.709, 0.755, 1.0})
        text = plan.summary(p)
        self.assertIn("lissée avec run 76 (#10593)", text)


class WorkflowTest(unittest.TestCase):
    def test_plan_job_reads_the_actions_api_with_a_read_only_token(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("--hosts-calibration auto", text)
        self.assertIn("GH_TOKEN: ${{ github.token }}", text)
        plan_job = text.split("\n  plan:\n", 1)[1].split("\n  attente:\n", 1)[0]
        self.assertIn("actions: read", plan_job)
        self.assertIn("--hosts-calibration auto", plan_job)


if __name__ == "__main__":
    unittest.main()
