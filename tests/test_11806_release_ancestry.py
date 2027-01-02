# SPDX-License-Identifier: AGPL-3.0-only
"""#11806 : la production doit être ancêtre de la tête de release avant le go.

Un test où `main` avance après la coupe : la demande prod-request prépare la
tête fusionnée (arbre inchangé) ou refuse avant toute demande de go, le dépôt
d'un prod-go pour une tête qui ne contient pas la production est refusé, et la
preuve signée couvre une nouvelle tête d'arbre identique (comparaison d'arbres,
comme release-pr-proof)."""
from __future__ import annotations

import pathlib
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from ameesh import prod_go, prod_request as pr, release_cutoff as rc
from ameesh.modules.nexlink import release as nx
from . import test_11406_prod_request as base

SHA_A = "a" * 40
OPTIONS = [{"key": "a", "label": "Go complet"}, {"key": "b", "label": "Pas de prod"}]


def _git(cwd, *args):
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                          text=True, timeout=30)
    if proc.returncode:
        raise AssertionError((args, proc.stderr, proc.stdout))
    return proc.stdout.strip()


class Repo:
    """Un dépôt de travail et son origin nu ; la production avance à part."""

    def __init__(self, root: pathlib.Path, *, same_tree: bool):
        self.root = root
        self.remote = root / "origin.git"
        self.repo = root / "work"
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        _git(self.repo, "config", "user.email", "t@example.invalid")
        _git(self.repo, "config", "user.name", "t")
        _git(self.repo, "remote", "add", "origin", str(self.remote))
        (self.repo / "base.txt").write_text("base\n")
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-qm", "base")
        self.c0 = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "branch", "-M", "main")
        _git(self.repo, "push", "-q", "origin", "main")
        # La coupe : release/11fx et son tag sur le même commit.
        _git(self.repo, "checkout", "-qb", "release/11fx")
        (self.repo / "feature.txt").write_text("feature\n")
        _git(self.repo, "add", "feature.txt")
        _git(self.repo, "commit", "-qm", "cut 11fx")
        self.cut = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "tag", "release-11fx", self.cut)
        _git(self.repo, "push", "-q", "origin", "release/11fx", "release-11fx")
        # Main avance après la coupe : même arbre (cas 11gi) ou contenu neuf.
        _git(self.repo, "checkout", "-q", "main")
        if same_tree:
            tree = _git(self.repo, "rev-parse", self.cut + "^{tree}")
            self.main = _git(self.repo, "commit-tree", tree, "-p", self.c0,
                             "-m", "merge pinned main")
        else:
            (self.repo / "hotfix.txt").write_text("hotfix\n")
            _git(self.repo, "add", "hotfix.txt")
            _git(self.repo, "commit", "-qm", "hotfix after cut")
            self.main = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "reset", "--hard", self.main)
        _git(self.repo, "push", "-q", "origin", "main")
        _git(self.repo, "fetch", "-q", "origin",
             "+refs/heads/main:refs/remotes/origin/main", "--tags")


class Witness(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.now = base.manila(29, 17, 1)
        self.cfg = SimpleNamespace(release={"projects": {"nexlink": {
            "repo": str(self.tmp), "remote": "origin", "report": "orch"}}})
        self.document = SimpleNamespace(
            prod_request=lambda project: base.SETTING,
            production_branch=lambda project: "main",
            prod_go_max_hours=24)

    def _question(self, sha):
        until = datetime.fromtimestamp(self.now + 3600, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        return ("Production nexlink\nprod-go/1 project=nexlink sha=%s "
                "version=release-11fx deploy=a migrations=a merge=a until=%s\n"
                "rollback=api:rev" % (sha, until))

    def _run_project(self, repo):
        db = base.FakeDb()
        state = {"asked": [], "recorded": [], "closed": []}
        release = SimpleNamespace(name="nexlink", repo=str(repo.repo),
                                  remote="origin", model="nexlink",
                                  report="orchestrateur", staging_handoff="bureau")
        candidate = pr.Candidate(
            "11fx", repo.cut, lot=10, key=(11, "fx"),
            proof={"version": "11fx", "sha": repo.cut, "lot": 10,
                   "attested_ts": self.now - 60, "event": 7, "actor": "bureau",
                   "runs": {}, "migrations": []})

        def ask(cfg, tx, **kwargs):
            state["asked"].append(kwargs)
            return {"id": 901}

        def record(tx, project, plan, **data):
            state["recorded"].append((plan, data))

        patches = [
            mock.patch.object(pr, "closed_days", lambda *a: ()),
            mock.patch.object(pr, "pending_requests", lambda *a: ()),
            mock.patch.object(pr, "open_incident", lambda *a: None),
            mock.patch.object(pr, "candidates", lambda *a: (candidate,)),
            mock.patch.object(pr, "negative_tests", lambda *a: {}),
            mock.patch.object(pr, "go_lot", lambda *a: 42),
            mock.patch.object(pr, "close_replaced", lambda *a, **k: []),
            mock.patch.object(pr, "served_revisions", lambda db, lot: base.ROLLBACK),
            mock.patch.object(pr, "change_lines", lambda *a, **k: (["- #1"], 1)),
            mock.patch.object(pr, "migration_lines", lambda *a: []),
            mock.patch.object(pr, "asked_on", lambda *a: None),
            mock.patch.object(pr, "record", record),
            mock.patch("ameesh.work.existing_by_unique_ref", lambda *a: None),
            mock.patch("ameesh.work.events_noted", lambda *a: []),
            mock.patch("ameesh.mail.send", lambda *a, **k: None),
            mock.patch("ameesh.decisions.ask", ask),
            mock.patch("ameesh.decisions.withdraw", lambda *a, **k: None),
            mock.patch.object(prod_go, "max_hours", lambda cfg: 24),
        ]
        with mock.patch("ameesh.mechanics.configured", return_value=self.document):
            for patch in patches:
                patch.start()
            try:
                result = pr.run_project(self.cfg, db, release, base.Doc(), now=self.now,
                                        provider=nx)
            finally:
                for patch in reversed(patches):
                    patch.stop()
        return result, state

    def test_main_advances_after_cut_and_prod_request_prepares_merged_head(self):
        repo = Repo(self.tmp, same_tree=True)
        result, state = self._run_project(repo)
        self.assertEqual(result["action"], "ask", result)
        self.assertEqual(len(state["asked"]), 1)
        question = state["asked"][0]["question"]
        rule = prod_go.parse(question, [{"key": "a"}, {"key": "b"}])
        merged = rule["sha"]
        self.assertNotEqual(merged, repo.cut)
        # la tête du go contient la production et garde l'arbre attesté
        self.assertTrue(rc.is_ancestor(str(repo.repo), repo.main, merged))
        self.assertTrue(rc.same_tree(str(repo.repo), repo.cut, merged))
        self.assertEqual(
            _git(repo.remote, "rev-parse", "refs/heads/release/11fx"), merged)

    def test_main_advances_with_new_content_and_prod_request_refuses_before_asking(self):
        repo = Repo(self.tmp, same_tree=False)
        result, state = self._run_project(repo)
        self.assertEqual(result["action"], "skip", result)
        self.assertTrue(result.get("refused"))
        self.assertEqual(state["asked"], [])
        self.assertEqual(state["recorded"][0][0].reason, pr.PRODUCTION_ANCESTRY)
        # aucune tête fusionnée n'a été publiée sur la branche de release
        self.assertEqual(
            _git(repo.remote, "rev-parse", "refs/heads/release/11fx"), repo.cut)

    def test_deposit_refuses_head_without_production_and_accepts_merged_head(self):
        repo = Repo(self.tmp, same_tree=True)
        cfg = SimpleNamespace(release={"projects": {"nexlink": {
            "repo": str(repo.repo), "remote": "origin"}}})
        # after the fetch, origin/main is the advanced main commit
        with mock.patch("ameesh.mechanics.configured", return_value=self.document):
            with self.assertRaisesRegex(prod_go.ProdGoError, "not an ancestor"):
                prod_go.validate_request(
                    cfg, self._question(repo.cut), OPTIONS, "nexlink", now=self.now)
        merged = nx.pin_production_head(
            SimpleNamespace(repo=str(repo.repo), remote="origin"),
            "11fx", repo.cut, "main", repo.main)
        with mock.patch("ameesh.mechanics.configured", return_value=self.document):
            rule = prod_go.validate_request(
                cfg, self._question(merged), OPTIONS, "nexlink", now=self.now)
        self.assertEqual(rule["sha"], merged)

    def test_signed_prod_go_covers_tree_equal_new_head(self):
        repo = Repo(self.tmp, same_tree=True)
        merged = nx.pin_production_head(
            SimpleNamespace(repo=str(repo.repo), remote="origin"),
            "11fx", repo.cut, "main", repo.main)
        proof = {"decision": {
            "question": self._question(repo.cut), "options": OPTIONS,
            "answer": {"option": "a"}, "project": "nexlink"}}
        cfg = SimpleNamespace(release={"projects": {"nexlink": {
            "repo": str(repo.repo), "remote": "origin"}}})
        with mock.patch.object(prod_go, "export_proof", return_value=proof), \
                mock.patch("ameesh.mechanics.configured", return_value=self.document):
            # operations start only on a head containing production: the old
            # release head (migrations gate before the pinned merge) is refused
            with self.assertRaisesRegex(prod_go.ProdGoError, "not an ancestor"):
                prod_go.authorize(cfg, None, 1, project="nexlink", sha=repo.cut,
                                  operation="migrate")
            prod_go.authorize(cfg, None, 1, project="nexlink", sha=merged,
                              operation="release")
            other = _git(repo.repo, "commit-tree",
                         _git(repo.repo, "rev-parse", repo.c0 + "^{tree}"),
                         "-p", merged, "-m", "other content")
            with self.assertRaisesRegex(prod_go.ProdGoError, "tree differs"):
                prod_go.authorize(cfg, None, 1, project="nexlink", sha=other,
                                  operation="release")


if __name__ == "__main__":
    unittest.main()
