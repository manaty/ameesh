# SPDX-License-Identifier: AGPL-3.0-only
"""#11052 : l'unité release a son propre TMPDIR, hors du /tmp partagé.

Constat : `ameesh-release.service` n'héritait pas de TMPDIR ; `ci_parts.due`,
la prévalidation et les contrôles du train créaient leurs arbres de 60 à
165 Mo dans le `/tmp` partagé (tmpfs en mémoire), d'où des `tmp_orphan` sur
AG2. Témoins : l'unité rendue et les unités déployées posent un TMPDIR sur
disque, dans un cache 0700 propre à l'unité, nettoyé autour de chaque passe ;
`ci_parts.due` et `packet_ci.Nexlink.resolve` suivent le TMPDIR courant et
n'écrivent rien dans le cache `/tmp` de `tempfile` quand il est posé.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import ci_parts, prevalidation_calls, radar, role_timers
from ameesh.modules.nexlink import packet_ci

from .test_1651_ci_parts import FAKE_BWRAP

ROOT = Path(__file__).resolve().parents[1]

SELECTOR = '''\
import json
import sys

args = sys.argv[1:]
out = args[args.index("--out") + 1]
with open(out, "w", encoding="utf-8") as handle:
    json.dump({"schema": "test-lot-plan/1", "due": ["lot/foo"]}, handle)
'''

WORKFLOW = "name: foo\non: push\njobs:\n  lot-pending:\n    context: lot/foo\n"


def _git(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True,
        env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                 GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                 GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))
    if proc.returncode != 0:
        raise AssertionError("git %s : %s" % (" ".join(args), proc.stderr))
    return proc.stdout.strip()


class ReleaseUnitTmpdirTest(unittest.TestCase):
    def test_the_rendered_unit_sets_and_cleans_its_tmpdir(self):
        text = role_timers.render_release_service(bin_path="/opt/ameesh/bin/ameesh")
        for line in ("CacheDirectory=ameesh/release",
                     "CacheDirectoryMode=0700",
                     "Environment=TMPDIR=%C/ameesh/release",
                     "ExecStartPre=-/usr/bin/find %C/ameesh/release -mindepth 1 -delete",
                     "ExecStopPost=-/usr/bin/find %C/ameesh/release -mindepth 1 -delete"):
            self.assertIn(line + "\n", text)

    def test_the_deploy_units_set_their_own_on_disk_tmpdirs(self):
        for name, cache in (("ameesh-release.service", "ameesh/release"),
                            ("ameesh-release-nexlink.service", "ameesh/release-nexlink")):
            text = (ROOT / "deploy/systemd" / name).read_text(encoding="utf-8")
            with self.subTest(unit=name):
                self.assertIn("CacheDirectory=%s\n" % cache, text)
                self.assertIn("CacheDirectoryMode=0700\n", text)
                self.assertIn("Environment=TMPDIR=%%C/%s\n" % cache, text)
                self.assertIn("ExecStartPre=-/usr/bin/find %%C/%s -mindepth 1 -delete\n"
                              % cache, text)
                self.assertIn("ExecStopPost=-/usr/bin/find %%C/%s -mindepth 1 -delete\n"
                              % cache, text)


class TempDirHonouredTest(unittest.TestCase):
    """Aucun dossier temporaire dans le cache `tempfile` (l'ancien /tmp)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = str(self.root / "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        self.write("scripts/ci/lot-plan.py", SELECTOR)
        self.write(".github/workflows/foo.yml", WORKFLOW)
        self.base = self.commit("base")
        self.write("src/file.txt", "head\n")
        self.head = self.commit("head")
        self.decoy = str(self.root / "tempfile-cache-tmp")
        os.makedirs(self.decoy)
        self.unit_tmp = str(self.root / "unit-tmp")
        os.makedirs(self.unit_tmp)
        sandbox = self.root / "sandbox-bin"
        sandbox.mkdir()
        log = str(self.root / "bwrap.log")
        bwrap = sandbox / "bwrap"
        bwrap.write_text(FAKE_BWRAP.format(python=sys.executable, log=log),
                         encoding="utf-8")
        bwrap.chmod(0o755)
        self.patches = [
            mock.patch.dict(os.environ, {
                "PATH": str(sandbox) + os.pathsep + os.environ.get("PATH", ""),
                "TMPDIR": self.unit_tmp,
            }),
            mock.patch.object(tempfile, "tempdir", self.decoy),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.plan = radar.parse_ci_parts({
            "selector": "scripts/ci/lot-plan.py",
            "argv": [sys.executable, "{selector}", "--files", "{files}",
                     "--out", "{out}"],
            "schema": "test-lot-plan/1",
        }, "fixture")
        self.project = type("Project", (), {"name": "fixture", "ci_parts": self.plan})()

    def write(self, path: str, text: str) -> None:
        target = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message: str) -> str:
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def test_due_uses_the_current_tmpdir_not_the_cached_tempfile_dir(self):
        seen = []
        real_extract = ci_parts.extract

        def recording_extract(repo, commit, dest):
            seen.append(os.path.dirname(dest))
            return real_extract(repo, commit, dest)

        with mock.patch.object(ci_parts, "extract", side_effect=recording_extract):
            proof = ci_parts.due(self.project, self.head, self.base, self.repo)
        self.assertEqual(proof["due"], ("lot/foo",))
        self.assertEqual(len(seen), 1)
        tmp = seen[0]
        self.assertEqual(os.path.realpath(os.path.dirname(tmp)),
                         os.path.realpath(self.unit_tmp))
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual(os.listdir(self.decoy), [])
        self.assertEqual(os.listdir(self.unit_tmp), [])

    def test_packet_ci_resolution_uses_the_current_tmpdir(self):
        contract = packet_ci.Nexlink()
        contract.ci_parts = self.plan
        with mock.patch.object(packet_ci.Nexlink, "_audit_base", return_value=None):
            due = contract.resolve({"head": self.head, "base": self.base},
                                   repo=self.repo)
        self.assertEqual([(item.context, item.path) for item in due],
                         [("lot/foo", ".github/workflows/foo.yml")])
        self.assertEqual(os.listdir(self.decoy), [])
        self.assertEqual(os.listdir(self.unit_tmp), [])



class PrevalidationScratchTest(unittest.TestCase):
    """#11494 : sans TMPDIR sur disque, les arbres de prévalidation vont sous
    l'état ameesh (`<état>/tmp`), jamais en `/tmp/ameesh-prevalidation-*`."""

    def test_scratch_parent_never_falls_back_to_shared_tmp(self):
        state = tempfile.mkdtemp(dir=os.path.expanduser("~"),
                                 prefix=".ameesh-test-11494-")
        self.addCleanup(lambda: __import__("shutil").rmtree(state, True))
        for tmpdir in (None, "/tmp", "/tmp/sous"):
            env = {"AMEESH_STATE": state}
            if tmpdir is not None:
                env["TMPDIR"] = tmpdir
            with mock.patch.dict(os.environ, env, clear=False):
                if tmpdir is None:
                    os.environ.pop("TMPDIR", None)
                parent = prevalidation_calls._scratch_parent()
            self.assertEqual(parent, os.path.join(os.path.realpath(state), "tmp"),
                             tmpdir)
        with mock.patch.dict(os.environ, {"TMPDIR": state}):
            self.assertEqual(prevalidation_calls._scratch_parent(),
                             os.path.realpath(state))

if __name__ == "__main__":
    unittest.main()
