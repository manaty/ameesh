# SPDX-License-Identifier: AGPL-3.0-only
"""#11072 : contrôles du train et du gel sans TMPDIR n'écrivent plus dans /tmp.

Constat : `ameesh-train-check-*` (train_ci) et `ameesh-freeze-checks-*`
(freeze_checks) suivaient le TMPDIR de l'appelant, mais un appelant sans
TMPDIR (unité de l'exécuteur, commande hors tour) retombait dans le /tmp
partagé via le cache de `tempfile`. Témoins : avec TMPDIR absent, les deux
arbres sont créés sous l'état ameesh (`<état>/tmp`), nettoyés, et le cache
`tempfile` (l'ancien /tmp) reste vide ; les gabarits d'exécuteur posent leur
TMPDIR privé hors du /tmp partagé.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import freeze_checks, train_ci

ROOT = Path(__file__).resolve().parents[1]

GIT_ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
    GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
    GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
)

SCRIPT = '''\
import json
import os

with open(os.environ["MARKER"], "w", encoding="utf-8") as handle:
    json.dump({"cwd": os.getcwd(), "tmpdir": os.environ.get("TMPDIR", "")}, handle)
'''


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, env=GIT_ENV)
    if proc.returncode:
        raise AssertionError("git %s : %s" % (" ".join(args), proc.stderr))
    return proc.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _test_parent() -> str:
    """Bac de test hors du /tmp partagé, même si le TMPDIR du runner y pointe.

    Les tests simulent l'état et le home sous ce bac ; s'il tombait sous
    /tmp, `_tmp_parent` le refuserait à juste titre et ne testerait plus le
    chemin visé (#11072)."""
    for candidate in (
            os.environ.get("TMPDIR"),
            os.path.join(os.path.expanduser("~"), ".local", "state", "ameesh",
                         "tmp"),
            "/var/tmp"):
        safe = freeze_checks._safe_tmpdir(candidate)
        if safe:
            os.makedirs(safe, mode=0o700, exist_ok=True)
            return safe
    raise RuntimeError("aucun bac de test hors de /tmp")


class WithoutTmpdirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ameesh-11072-",
                                              dir=_test_parent())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.decoy = self.root / "tempfile-cache-tmp"
        self.decoy.mkdir()

    def _without_tmpdir(self):
        """Environnement sans TMPDIR/TMP/TEMP, état ameesh sous le bac."""
        ctx = mock.patch.dict(os.environ)
        ctx.start()
        self.addCleanup(ctx.stop)
        for name in ("TMPDIR", "TMP", "TEMP"):
            os.environ.pop(name, None)
        os.environ["AMEESH_STATE"] = str(self.state)
        os.environ.pop("AGENT_MESH_STATE", None)

    def test_freeze_checks_without_tmpdir_stays_out_of_tempfile_cache(self):
        self._without_tmpdir()
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _write(repo, freeze_checks.SCRIPT, SCRIPT)
        sha = _commit(repo, "lot")
        marker = self.root / "marker.json"
        os.environ["MARKER"] = str(marker)
        with mock.patch.object(tempfile, "tempdir", str(self.decoy)):
            result = freeze_checks.run(str(repo), sha, gate=[], paths=[],
                                       renames=[])
        self.assertEqual(result["result"], "green")
        seen = json.loads(marker.read_text(encoding="utf-8"))
        parent = os.path.realpath(self.state / "tmp")
        self.assertTrue(seen["cwd"].startswith(parent + os.sep), seen)
        self.assertTrue(seen["tmpdir"].startswith(parent + os.sep), seen)
        self.assertEqual(os.listdir(self.decoy), [])
        self.assertEqual(os.listdir(parent), [])

    def test_train_check_without_tmpdir_stays_out_of_tempfile_cache(self):
        self._without_tmpdir()
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _write(repo, "scripts/check.py", "print('ok')\n")
        base = _commit(repo, "base")
        _git(repo, "checkout", "-q", "-b", "lot/1")
        _write(repo, "pkg/a.txt", "a\n")
        tip = _commit(repo, "lot")
        check = train_ci.TrustedCheck(
            name="controle", files=("scripts/check.py",),
            argv=("{python}", "-c", "print('ok')"), timeout=30)
        members = [{
            "work_item_id": 1, "generation": 1, "target": "main",
            "frozen_id": 1, "frozen_sha": tip, "source": "lot/1",
        }]
        plan = {"base": base, "head": tip, "members": members}
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        with mock.patch.object(tempfile, "tempdir", str(self.decoy)), \
                mock.patch.object(tempfile, "mkdtemp",
                                  side_effect=recording_mkdtemp):
            found, reason, status = train_ci.privacy_preflight(
                str(repo), plan, object(), members, check=check)
        self.assertEqual((found, reason, status), (None, "", "green"))
        self.assertEqual(len(created), 1)
        parent = os.path.realpath(self.state / "tmp")
        self.assertTrue(os.path.realpath(created[0]).startswith(parent + os.sep),
                        created)
        self.assertEqual(os.listdir(self.decoy), [])
        self.assertEqual(os.listdir(parent), [])

    def test_shared_tmp_tmpdir_is_refused(self):
        self._without_tmpdir()
        os.environ["TMPDIR"] = "/tmp"
        expected = os.path.realpath(self.state / "tmp")
        self.assertEqual(freeze_checks._tmp_parent(), expected)
        self.assertEqual(train_ci._tmp_parent(), expected)

    def test_state_symlink_to_shared_tmp_falls_back_to_home(self):
        self._without_tmpdir()
        link = self.root / "state-link"
        os.symlink("/tmp", link)
        os.environ["AMEESH_STATE"] = str(link)
        home = self.root / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        expected = os.path.realpath(home / ".local/state/ameesh/tmp")
        self.assertEqual(freeze_checks._tmp_parent(), expected)
        self.assertEqual(train_ci._tmp_parent(), expected)

    def test_all_candidates_under_shared_tmp_refused(self):
        self._without_tmpdir()
        os.environ["AMEESH_STATE"] = "/tmp/ameesh-11072-state"
        os.environ["HOME"] = "/tmp/ameesh-11072-home"
        with self.assertRaises(RuntimeError):
            freeze_checks._tmp_parent()
        with self.assertRaises(RuntimeError):
            train_ci._tmp_parent()

    def test_freeze_checks_with_shared_state_falls_back_to_home(self):
        self._without_tmpdir()
        shared = "/tmp/ameesh-11072-freeze-state-%d" % os.getpid()
        self.addCleanup(shutil.rmtree, shared, ignore_errors=True)
        os.environ["AMEESH_STATE"] = shared
        home = self.root / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _write(repo, freeze_checks.SCRIPT, SCRIPT)
        sha = _commit(repo, "lot")
        marker = self.root / "marker.json"
        os.environ["MARKER"] = str(marker)
        with mock.patch.object(tempfile, "tempdir", str(self.decoy)):
            result = freeze_checks.run(str(repo), sha, gate=[], paths=[],
                                       renames=[])
        self.assertEqual(result["result"], "green")
        seen = json.loads(marker.read_text(encoding="utf-8"))
        parent = os.path.realpath(home / ".local/state/ameesh/tmp")
        self.assertTrue(seen["cwd"].startswith(parent + os.sep), seen)
        self.assertEqual(os.listdir(self.decoy), [])
        self.assertFalse(os.path.exists(shared))

    def test_train_check_with_shared_state_falls_back_to_home(self):
        self._without_tmpdir()
        shared = "/tmp/ameesh-11072-train-state-%d" % os.getpid()
        self.addCleanup(shutil.rmtree, shared, ignore_errors=True)
        os.environ["AMEESH_STATE"] = shared
        home = self.root / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _write(repo, "scripts/check.py", "print('ok')\n")
        base = _commit(repo, "base")
        _git(repo, "checkout", "-q", "-b", "lot/1")
        _write(repo, "pkg/a.txt", "a\n")
        tip = _commit(repo, "lot")
        check = train_ci.TrustedCheck(
            name="controle", files=("scripts/check.py",),
            argv=("{python}", "-c", "print('ok')"), timeout=30)
        members = [{
            "work_item_id": 1, "generation": 1, "target": "main",
            "frozen_id": 1, "frozen_sha": tip, "source": "lot/1",
        }]
        plan = {"base": base, "head": tip, "members": members}
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def recording_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        with mock.patch.object(tempfile, "tempdir", str(self.decoy)), \
                mock.patch.object(tempfile, "mkdtemp",
                                  side_effect=recording_mkdtemp):
            found, reason, status = train_ci.privacy_preflight(
                str(repo), plan, object(), members, check=check)
        self.assertEqual((found, reason, status), (None, "", "green"))
        self.assertEqual(len(created), 1)
        parent = os.path.realpath(home / ".local/state/ameesh/tmp")
        self.assertTrue(os.path.realpath(created[0]).startswith(parent + os.sep),
                        created)
        self.assertEqual(os.listdir(self.decoy), [])
        self.assertFalse(os.path.exists(shared))


class RunnerUnitsTest(unittest.TestCase):
    def test_user_runner_unit_sets_and_cleans_private_tmpdir(self):
        text = (ROOT / "deploy/systemd/ameesh-runner-agent@.service").read_text(
            encoding="utf-8")
        for line in (
                "ExecStartPre=/usr/bin/install -d -m 0700 %C/ameesh/runner-%i",
                "ExecStartPre=-/usr/bin/find %C/ameesh/runner-%i -mindepth 1 -delete",
                "Environment=TMPDIR=%C/ameesh/runner-%i",
                "ExecStopPost=-/usr/bin/find %C/ameesh/runner-%i -mindepth 1 -delete"):
            self.assertIn(line + "\n", text)

    def test_server_runner_unit_sets_and_cleans_private_tmpdir(self):
        text = (ROOT / "deploy/serveur/ameesh-runner@.service").read_text(
            encoding="utf-8")
        cache = "/home/ameesh/.cache/ameesh/runner-%i"
        for line in (
                "ExecStartPre=/usr/bin/install -d -m 0700 " + cache,
                "ExecStartPre=-/usr/bin/find " + cache + " -mindepth 1 -delete",
                "Environment=TMPDIR=" + cache,
                "ExecStopPost=-/usr/bin/find " + cache + " -mindepth 1 -delete"):
            self.assertIn(line + "\n", text)


if __name__ == "__main__":
    unittest.main()
