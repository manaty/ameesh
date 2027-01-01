"""#11683: a decision citing a migration is readable on the project's target
from a host that declares its clone in `release.projects` or
`packet_watch.projects`, or through the GitHub API when no local clone holds
the target. A truly unreadable target still refuses, with the setting and host
named in the error."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import types
import unittest
from unittest import mock

from ameesh import migration_signature as ms, plan_github, staging_migrations as sm

from .test_11409_migration_signature import _Repo, PATH, POLICY

QUESTION = "Appliquer supabase/migrations/901_drop_legacy.sql ?"
ITEM = {"id": 1, "app": "nexlink", "issue_ref": "manaty/nexlink#5572"}


def _config(repo: str, *, source: str = "release", target: str = "develop"):
    block = {"projects": {"nexlink": {
        "repo": repo, "github": "manaty/nexlink", "target": target}}}
    data = {"host": "bureau-goal", "state_dir": tempfile.mkdtemp(),
            "radar": {}, "release": {}, "packet_watch": {}, "github": {}}
    data[source] = block
    return types.SimpleNamespace(**data)


def _contents(policy):
    raw = json.dumps(policy).encode("utf-8")
    return {"type": "file", "encoding": "base64",
            "content": base64.b64encode(raw).decode("ascii")}


class LocalDeclaredCloneTest(unittest.TestCase):
    def setUp(self):
        self.repo = _Repo(self)
        self.repo.put(sm.POLICY_PATH, json.dumps(POLICY))
        self.repo.commit("main asks the signature")
        self.repo.git("checkout", "-q", "-b", "develop")
        self.repo.put(sm.POLICY_PATH, json.dumps({"schema": "ameesh-staging-migrations/1"}))
        self.repo.put(PATH, "CREATE TABLE public.fresh (id int);\n")
        self.develop = self.repo.commit("develop does not ask it")

    def test_release_clone_read_on_its_declared_target(self):
        cfg = _config(str(self.repo.path))
        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""):
            self.assertIsNone(ms.ask_for_lot(cfg, None, ITEM, QUESTION, ()))
        self.assertEqual(
            ms._target_repository(cfg, "nexlink", ITEM),
            (str(self.repo.path), self.develop))

    def test_packet_watch_clone_is_read(self):
        cfg = _config(str(self.repo.path), source="packet_watch")
        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""):
            self.assertIsNone(ms.ask_for_lot(cfg, None, ITEM, QUESTION, ()))

    def test_lot_repository_finds_release_clone_holding_frozen_sha(self):
        cfg = _config(str(self.repo.path))
        self.assertEqual(ms.lot_repository(cfg, "nexlink", self.develop),
                         str(self.repo.path))

    def test_enabled_rule_still_requires_freeze(self):
        repo = _Repo(self)
        repo.put(sm.POLICY_PATH, json.dumps(POLICY))
        repo.put(PATH, "CREATE TABLE public.fresh (id int);\n")
        repo.commit("base")
        repo.git("checkout", "-q", "-b", "develop")
        repo.put(PATH, "CREATE TABLE public.other (id int);\n")
        repo.commit("develop")
        cfg = _config(str(repo.path))
        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""):
            with self.assertRaises(ms.SignatureError) as caught:
                ms.ask_for_lot(cfg, None, ITEM, QUESTION, ())
        self.assertIn("not frozen", str(caught.exception))


class GitHubTargetFallbackTest(unittest.TestCase):
    def setUp(self):
        self.sha = "1" * 40
        self.cfg = _config(os.path.join(tempfile.mkdtemp(), "missing-clone"))

    def test_no_local_clone_reads_disabled_rule_via_api(self):
        def read(cfg, path):
            if path == "/repos/manaty/nexlink/commits/develop":
                return {"sha": self.sha}
            if path.startswith("/repos/manaty/nexlink/contents/.ameesh/staging-migrations.json?ref="):
                self.assertIn("ref=" + self.sha, path)
                return _contents({"schema": "ameesh-staging-migrations/1"})
            raise AssertionError("unexpected GitHub read: %s" % path)

        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""), \
                mock.patch("ameesh.github_cli.read_path", side_effect=read):
            self.assertIsNone(ms.ask_for_lot(self.cfg, None, ITEM, QUESTION, ()))

    def test_absent_policy_file_is_a_disabled_rule(self):
        def read(cfg, path):
            if "/commits/" in path:
                return {"sha": self.sha}
            raise plan_github.GithubError("GitHub %s: HTTP 404" % path, status=404)

        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""), \
                mock.patch("ameesh.github_cli.read_path", side_effect=read):
            self.assertIsNone(ms.ask_for_lot(self.cfg, None, ITEM, QUESTION, ()))

    def test_api_reads_enabled_rule_and_requires_freeze(self):
        def read(cfg, path):
            if "/commits/" in path:
                return {"sha": self.sha}
            return _contents(POLICY)

        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""), \
                mock.patch("ameesh.github_cli.read_path", side_effect=read):
            with self.assertRaises(ms.SignatureError) as caught:
                ms.ask_for_lot(self.cfg, None, ITEM, QUESTION, ())
        self.assertIn("not frozen", str(caught.exception))

    def test_unreadable_target_refuses_with_setting_and_host(self):
        with mock.patch("ameesh.freeze_gate.frozen_head", return_value=""), \
                mock.patch("ameesh.github_cli.read_path",
                           side_effect=RuntimeError("network down")):
            with self.assertRaises(ms.SignatureError) as caught:
                ms.ask_for_lot(self.cfg, None, ITEM, QUESTION, ())
        message = str(caught.exception)
        self.assertIn("bureau-goal", message)
        self.assertIn("release.projects.nexlink.repo", message)
        self.assertIn("packet_watch.projects.nexlink.repo", message)
        self.assertIn("radar.projects.nexlink.repo", message)
        self.assertIn("network down", message)


if __name__ == "__main__":
    unittest.main()
