# SPDX-License-Identifier: AGPL-3.0-only
"""#10470: the presence publisher follows the venv the poste catch-up installs.

pc-smichea published a presence at 2.13.4 (bb3e61b) while staging was at
355f595. The reading was not wrong: `ameesh-host-publish.service` runs
`~/.local/share/ameesh/venv/bin/ameesh`, the stable launcher that follows
`venv-courant`, and the poste's venv was genuinely still at 2.13.4 because
the workstation had not been caught up since 08/12. The unit copy, though,
is installed by hand (#2022) and had never been refreshed: it still ran the
five-minute timer replaced by #7654, so its gaps exceeded the 180-second
host-return window, and any hand edit of its `ExecStart` would survive every
update.

`poste.sh timers` now rewrites the two units from the installed snapshot
when the timer is already enabled, and restarts it. It never installs the
timer on a host where it is disabled: the template says not to run it next
to a runner. After the next catch-up the publisher therefore runs the venv
that `installer` just switched, and publishes the staging commit.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests import support  # noqa: F401 — environnement isolé du poste

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/mise-a-jour/poste.sh"
UNITS = ROOT / "deploy/systemd"
TARGET = "355f595936011dd57eaf2a5375eb3124320c5ade"

FAKE_AMEESH = """#!/usr/bin/env bash
set -euo pipefail
printf 'ameesh %s\\n' "$*" >> "${TEST_LOG:?}"
"""

#: is-enabled answers PUBLISH_ENABLED (0/1), every other call is logged.
FAKE_SYSTEMCTL = r"""#!/usr/bin/env python3
import os
import sys
from pathlib import Path

with Path(os.environ["TEST_LOG"]).open("a") as out:
    out.write("systemctl " + " ".join(sys.argv[1:]) + "\n")
args = sys.argv[1:]
if "--user" in args and "is-enabled" in args:
    sys.exit(0 if os.environ.get("PUBLISH_ENABLED") == "1" else 1)
sys.exit(0)
"""


class PublishUnitTest(unittest.TestCase):
    """The shipped units stay on the stable launcher and the return window."""

    def test_service_runs_the_stable_venv_launcher(self):
        text = (UNITS / "ameesh-host-publish.service").read_text()
        self.assertIn(
            "ExecStart=%h/.local/share/ameesh/venv/bin/ameesh hosts --publish",
            text)
        # Jamais un venv versionné : la bascule #1969 change venv-courant sous
        # le lanceur stable, sans réécrire l'unité.
        self.assertNotRegex(text, r"venv-[0-9a-f]{7,40}")

    def test_timer_keeps_the_host_return_window(self):
        text = (UNITS / "ameesh-host-publish.timer").read_text()
        self.assertIn("OnActiveSec=1min", text)
        self.assertIn("OnUnitActiveSec=60s", text)
        self.assertIn("AccuracySec=1s", text)
        self.assertIn("RandomizedDelaySec=10s", text)
        self.assertNotIn("OnBootSec", text)


class TimersTest(unittest.TestCase):
    """`poste.sh timers` refreshes an enabled publisher, never creates one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ameesh-10470-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.share = self.home / ".local/share/ameesh"
        self.bin = self.root / "bin"
        self.bin.mkdir(parents=True)
        self.log = self.root / "calls.log"
        self.write(self.bin / "systemctl", FAKE_SYSTEMCTL)
        venv = self.share / "venv/bin"
        venv.mkdir(parents=True)
        self.write(venv / "ameesh", FAKE_AMEESH)
        # #1969 : l'instantané installé porte les unités que `timers` réécrit.
        self.snapshot = self.share / ("src-" + TARGET[:7])
        source = self.snapshot / "deploy/systemd"
        source.mkdir(parents=True)
        for name in ("ameesh-host-publish.service",
                     "ameesh-host-publish.timer"):
            shutil.copy2(UNITS / name, source / name)
        (self.share / "src-current").symlink_to(self.snapshot.name)
        (self.home / ".config/ameesh").mkdir(parents=True)
        (self.home / ".config/ameesh/bascule.env").write_text("VM=simulation\n")
        # Le guest d'offload reçoit un instantané sans `.git` : le script tire
        # son DEPOT de `git rev-parse`, donc le banc lui donne un petit dépôt.
        self.repo = self.root / "repo"
        (self.repo / "deploy/mise-a-jour").mkdir(parents=True)
        shutil.copy2(SCRIPT, self.repo / "deploy/mise-a-jour/poste.sh")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True,
                       env=dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
                                GIT_CONFIG_GLOBAL=os.devnull))
        self.script = self.repo / "deploy/mise-a-jour/poste.sh"
        self.units = self.home / ".config/systemd/user"
        self.env = dict(
            os.environ, HOME=str(self.home), BASCULE_ENV=str(
                self.home / ".config/ameesh/bascule.env"),
            PATH=str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            TEST_LOG=str(self.log), PUBLISH_ENABLED="1",
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    @staticmethod
    def write(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def run_timers(self, **overrides):
        env = dict(self.env)
        env.update(overrides)
        return subprocess.run(["bash", str(self.script), "timers"], env=env,
                              capture_output=True, text=True)

    def test_enabled_timer_is_rewritten_from_the_installed_snapshot(self):
        p = self.run_timers()
        self.assertEqual(p.returncode, 0, p.stderr)
        for name in ("ameesh-host-publish.service",
                     "ameesh-host-publish.timer"):
            self.assertEqual((self.units / name).read_text(),
                             (self.snapshot / "deploy/systemd" / name).read_text(),
                             name)
        calls = self.log.read_text()
        self.assertIn("--user daemon-reload", calls)
        self.assertIn("--user restart ameesh-host-publish.timer", calls)
        self.assertIn("minuterie de présence réécrite", p.stdout)

    def test_disabled_timer_is_never_installed_next_to_a_runner(self):
        p = self.run_timers(PUBLISH_ENABLED="0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse((self.units / "ameesh-host-publish.service").exists())
        self.assertFalse((self.units / "ameesh-host-publish.timer").exists())
        self.assertNotIn("restart ameesh-host-publish.timer",
                         self.log.read_text())
        self.assertIn("laissée telle quelle", p.stdout)

    def test_missing_snapshot_leaves_the_live_unit_alone(self):
        (self.share / "src-current").unlink()
        (self.share / "src-current").symlink_to("src-absent")
        p = self.run_timers()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse((self.units / "ameesh-host-publish.timer").exists())
        self.assertIn("instantané installé absent", p.stderr)


if __name__ == "__main__":
    unittest.main()
