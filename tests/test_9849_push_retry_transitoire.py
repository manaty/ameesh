# SPDX-License-Identifier: AGPL-3.0-only
"""#9849 : `push_branch` de paquet-auto retente une fois un refus transitoire.

h-20261205-08 : `! [remote rejected] … (fatal error in commit_refs_rules)` à la
poussée, après les contrats verts ; le tic finissait en rc 1. Un dépôt nu local
dont le crochet `pre-receive` refuse la première poussée rejoue ce refus : la
seconde tentative (#1173) passe, et un refus répété reste une erreur.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "paquet-auto.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("test_9849_paquet_auto", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_9849_paquet_auto"] = module
    spec.loader.exec_module(module)
    return module


paquet_auto = _load_script()
from ameesh import gitpush  # noqa: E402  (src sur le chemin après le chargement)


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True)


def _retry_sleep():
    """Patch `time.sleep` for the retry delay only.

    `gitpush.time` is the shared `time` module: in CI (psycopg shard) other
    threads call `time.sleep(0.05)` at the same time. They keep their real
    sleep and are not counted (CI run 47552354562).
    """
    real = gitpush.time.sleep
    return mock.patch.object(
        gitpush.time, "sleep",
        side_effect=lambda delay: None if delay == gitpush.RETRY_DELAY_S else real(delay))


def _retry_calls(dormir):
    return [c for c in dormir.call_args_list
            if c == mock.call(gitpush.RETRY_DELAY_S)]


class PushRetryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.remote = root / "remote.git"
        self.work = root / "work"
        _git(root, "init", "-q", "--bare", str(self.remote))
        _git(root, "init", "-q", "-b", "main", str(self.work))
        _git(self.work, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-q", "--allow-empty", "-m", "x")
        _git(self.work, "branch", "integration/paquet-x")
        _git(self.work, "remote", "add", "origin", str(self.remote))
        self.counter = root / "refus"

    def _hook(self, refusals: int):
        """`pre-receive` qui refuse les `refusals` premières poussées."""
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text(
            "#!/bin/sh\n"
            "n=$(cat '%s' 2>/dev/null || echo 0)\n"
            "echo $((n + 1)) > '%s'\n"
            "if [ \"$n\" -lt %d ]; then\n"
            "  echo 'fatal error in commit_refs_rules' >&2; exit 1\n"
            "fi\n" % (self.counter, self.counter, refusals))
        hook.chmod(0o755)

    def _remote_head(self, branch):
        proc = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", "--verify", "-q",
             "refs/heads/" + branch], capture_output=True, text=True)
        return proc.stdout.strip()

    def test_refus_transitoire_puis_acceptation(self):
        self._hook(1)
        with _retry_sleep() as dormir, \
                mock.patch("builtins.print") as dit:
            paquet_auto.push_branch(self.work, "integration/paquet-x")
        self.assertEqual(_retry_calls(dormir), [mock.call(gitpush.RETRY_DELAY_S)])
        self.assertTrue(self._remote_head("integration/paquet-x"))
        traces = " ".join(str(call.args[0]) for call in dit.call_args_list)
        self.assertIn("commit_refs_rules", traces)
        self.assertIn("second attempt", traces)

    def test_refus_repete_reste_une_erreur(self):
        self._hook(2)
        with _retry_sleep(), \
                mock.patch("builtins.print"):
            with self.assertRaises(paquet_auto.PaquetAutoError) as raised:
                paquet_auto.push_branch(self.work, "integration/paquet-x")
        self.assertIn("commit_refs_rules", str(raised.exception))
        self.assertFalse(self._remote_head("integration/paquet-x"))

    def test_premiere_poussee_acceptee_sans_attente(self):
        with _retry_sleep() as dormir:
            paquet_auto.push_branch(self.work, "integration/paquet-x")
        self.assertEqual(_retry_calls(dormir), [])
        self.assertTrue(self._remote_head("integration/paquet-x"))


if __name__ == "__main__":
    unittest.main()
