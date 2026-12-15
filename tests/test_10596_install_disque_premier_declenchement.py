# SPDX-License-Identifier: AGPL-3.0-only
"""#10596 : --install attend la fin du premier déclenchement du minuteur.

Juste après `systemctl enable --now`, le minuteur ameesh-ci-mesure.timer peut
être ActiveState=active SubState=running sans prochaine échéance calculée
jusqu'à la fin du service déclenché. Le contrôle de structure ne doit pas
conclure « has no next elapse » (rc 1) pendant cette fenêtre transitoire : il
attend la fin du service, borné à 45 s, puis vérifie l'échéance réelle.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "deploy/ci-flotte/install-disque.sh"

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  show)
    prop=
    for arg in "$@"; do
      case "$arg" in
        --property=*) prop=${arg#--property=} ;;
      esac
    done
    case "$prop" in
      NextElapseUSecRealtime) cat "$FAKE_STATE_DIR/realtime" ;;
      NextElapseUSecMonotonic) cat "$FAKE_STATE_DIR/monotonic" ;;
      ActiveState) cat "$FAKE_STATE_DIR/active" ;;
      SubState) cat "$FAKE_STATE_DIR/substate" ;;
    esac
    ;;
  is-active) exit 0 ;;
  *) exit 0 ;;
esac
"""


class TimerElapseWaitTest(unittest.TestCase):
    def run_bash(self, code, *, realtime="", monotonic="0",
                 active="active", substate="running"):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            fake = state / "systemctl"
            fake.write_text(FAKE_SYSTEMCTL)
            fake.chmod(0o755)
            for name, value in (("realtime", realtime), ("monotonic", monotonic),
                                ("active", active), ("substate", substate)):
                (state / name).write_text(value + "\n")
            env = dict(os.environ,
                       PATH=f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}",
                       FAKE_STATE_DIR=str(state))
            result = subprocess.run(
                ["bash", "-c", code, "bash", str(INSTALLER)], env=env,
                text=True, capture_output=True)
            sleeps = (state / "sleeps").read_text() if (state / "sleeps").exists() else ""
            return result, len(sleeps), state

    def test_running_timer_without_elapse_is_waited_then_accepted(self):
        code = r'''
source "$1"
sleep() {
  printf x >> "$FAKE_STATE_DIR/sleeps"
  printf 'Tue 2026-12-15 09:05:00 UTC\n' > "$FAKE_STATE_DIR/realtime"
  printf 'waiting\n' > "$FAKE_STATE_DIR/substate"
}
wait_next_elapse ameesh-ci-mesure.timer 3
'''
        result, sleeps, _ = self.run_bash(code)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sleeps, 1)

    def test_running_timer_without_elapse_stays_bounded(self):
        code = r'''
source "$1"
sleep() { printf x >> "$FAKE_STATE_DIR/sleeps"; }
wait_next_elapse ameesh-ci-mesure.timer 2
'''
        result, sleeps, _ = self.run_bash(code)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sleeps, 2)

    def test_waiting_timer_without_elapse_fails_without_waiting(self):
        code = r'''
source "$1"
sleep() { printf x >> "$FAKE_STATE_DIR/sleeps"; }
wait_next_elapse ameesh-ci-mesure.timer 3
'''
        result, sleeps, _ = self.run_bash(
            code, realtime="", monotonic="infinity", active="active",
            substate="waiting")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sleeps, 0)

    def test_elapsed_timer_is_accepted_without_waiting(self):
        code = r'''
source "$1"
sleep() { printf x >> "$FAKE_STATE_DIR/sleeps"; }
wait_next_elapse ameesh-ci-mesure.timer 3
'''
        result, sleeps, _ = self.run_bash(
            code, realtime="Tue 2026-12-15 09:05:00 UTC", substate="waiting")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sleeps, 0)


class CheckDuringFirstTriggerTest(unittest.TestCase):
    def test_structure_check_waits_for_running_timer_instead_of_ko(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            fake = state / "systemctl"
            fake.write_text(FAKE_SYSTEMCTL)
            fake.chmod(0o755)
            for name, value in (("realtime", ""), ("monotonic", "0"),
                                ("active", "active"), ("substate", "running")):
                (state / name).write_text(value + "\n")
            env = dict(os.environ,
                       PATH=f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}",
                       FAKE_STATE_DIR=str(state))
            code = r'''
source "$1"
stat() { echo 0:755; }
sleep() {
  printf x >> "$FAKE_STATE_DIR/sleeps"
  printf 'Tue 2026-12-15 09:05:00 UTC\n' > "$FAKE_STATE_DIR/realtime"
  printf 'waiting\n' > "$FAKE_STATE_DIR/substate"
}
check structure
'''
            result = subprocess.run(
                ["bash", "-c", code, "bash", str(INSTALLER)], env=env,
                text=True, capture_output=True)
            self.assertNotIn("KO ameesh-ci-mesure.timer has no next elapse",
                             result.stdout, result.stderr)
            self.assertTrue((state / "sleeps").exists(),
                            result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
