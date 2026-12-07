# SPDX-License-Identifier: AGPL-3.0-only
"""#8546 : la projection GitHub ne consomme plus le quota REST à chaque réveil.

Le 29/11, le quota core du jeton partagé (5 000/h) a été épuisé deux fois
dans l'heure. La projection des tickets tourne toutes les 90 s
(`ameesh-role-issues`), mais son `last` vivait en mémoire : chaque passage
`--once` repartait vide et refaisait un tour complet des deux dépôts, soit
~120 pages de 100 plus les étiquettes, la visibilité et les sous-issues.

Deux témoins, sans réseau :

* la cadence (`last`, `backoff`) survit à un processus neuf : un réveil dans
  l'intervalle ne lit rien, un lot nouveau déclenche bien son projet ;
* les pages passent par le cache partagé : le second tour envoie
  `If-None-Match`, reçoit des 304 (sans quota) et les réponses sont
  attribuées à l'appelant dans `ameesh github quota`.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from ameesh import plan_github, work

from .fake_github import FakeGh
from .support import PgTestCase

REPO = "acme/web"
SETTINGS = {"projects": {"web": REPO}, "host": "atelier", "interval": 300}


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _PageGh:
    """Un faux `gh` qui pagine et rend les en-têtes de `gh api -i`."""

    QUOTA = ("X-Ratelimit-Limit: 5000", "X-Ratelimit-Remaining: 4999",
             "X-Ratelimit-Used: 1", "X-Ratelimit-Reset: 4102444800",
             "X-Ratelimit-Resource: core")

    def __init__(self, count: int = 252, pulls=(251, 252)):
        self.calls: list = []
        self.statuses: list = []
        self.rows = []
        for number in range(1, count + 1):
            row = {"number": number, "id": 1000 + number,
                   "title": "titre %d" % number, "body": "corps %d" % number,
                   "state": "open", "state_reason": None,
                   "labels": [{"name": "ameesh"}]}
            if number in pulls:
                row["pull_request"] = {"url": "https://example.invalid/pr/%d" % number}
            self.rows.append(row)

    def _body(self, path: str) -> str:
        route, _, query = path.partition("?")
        params = dict(part.split("=", 1) for part in query.split("&") if "=" in part)
        if route == "repos/" + REPO:
            return json.dumps({"full_name": REPO, "visibility": "private"})
        if route.endswith("/labels"):
            return json.dumps([{"name": "ameesh"}, {"name": "ameesh:bug"}])
        if route.endswith("/issues"):
            page = int(params.get("page") or 1)
            size = int(params.get("per_page") or 30)
            return json.dumps(self.rows[(page - 1) * size:page * size])
        raise AssertionError("unexpected path: %s" % path)

    def run(self, argv, stdin=None, timeout=None):
        self.calls.append((list(argv), timeout))
        path = next((a for a in argv if a.startswith("repos/")), "")
        body = self._body(path)
        if "-i" not in argv:
            return 0, body, ""
        etag = '"%s"' % hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]
        sent = None
        if "-H" in argv:
            index = argv.index("-H")
            name, _, value = argv[index + 1].partition(":")
            if name.strip().lower() == "if-none-match":
                sent = value.strip()
        if sent == etag:
            self.statuses.append(304)
            return 1, ("HTTP/2.0 304 Not Modified\r\n"
                       + "\r\n".join(self.QUOTA) + "\r\n\r\n"), ""
        self.statuses.append(200)
        head = ["HTTP/2.0 200 OK", *self.QUOTA, "Etag: %s" % etag]
        return 0, "\r\n".join(head) + "\r\n\r\n" + body, ""


class PageCacheTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="8546-state-")
        self.addCleanup(shutil.rmtree, self.state, True)

    def test_les_pages_revalidees_ne_coutent_pas_de_quota(self):
        clock = Clock()
        gh = _PageGh()
        reads = plan_github.SharedReads(self.state, clock=clock,
                                        caller="projection-test")
        repo = plan_github._Repo(gh, REPO, False, reads=reads)
        self.assertEqual(len(repo.issues()), 250)          # les 2 PR sont écartées
        self.assertEqual(gh.statuses, [200, 200, 200])
        # chaque passage revalide l'inventaire complet : les pages inchangées
        # répondent 304, donc ne coûtent pas de quota (la projection doit voir
        # une issue créée entre deux passages, sans attendre une TTL).
        gh.calls.clear()
        gh.statuses.clear()
        clock.advance(30)
        self.assertEqual(len(repo.issues()), 250)
        self.assertEqual(len(gh.calls), 3)
        for call, _timeout in gh.calls:
            self.assertTrue(any(arg.startswith("If-None-Match:") for arg in call))
        self.assertEqual(gh.statuses, [304, 304, 304])

    def test_les_reponses_sont_attribuees_a_l_appelant(self):
        clock = Clock()
        gh = _PageGh()
        reads = plan_github.SharedReads(self.state, clock=clock,
                                        caller="projection-test")
        plan_github._Repo(gh, REPO, False, reads=reads).issues()
        reads.flush()
        with open(os.path.join(self.state, "github", "quota.json"),
                  encoding="utf-8") as fh:
            report = json.load(fh)
        hour = str(int(clock.now // 3600))
        records = list(report["consumers"][hour].values())
        record = next(row for row in records if row["caller"] == "projection-test")
        self.assertEqual(record["requests"], 3)
        self.assertEqual(record["resource"], "core")
        self.assertGreaterEqual(record["not_modified"], 0)


    def test_sous_la_reserve_une_page_perimee_est_une_limite(self):
        """#9963 : sous la réserve, la page du cache est périmée ; elle remonte
        en limite de quota (passage reporté), jamais en panne."""
        clock = Clock()
        gh = _PageGh()
        reads = plan_github.SharedReads(self.state, clock=clock,
                                        caller="projection-test")
        repo = plan_github._Repo(gh, REPO, False, reads=reads)
        repo.issues()
        reserve_at = clock.now + 900
        reads.note(_reserve_headers(reserve_at), status=200, now=clock.now)
        gh.calls.clear()
        clock.advance(30)
        with self.assertRaises(plan_github.GithubRateLimited) as caught:
            repo.issues()
        self.assertTrue(caught.exception.reserve)
        self.assertEqual(caught.exception.reset, reserve_at)
        self.assertEqual(gh.calls, [])


def _reserve_headers(reset: float) -> dict:
    """Le quota core sous la réserve (#6649) : restant, mais < 20 %."""
    return {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "100",
            "X-RateLimit-Used": "4900", "X-RateLimit-Reset": str(int(reset)),
            "X-RateLimit-Resource": "core"}

class CadenceTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.state_dir = tempfile.mkdtemp(prefix="8546-cadence-", dir=self.tmp)
        self.cfg = dataclasses.replace(
            self.cfg, github=dict(SETTINGS), host="atelier", state_dir=self.state_dir)
        self.gh = FakeGh()
        self.gh.repo(REPO)["visibility"] = "private"

    def projector(self, now: float):
        return plan_github.Projector(self.cfg, log=lambda _line: None,
                                     gh=self.gh, clock=lambda: now)

    def test_un_processus_neuf_respecte_l_intervalle(self):
        work.add(self.db, title="Export", app="web")
        first = self.projector(1000.0).tick(self.db, now=1000.0)
        self.assertEqual([r["project"] for r in first], ["web"])
        self.gh.reset_calls()
        # 1030 < 1000 + interval : un autre processus ne relit pas GitHub
        self.assertEqual(self.projector(1030.0).tick(self.db, now=1030.0), [])
        self.assertEqual(self.gh.calls(), [])
        # un lot nouveau déclenche son projet au passage suivant
        work.add(self.db, title="Import", app="web")
        again = self.projector(1060.0).tick(self.db, now=1060.0)
        self.assertEqual([r["project"] for r in again], ["web"])
        self.assertEqual(len(self.gh.repo(REPO)["issues"]), 2)

    def test_l_attente_d_une_panne_survit_aussi(self):
        work.add(self.db, title="Export", app="web")
        self.gh.fail = lambda _argv: True
        self.projector(1000.0).tick(self.db, now=1000.0)
        self.gh.reset_calls()
        # 1030 est dans l'attente de 300 s : aucun nouvel appel, même si un
        # lot nouveau est apparu (une panne ou une limite ne se réessaie pas
        # à chaque réveil de 90 s).
        work.add(self.db, title="Import", app="web")
        self.projector(1030.0).tick(self.db, now=1030.0)
        self.assertEqual(self.gh.calls(), [])
        self.gh.fail = None
        self.projector(1300.0).tick(self.db, now=1300.0)
        self.assertEqual(len(self.gh.repo(REPO)["issues"]), 2)


    def test_la_reserve_reporte_sans_alerte(self):
        """#9963 : passes sous la réserve, cache plein : aucune panne comptée,
        donc jamais « Projection GitHub arrêtée »."""
        lines: list = []
        work.add(self.db, title="Export", app="web")
        first = plan_github.Projector(self.cfg, log=lines.append, gh=self.gh,
                                      clock=lambda: 1000.0)
        self.assertEqual([r["project"] for r in first.tick(self.db, now=1000.0)], ["web"])
        reads = plan_github.SharedReads(self.state_dir, clock=lambda: 1000.0)
        reads.note(_reserve_headers(9000.0), status=200, now=1000.0)
        work.add(self.db, title="Import", app="web")
        with mock.patch.object(plan_github.Projector, "_alert_outage") as alert:
            for now in (1400.0, 1800.0, 2200.0, 2600.0):
                plan_github.Projector(self.cfg, log=lines.append, gh=self.gh,
                                      clock=lambda now=now: now).tick(self.db, now=now)
        alert.assert_not_called()
        self.assertTrue(any("quota, pass stopped" in line for line in lines), lines)
        self.assertFalse(any("failed, retrying" in line for line in lines), lines)
        self.assertEqual(len(self.gh.repo(REPO)["issues"]), 1)

if __name__ == "__main__":
    unittest.main()
