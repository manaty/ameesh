# SPDX-License-Identifier: AGPL-3.0-only
"""#10259 — la passe ameesh-role-issues tient sous le délai de son unité.

Constat (auditeur, 10/12) : 349 timeouts en 72 h (TimeoutStartSec=10 min) et
des 503 de GitHub sur une page d'issues. Mesure du 11/12 (passe à blanc,
données réelles) : manaty/ameesh 306 s dont 120 s de CPU, ~97 s dans la
garde de publication qui renormalisait chaque titre privé pour chaque texte
(6,9 M appels de `_norm_text`) ; manaty/nexlink 113 s ; les deux à la suite.

Ce qui est prouvé ici, sans réseau : les titres privés sont normalisés une
fois par garde ; une page en 5xx est relue sur place sans reprendre la liste
à la page 1 ; un passage ne commence plus de projet une fois son budget
dépensé, et le projet laissé passe en premier au passage suivant.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import github_publication, plan_github

from .test_8546_projection_quota import REPO, Clock, _PageGh


class PrivateTitleKeysTest(unittest.TestCase):

    def setUp(self):
        state = tempfile.mkdtemp(prefix="10259-pub-")
        self.addCleanup(shutil.rmtree, state, True)
        self.index = github_publication.Index(
            env={"AMEESH_GITHUB_STATE": state}, read=lambda *_a, **_k: (1, "", ""),
            declared=())
        self.titles = [("acme/secret", 7, "Env_MyContoso"),
                       ("acme/secret", 9, "Migration du client Globex")]
        self.index._titles = self.titles

    def test_titles_are_normalised_once_per_guard(self):
        texts = ["rien à signaler %d" % i for i in range(50)]
        texts.append("voir env_mycontoso avant la migration du client globex")
        with mock.patch.object(github_publication, "_norm_text",
                               wraps=github_publication._norm_text) as norm:
            found = [self.index.findings(text) for text in texts]
        # un appel par texte, plus un par titre privé (pas un par couple)
        self.assertEqual(norm.call_count, len(texts) + len(self.titles))
        self.assertEqual(found[:-1], [[]] * 50)
        self.assertEqual(found[-1], ["acme/secret#7 (title)",
                                     "acme/secret#9 (title)"])

    def test_a_reread_title_list_is_normalised_again(self):
        self.assertEqual(self.index.findings("env_mycontoso"),
                         ["acme/secret#7 (title)"])
        self.index._titles = [("acme/autre", 3, "Projet Initech")]
        self.assertEqual(self.index.findings("env_mycontoso"), [])
        self.assertEqual(self.index.findings("le projet initech"),
                         ["acme/autre#3 (title)"])


class _FlakyPageGh(_PageGh):
    """Les pages de `fail` répondent 5xx (ou leur code) `times` fois."""

    def __init__(self, fail: dict, times: int, status: int = 503):
        super().__init__()
        self.fail, self.times, self.status = dict(fail), times, status
        self.pages: list = []

    def run(self, argv, stdin=None, timeout=None):
        path = next((a for a in argv if a.startswith("repos/")), "")
        if "/issues?" in path:
            page = int(path.rsplit("page=", 1)[1])
            self.pages.append(page)
            if self.fail.get(page, 0) < self.times and page in self.fail:
                self.fail[page] += 1
                self.calls.append((list(argv), timeout))
                head = ["HTTP/2.0 %d Service Unavailable" % self.status, *self.QUOTA]
                return 1, "\r\n".join(head) + "\r\n\r\n", ""
        return super().run(argv, stdin, timeout)


class PageRetryTest(unittest.TestCase):

    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="10259-state-")
        self.addCleanup(shutil.rmtree, self.state, True)

    def repo(self, gh):
        reads = plan_github.SharedReads(self.state, clock=Clock(),
                                        caller="projection-test")
        repo = plan_github._Repo(gh, REPO, False, reads=reads)
        self.waits: list = []
        repo.sleep = self.waits.append
        return repo

    def test_a_503_page_is_reread_without_restarting_the_list(self):
        gh = _FlakyPageGh({2: 0}, times=plan_github.ISSUES_PAGE_RETRIES)
        repo = self.repo(gh)
        self.assertEqual(len(repo.issues()), 250)
        # la page 1 n'est lue qu'une fois : la reprise part de la page 2
        self.assertEqual(gh.pages, [1, 2, 2, 2, 3])
        self.assertEqual(repo.retries, [{"page": 2, "status": 503},
                                        {"page": 2, "status": 503}])
        self.assertEqual(self.waits, [plan_github.ISSUES_RETRY_S,
                                      2 * plan_github.ISSUES_RETRY_S])

    def test_a_page_still_failing_after_its_retries_fails_the_pass(self):
        gh = _FlakyPageGh({2: 0}, times=plan_github.ISSUES_PAGE_RETRIES + 1)
        with self.assertRaises(plan_github.GithubError) as caught:
            self.repo(gh).issues()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(gh.pages, [1] + [2] * (plan_github.ISSUES_PAGE_RETRIES + 1))

    def test_a_client_error_is_not_retried(self):
        gh = _FlakyPageGh({1: 0}, times=1, status=404)
        with self.assertRaises(plan_github.GithubError):
            self.repo(gh).issues()
        self.assertEqual(gh.pages, [1])
        self.assertEqual(self.waits, [])


class PassBudgetTest(unittest.TestCase):
    """Deux projets : le premier dépense le budget, le second attend."""

    SETTINGS = {"projects": {"alpha": "acme/alpha", "beta": "acme/beta"},
                "host": "atelier", "interval": 300}

    def setUp(self):
        self.cfg = SimpleNamespace(github=dict(self.SETTINGS), host="atelier",
                                   state_dir="", forge_hosts=())
        self.logs: list = []
        self.elapsed = 0.0
        self.order: list = []
        env = mock.patch.dict(os.environ, {"AMEESH_ROLE": ""})
        env.start()
        self.addCleanup(env.stop)
        feed = SimpleNamespace(work=SimpleNamespace(issue_feed=lambda _limit: []))
        for patcher in (
                mock.patch.object(plan_github.role_run, "host_authorized",
                                  return_value=True),
                mock.patch.object(plan_github.storage, "of", return_value=feed),
                mock.patch.object(plan_github, "project_lots", self.project_lots)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def project_lots(self, db, gh, name, repo, **_kwargs):
        self.order.append(name)
        self.elapsed += self.cost.get(name, 1.0)
        return {"project": name, "repo": repo, "dry_run": False,
                "counts": {}, "refused": [], "projection_refused": [],
                "withheld": [], "human_edits": [], "errors": [], "duplicates": []}

    def projector(self):
        projector = plan_github.Projector(self.cfg, log=self.logs.append,
                                          gh=object(), clock=lambda: 0.0)
        projector.monotonic = lambda: self.elapsed
        projector._subjects = lambda _db: None
        return projector

    def test_a_spent_budget_defers_the_next_project_which_then_goes_first(self):
        self.cost = {"alpha": plan_github.PASS_START_BUDGET_S + 1, "beta": 1.0}
        projector = self.projector()
        reports = projector.tick(None, now=1000.0)
        self.assertEqual([r["project"] for r in reports], ["alpha"])
        self.assertEqual(self.order, ["alpha"])
        self.assertTrue(any("beta" in line and "deferred to the next pass" in line
                            for line in self.logs), self.logs)
        # passage suivant, un intervalle plus tard : beta, jamais projeté,
        # passe avant alpha
        self.order.clear()
        self.elapsed = 0.0
        projector.tick(None, now=1400.0)
        self.assertEqual(self.order, ["beta", "alpha"])

    def test_within_budget_every_project_runs(self):
        self.cost = {"alpha": 10.0, "beta": 10.0}
        reports = self.projector().tick(None, now=1000.0)
        self.assertEqual([r["project"] for r in reports], ["alpha", "beta"])
        self.assertFalse(any("deferred" in line for line in self.logs))


if __name__ == "__main__":
    unittest.main()
