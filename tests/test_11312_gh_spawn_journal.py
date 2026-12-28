# SPDX-License-Identifier: AGPL-3.0-only
"""#11312 : les `gh` lancés hors shim (minuteries, exécuteur) sont attribués."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from ameesh import ci, ci_disk, github_usage, storage

from .support import PgTestCase

NOW = 499_062 * 3600 + 120  # 2026-12-07T06:02Z
HOUR = 499_062


def _journal(state_dir):
    path = os.path.join(state_dir, "github", "gestes-2026-12.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


class RecordSpawnTest(unittest.TestCase):

    def test_direct_gh_is_journaled_with_its_caller_and_attributed(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(sys, "argv", ["/venv/bin/ameesh", "notify", "--once",
                                                "--only", "ci"]), \
                mock.patch.dict(os.environ, {"AMEESH_ROLE": "mesh-design"}):
            os.environ.pop("AGENT_MAIL_NAME", None)
            self.assertTrue(github_usage.record_spawn(
                d, None, ["/usr/bin/gh", "api", "repos/o/r/actions/runs?per_page=1"],
                env={"PATH": "/usr/bin"}, now=NOW))
            rows = _journal(d)
            direct = github_usage.direct_usage(d, HOUR)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["caller"], "ameesh notify ci")
        self.assertEqual(rows[0]["role"], "mesh-design")
        self.assertEqual(rows[0]["source"], "popen")
        self.assertEqual(direct["by_resource"], {"core": 1})
        self.assertEqual(direct["top"][0]["agent"], "[ameesh notify ci]")

    def test_shim_gh_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as d:
            bin_dir = os.path.join(d, "github", "bin")
            os.makedirs(bin_dir)
            shim = os.path.join(bin_dir, "gh")
            with open(shim, "w") as fh:
                fh.write("#!/bin/sh\n")
            os.chmod(shim, 0o755)
            env = {"PATH": bin_dir + ":/usr/bin", "AMEESH_GH_JOURNAL": "x"}
            self.assertFalse(github_usage.record_spawn(d, None, ["gh", "pr", "view", "1"],
                                                       env=env, now=NOW))
            # sans journal du shim dans l'environnement, le shim ne consigne rien
            self.assertTrue(github_usage.record_spawn(
                d, None, ["gh", "pr", "view", "1"], env={"PATH": bin_dir}, now=NOW))
            self.assertEqual(len(_journal(d)), 1)

    def test_other_programs_and_shell_strings_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(github_usage.record_spawn(d, None, ["git", "fetch"], now=NOW))
            self.assertFalse(github_usage.record_spawn(d, "/bin/sh", "gh api x", now=NOW))
            self.assertEqual(_journal(d), [])

    def test_values_never_reach_the_caller_label(self):
        self.assertEqual(github_usage._caller_label(
            ["/x/paquet-horaire.py", "tick", "--repo", "/home/a/b", "--pilot", "mesh-design"]),
            "paquet-horaire.py tick")
        self.assertEqual(github_usage._caller_label(
            ["ameesh", "login", "--password", "secret", "ghp_" + "a" * 20]), "ameesh")
        self.assertEqual(github_usage._caller_label(
            ["ameesh", "notify", "--once", "--only", "ci"]), "ameesh notify ci")
        self.assertEqual(github_usage._caller_label(
            ["ameesh", "role", "run", "mesh-design", "--", "x"]), "ameesh role run")
        self.assertEqual(github_usage._caller_label(["ameesh", "work", "show", "11312"]),
                         "ameesh work show")

    def test_token_shaped_values_never_reach_the_caller_label(self):
        for token in ("ghp_abcdefghijklmnopqrst", "gho_" + "a" * 36, "github_pat_" + "a" * 30,
                      "sk-" + "a" * 20, "xoxb-abcdefghij", "a" * 21):
            for opt in ("--only", "--pass", "--project"):
                label = github_usage._caller_label(["ameesh", "notify", opt, token])
                self.assertEqual(label, "ameesh notify", (opt, token))
            self.assertNotIn(token, github_usage._caller_label(["ameesh", "notify", token]))
        self.assertEqual(github_usage._caller_label(
            ["paquet-auto.py", "--publish", "lot-ref", "tick"]), "paquet-auto.py")
        for secret in ("secretpassword", "pypi-abcdefghijklm", "hunter2"):
            for argv in (["ameesh", "notify", "--only", secret],
                         ["ameesh", "notify", "--only", "ci," + secret],
                         ["ameesh", "role", "run", "x", "--pass", secret],
                         ["ameesh", "notify", "--project", secret],
                         ["ameesh", "login", secret], ["ameesh", "notify", secret, "ci"]):
                self.assertNotIn(secret, github_usage._caller_label(argv), argv)
        self.assertEqual(github_usage._caller_label(
            ["ameesh", "notify", "--only", "ci,issues"]), "ameesh notify ci,issues")
        self.assertEqual(github_usage._caller_label(
            ["ameesh", "role", "run", "--pass", "alerts"]), "ameesh role run alerts")

    def test_closed_values_follow_their_sources(self):
        from ameesh import notify, role_run
        self.assertEqual(github_usage._CALLER_VALUES["--only"],
                         frozenset(notify.ONLY_PASSES + notify.ROLE_ONLY_PASSES))
        action = next(a for a in role_run.build_parser()._actions if "--pass" in a.option_strings)
        self.assertEqual(github_usage._CALLER_VALUES["--pass"], frozenset(action.choices))


class AuditHookTest(unittest.TestCase):

    def test_disabled_by_the_test_suite(self):
        with mock.patch.dict(github_usage._SPAWN, {"installed": True, "state_dir": None}):
            github_usage.install_spawn_journal({github_usage.SPAWN_JOURNAL_ENV: "0"})
            self.assertIsNone(github_usage._SPAWN["state_dir"])

    def test_hook_sees_a_real_popen_in_a_fresh_process(self):
        # le hook d'audit ne se retire pas : il est posé dans un processus neuf
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "bin")
            os.makedirs(fake)
            gh = os.path.join(fake, "gh")
            with open(gh, "w") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(gh, os.stat(gh).st_mode | stat.S_IEXEC)
            script = textwrap.dedent("""
                import subprocess
                from ameesh.github_usage import install_spawn_journal
                install_spawn_journal()
                subprocess.run(["gh", "run", "list"], check=True)
                subprocess.run(["true"], check=True)
            """)
            env = dict(os.environ, AMEESH_GITHUB_STATE=d,
                       PATH=fake + os.pathsep + os.environ.get("PATH", ""))
            env.pop("AMEESH_GH_JOURNAL", None)
            env.pop(github_usage.SPAWN_JOURNAL_ENV, None)
            subprocess.run([sys.executable, "-c", script], check=True, env=env)
            names = [n for n in os.listdir(os.path.join(d, "github")) if n.startswith("gestes-")]
            with open(os.path.join(d, "github", names[0]), encoding="utf-8") as fh:
                rows = [json.loads(line) for line in fh]
        self.assertEqual([r["argv"] for r in rows], [["run", "list"]])


class DiskReadBoundTest(PgTestCase):
    """#11312 : le relevé des sondes disque (jobs et annotations sans ETag)
    part au plus une fois par `READ_INTERVAL`, même quand chaque minute lance
    un `notify --once` neuf : le tic suivant ne coûte aucun appel."""

    REPO = "acme/widget"

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE ci_disk_state, ci_disk_dispatch")

    def _tick(self, at, calls):
        watcher = ci.Watcher(self.cfg, clock=lambda: at, log=lambda _t: None)

        def api(path):
            calls.append(path)
            return {}
        watcher.api = api
        with mock.patch.object(watcher, "discovered_workflows",
                               return_value=(ci_disk.WORKFLOW,)), \
                mock.patch.object(watcher, "_dispatch_disk"):
            watcher._disks(self.db, self.REPO, ("main",))

    def test_fresh_once_processes_share_the_interval(self):
        now = 1_793_700_000.0
        calls: list[str] = []
        self._tick(now, calls)
        first = len(calls)
        self.assertGreater(first, 0)
        for minute in range(1, int(ci_disk.READ_INTERVAL // 60)):
            self._tick(now + 60 * minute, calls)
        self.assertEqual(len(calls), first)        # quatre tics suivants : 0 appel
        self._tick(now + ci_disk.READ_INTERVAL, calls)
        self.assertEqual(len(calls), 2 * first)

    def test_claim_is_keyed_apart_from_the_dispatch_intent(self):
        st = storage.of(self.db).ci
        self.assertTrue(st.claim_disk_read(self.REPO, now=100.0, interval_s=300))
        self.assertTrue(st.claim_disk_dispatch(self.REPO, now=100.0, interval_s=300))
        self.assertFalse(st.claim_disk_read(self.REPO, now=200.0, interval_s=300))


if __name__ == "__main__":
    unittest.main()
