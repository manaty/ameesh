# SPDX-License-Identifier: AGPL-3.0-only
"""#10578 : la mesure disque survit au réveil et une mesure périmée alerte.

Constat du 15/12 : après réveil de ci-1/ci-2 à 23:54Z, les snapshots sont
restés figés à 23:39/23:44Z pendant plus de 4 h alors que le timer était
`active` et que les jobs publiaient sans erreur. La minuterie ne portait
qu'une ancre relative (`OnBootSec` + `OnUnitActiveSec`) : sans prochaine
échéance (`NextElapse=infinity`), elle ne se déclenche plus et le contrôle
`is-active` reste vert. Le contrôle opérateur doit lire la fraîcheur du
snapshot sans le rajeunir, et la grâce de réveil ne doit pas être rouverte
par une coupure d'observation de l'adaptateur.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from ameesh import ci_disk
from ameesh.storage.postgres.vm_adapter import Queue
from .support import PgTestCase
from .test_5325_ci_disque import disque

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0


def reading(path: Path, stamp: float, **over) -> None:
    path.write_text(json.dumps(dict(
        {"schema": "ameesh-ci-disk/1", "host": "ci-a", "volume": "/",
         "free_bytes": 40 * 1024**3, "total_bytes": 80 * 1024**3,
         "sampled_ts": stamp}, **over)))


class TimerTest(unittest.TestCase):
    def test_timer_has_an_absolute_anchor_and_persists_across_wake(self):
        text = (ROOT / "deploy/ci-flotte/ameesh-ci-mesure.timer").read_text()
        timer = {}
        section = None
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
                continue
            if section == "Timer" and "=" in line:
                key, value = line.split("=", 1)
                timer[key.strip()] = value.strip()
        self.assertEqual(timer.get("OnCalendar"), "*:0/5")
        self.assertEqual(timer.get("Persistent"), "true")
        # Une ancre relative seule peut rester sans prochaine échéance après
        # redémarrage de la minuterie ; l'absolue et la persistance la gardent.
        self.assertNotIn("OnUnitActiveSec", timer)
        self.assertEqual(timer.get("OnBootSec"), "30s")


class FraicheurTest(unittest.TestCase):
    def test_fresh_snapshot_is_accepted_without_rewriting_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.json"
            reading(path, NOW - 60)
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            result = disque.fraicheur(path, maintenant=NOW)
            self.assertEqual(result["sampled_ts"], NOW - 60)
            self.assertEqual(result["age_s"], 60)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_stale_missing_or_forged_snapshot_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot.json"
            with self.assertRaises((OSError, ValueError)):
                disque.fraicheur(path, maintenant=NOW)
            for stamp, over in ((NOW - disque.FRAICHEUR_MAX_S - 1, {}),
                                (NOW + 301, {}),
                                (True, {}),
                                (float("nan"), {}),
                                (NOW - 60, {"schema": "other"})):
                reading(path, stamp, **over)
                with self.subTest(stamp=stamp, over=over), \
                        self.assertRaises(ValueError):
                    disque.fraicheur(path, maintenant=NOW)


FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
set -euo pipefail
prop=
for arg in "$@"; do
  case "$arg" in
    --property=*) prop=${arg#--property=} ;;
  esac
done
if [ "${1:-}" != show ]; then exit 0; fi
case "$prop" in
  NextElapseUSecRealtime) printf '%s\n' "${FAKE_REALTIME-}" ;;
  NextElapseUSecMonotonic) printf '%s\n' "${FAKE_MONOTONIC-}" ;;
esac
"""


class TimerElapseCheckTest(unittest.TestCase):
    installer = ROOT / "deploy/ci-flotte/install-disque.sh"

    def check(self, realtime, monotonic):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "systemctl"
            fake.write_text(FAKE_SYSTEMCTL)
            fake.chmod(0o755)
            env = dict(os.environ,
                       PATH=f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}",
                       FAKE_REALTIME=realtime, FAKE_MONOTONIC=monotonic)
            return subprocess.run(
                ["bash", "-c",
                 'source "$1"; has_next_elapse ameesh-ci-mesure.timer',
                 "bash", str(self.installer)],
                env=env, text=True, capture_output=True)

    def test_calendar_timer_without_monotonic_elapse_is_healthy(self):
        # Cas réel d'un timer OnCalendar actif : l'échéance est portée par
        # NextElapseUSecRealtime et NextElapseUSecMonotonic vaut 0.
        result = self.check("Tue 2026-12-15 05:00:00 UTC", "0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_monotonic_timer_elapse_is_accepted(self):
        result = self.check("", "5min")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_no_next_elapse_is_refused(self):
        for realtime, monotonic in (("", "infinity"), ("0", "0"),
                                    ("", "n/a"), ("", "")):
            with self.subTest(realtime=realtime, monotonic=monotonic):
                result = self.check(realtime, monotonic)
                self.assertNotEqual(result.returncode, 0,
                                    result.stdout + result.stderr)


class InstallationCheckTest(unittest.TestCase):
    def test_check_reads_freshness_without_rejuvenating_the_snapshot(self):
        installer = ROOT / "deploy/ci-flotte/install-disque.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, CI_FLOTTE_TEST_ROOT=tmp)

            def run(mode):
                return subprocess.run(["bash", str(installer), mode], env=env,
                                      text=True, capture_output=True)

            self.assertEqual(run("--install").returncode, 0)
            # Root isolé sans minuterie : pas de snapshot exigé avant la pose.
            self.assertEqual(run("--check").returncode, 0)
            snap = root / "var/lib/ameesh-ci-disk/snapshot.json"
            reading(snap, time.time() - 30)
            fresh = run("--check")
            self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
            reading(snap, time.time() - disque.FRAICHEUR_MAX_S - 60)
            before = (snap.read_bytes(), snap.stat().st_mtime_ns)
            stale = run("--check")
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn("KO", stale.stdout)
            self.assertEqual((snap.read_bytes(), snap.stat().st_mtime_ns), before)


class WakeGraceTest(unittest.TestCase):
    def runner(self):
        return {"repo": "acme/widget", "name": "ci-a-1", "online": True,
                "seen_ts": NOW - 10, "state_seen_ts": NOW - 10}

    def observation(self, **over):
        return dict({"host": "ci-a", "provider_state": "running",
                     "on_ts": NOW - 60, "off_ts": NOW - 5 * 3600,
                     "poweron_ts": None, "wake_measured_ts": NOW - 3 * 3600,
                     "seen_ts": NOW - 10}, **over)

    def test_worker_observation_gap_does_not_reopen_the_wake_grace(self):
        # on_ts est réinitialisé par la coupure du worker ; l'heure de réveil
        # durable reste NOW - 3 h, donc la grâce de 90 min est expirée.
        states = ci_disk.power(["ci-a"], [self.runner()], [self.observation()], NOW)
        self.assertEqual(states, {"ci-a": ("awake", NOW - 3 * 3600)})
        row = {"repo": "acme/widget", "host": "ci-a", "volume": "/", "run_id": 1,
               "free_bytes": 40 * 1024**3, "total_bytes": 80 * 1024**3,
               "sampled_ts": NOW - 4 * 3600, "first_seen_ts": NOW - 86400}
        alerts = ci_disk.findings([row], [], NOW, states=states)
        self.assertEqual([a["type"] for a in alerts], ["ci_disk_unreadable"])
        self.assertEqual(row["sampled_ts"], NOW - 4 * 3600)

    def test_poweron_and_measured_wake_stay_above_observation_continuity(self):
        obs = self.observation(on_ts=NOW - 60, off_ts=NOW - 4 * 3600,
                               poweron_ts=NOW - 3000, wake_measured_ts=NOW - 2900)
        self.assertEqual(
            ci_disk.power(["ci-a"], [self.runner()], [obs], NOW),
            {"ci-a": ("awake", NOW - 3000)})
        # Repli sans poweron_at : l'heure mesurée du réveil reste l'ancre.
        obs.pop("poweron_ts")
        self.assertEqual(
            ci_disk.power(["ci-a"], [self.runner()], [obs], NOW),
            {"ci-a": ("awake", NOW - 2900)})

    def test_manual_wake_after_sleep_uses_the_current_episode_anchor(self):
        # Réveil adaptateur jour 1, arrêt jour 2, réveil manuel ou fournisseur
        # jour 3 : la mesure du jour 1 et l'heure d'arrêt sont d'un autre
        # épisode ; on_ts porte le réveil courant et la grâce reste ouverte.
        obs = self.observation(poweron_ts=None,
                               wake_measured_ts=NOW - 3 * 86400,
                               off_ts=NOW - 2 * 86400, on_ts=NOW - 60)
        states = ci_disk.power(["ci-a"], [self.runner()], [obs], NOW)
        self.assertEqual(states, {"ci-a": ("awake", NOW - 60)})
        row = {"repo": "acme/widget", "host": "ci-a", "volume": "/", "run_id": 1,
               "free_bytes": 40 * 1024**3, "total_bytes": 80 * 1024**3,
               "sampled_ts": NOW - 4 * 3600, "first_seen_ts": NOW - 86400}
        self.assertEqual(ci_disk.findings([row], [], NOW, states=states), [])

    def test_off_since_is_never_a_wake_time(self):
        # Jamais de réveil adaptateur mesuré : l'arrêt reste l'ancre du
        # sommeil, pas celle du réveil manuel ou fournisseur.
        obs = self.observation(poweron_ts=None, wake_measured_ts=None,
                               off_ts=NOW - 3 * 86400, on_ts=NOW - 60)
        self.assertEqual(
            ci_disk.power(["ci-a"], [self.runner()], [obs], NOW),
            {"ci-a": ("awake", NOW - 60)})

    def test_confirmed_sleep_keeps_its_last_fresh_measurement(self):
        row = {"repo": "acme/widget", "host": "ci-a", "volume": "/", "run_id": 1,
               "free_bytes": 40 * 1024**3, "total_bytes": 80 * 1024**3,
               "sampled_ts": NOW - 10 * 3600, "first_seen_ts": NOW - 86400}
        asleep = {"ci-a": ("asleep", NOW - 9.5 * 3600)}
        self.assertEqual(ci_disk.findings([row], [], NOW, states=asleep), [])


class ObservationStorageTest(PgTestCase):
    def test_observations_publish_the_durable_wake_timestamps(self):
        self.db.execute("DELETE FROM vm_adapter_observations WHERE host='ci-a'")
        wake = dt.datetime.fromtimestamp(NOW - 3600, dt.timezone.utc)
        poweron = dt.datetime.fromtimestamp(NOW - 3500, dt.timezone.utc)
        self.db.execute(
            "INSERT INTO vm_adapter_observations(host,provider_state,on_since,"
            "off_since,poweron_at,wake_measured_for,updated_at) VALUES "
            "('ci-a','running',clock_timestamp(),clock_timestamp(),%s,%s,clock_timestamp())",
            (poweron, wake))
        row, = [r for r in Queue(self.db).observations() if r["host"] == "ci-a"]
        self.assertAlmostEqual(row["poweron_ts"], NOW - 3500, delta=2)
        self.assertAlmostEqual(row["wake_measured_ts"], NOW - 3600, delta=2)


if __name__ == "__main__":
    unittest.main()
