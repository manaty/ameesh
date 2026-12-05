# SPDX-License-Identifier: AGPL-3.0-only
"""#9819 — le veilleur CI suit les dépôts compagnons.

Cas réel #9808 : la tête gelée vivait dans `manaty/manaty-its` (dépôt
compagnon déclaré `land: off`, `packets: false`), mais `Watcher.repos` ne
lisait que `github.projects`. Aucune ligne `ci_runs`, aucun verdict : l'auteur
n'a jamais été réveillé à la fin de la CI verte. Le relevé ajoute désormais les
compagnons déclarés (`radar.projects.<p>.packets = false`) et ceux que des lots
ouverts gèlent (`ameesh-freeze-repo`, #6735), sans jamais prendre un fork, un
canon ou le dépôt du projet pour un compagnon.
"""
from __future__ import annotations

import dataclasses
import unittest
from unittest import mock

from ameesh import ci, freeze_gate, storage, work

from .support import PgTestCase

REPO = "manaty/manaty-its"
SHA = "a" * 40
NOW = "2026-12-05T00:00:00Z"


def github(**extra):
    return {"projects": {"ameesh": "manaty/ameesh",
                         "nexlink": {"repo": "manaty/nexlink", "base": ["develop"]}},
            "host": "ameesh-agents-2", **extra}


def radar(**projects):
    base = {"ameesh": {"repo": "/home/ameesh/work/ameesh-packets",
                       "github": "manaty/ameesh", "target": "main"}}
    base.update(projects)
    return {"projects": base}


def fixtures(cfg):
    """La config d'un banc sur un `Config` réel : l'hôte désigné par
    `github.host` est celui du processus. `Watcher.repos()` rend [] quand les
    deux diffèrent (`role_run.host_authorized`) : figée à `ameesh-agents-2`,
    la fixture faisait rougir ces tests sur l'hôte du composeur (#9819,
    paquet h-20261205-03)."""
    return dataclasses.replace(cfg, github=github(host=cfg.host), radar=radar())


def _empty_cfg(**extra):
    import types
    fields = dict(host="ameesh-agents-2", canon=None, canon_ref="",
                  canon_untrusted=False, extra_canons=(), packet_watch={},
                  release={}, state_dir=None, github=github(), radar=radar())
    fields.update(extra)
    return types.SimpleNamespace(**fields)


class DeclaredCompanionTest(unittest.TestCase):
    """Un compagnon déclaré hors paquet est un dépôt du relevé (#9819)."""

    def test_a_packets_false_project_is_watched(self):
        cfg = _empty_cfg(radar=radar(its={
            "repo": "/srv/manaty-its", "github": REPO, "target": "main",
            "land": "off", "packets": False}))
        self.assertEqual(ci.Watcher(cfg).repos(),
                         ["manaty/ameesh", REPO, "manaty/nexlink"])

    def test_a_packet_carrier_is_not_added_twice(self):
        cfg = _empty_cfg(radar=radar(its={
            "repo": "/srv/manaty-its", "github": "manaty/nexlink",
            "target": "develop", "land": "off", "packets": False}))
        self.assertEqual(ci.Watcher(cfg).repos(), ["manaty/ameesh", "manaty/nexlink"])


class TickTest(unittest.TestCase):
    """Le passage complet suit le compagnon, pas seulement `repos()`."""

    def test_tick_watches_configured_and_companion_repositories(self):
        watcher = ci.Watcher(_empty_cfg(), api=object())
        watcher.repos = lambda: ["manaty/ameesh"]
        watcher.companion_repos = lambda db: [REPO]
        watcher._disk_refusal_messages = lambda *a: []
        watcher.watch = mock.Mock(return_value=[])
        store = mock.Mock()
        with mock.patch.object(ci.storage, "of", return_value=store), \
                mock.patch("ameesh.plan_github.flush_reads"):
            watcher.tick(object())
        self.assertEqual([call.args[1] for call in watcher.watch.mock_calls],
                         ["manaty/ameesh", REPO])


class UnwatchedRepoRefusalTest(unittest.TestCase):
    """#9819 (à défaut) : un gel dans un dépôt que le veilleur ne suit pas est
    refusé nommément, au lieu de perdre la fin de CI."""

    ITEM = {"id": 9819, "app": "nexlink", "branch": "agent/x"}

    def refusal(self, slug, item=None):
        db = mock.Mock()
        db.cfg = _empty_cfg()
        return freeze_gate._unwatched_repo_refusal(db, item or self.ITEM, slug)

    def test_the_project_repository_is_watched(self):
        self.assertEqual(self.refusal("manaty/nexlink"), "")

    def test_a_companion_repository_is_watched(self):
        self.assertEqual(self.refusal(REPO), "")

    def test_a_declared_companion_is_watched(self):
        db = mock.Mock()
        db.cfg = _empty_cfg(radar=radar(its={
            "repo": "/srv/manaty-its", "github": REPO, "target": "main",
            "land": "off", "packets": False}))
        self.assertEqual(
            freeze_gate._unwatched_repo_refusal(db, self.ITEM, REPO), "")

    def test_a_fork_of_the_project_repository_is_refused_by_name(self):
        text = self.refusal("someone/nexlink")
        self.assertIn("ci-repo-not-watched", text)
        self.assertIn("someone/nexlink", text)
        self.assertIn("manaty/nexlink", text)

    def test_a_lot_without_a_declared_project_is_not_refused(self):
        self.assertEqual(self.refusal("intruder/elsewhere", dict(self.ITEM, app="")), "")


class CompanionLotTest(PgTestCase):
    """Le dépôt d'une tête gelée est lu sur la marque du gel, pas deviné."""

    def setUp(self):
        super().setUp()
        self.cfg = fixtures(self.cfg)
        self.register("deepseek2", "deepseek", cwd=self.tmp)
        item = work.add(self.db, title="manaty-its sigterm", app="nexlink",
                        assignee="deepseek2", branch="agent/deepseek2-9808-sigterm",
                        branch_target="main")
        self.lot = int(item["id"])
        work.move(self.db, self.lot, "build", actor="deepseek2")
        work.move(self.db, self.lot, "qa", actor="deepseek2")
        self.db.execute("UPDATE work_items SET branch = %s, branch_target = 'main'"
                        " WHERE id = %s",
                        ("agent/deepseek2-9808-sigterm", self.lot))

    def freeze(self, repo=REPO, note=None):
        storage.of(self.db).work.add_milestone(
            self.lot, "frozen", sha=SHA, actor="deepseek2", verdict=None,
            note=note if note is not None else "ameesh-freeze-repo: %s" % repo,
            proof=None)

    def test_a_frozen_companion_is_watched(self):
        self.freeze()
        watcher = ci.Watcher(self.cfg)
        self.assertEqual(watcher.companion_repos(self.db), [REPO])
        self.assertEqual(watcher.watched_repos(self.db),
                         ["manaty/ameesh", REPO, "manaty/nexlink"])

    def test_the_project_repository_is_never_a_companion(self):
        self.freeze("manaty/nexlink")
        self.assertEqual(ci.Watcher(self.cfg).companion_repos(self.db), [])

    def test_a_fork_of_the_project_is_not_a_companion(self):
        self.freeze("someone/nexlink")
        self.assertEqual(ci.Watcher(self.cfg).companion_repos(self.db), [])


class CompanionRunTest(PgTestCase):
    """Une exécution terminée sur la branche du lot rend une ligne et un
    courrier à l'assigné, même quand sa tête vit dans le compagnon."""

    def setUp(self):
        super().setUp()
        self.cfg = fixtures(self.cfg)
        self.register("deepseek2", "deepseek", cwd=self.tmp)
        # #9819 (revue cx2) : la page bornée perdait un lot gelé au-delà de
        # 500. Le lot du cas réel est créé après ces 500 lots ouverts.
        self.db.execute(
            "INSERT INTO work_items (type, app, title, state, assignee, branch)"
            " SELECT 'bug', 'nexlink', 'filler ' || i, 'qa', 'deepseek2',"
            "        'agent/filler-' || i"
            "   FROM generate_series(1, 500) AS i")
        item = work.add(self.db, title="manaty-its sigterm", app="nexlink",
                        assignee="deepseek2", branch="agent/deepseek2-9808-sigterm",
                        branch_target="main")
        self.lot = int(item["id"])
        # La page `open_for_sweep(500)` trie par identifiant : le lot du cas
        # réel doit être précédé de 500 lots ouverts, pas seulement numéroté
        # au-delà de 500 par la séquence du banc.
        older = self.db.query(
            "SELECT count(*) AS n FROM work_items"
            " WHERE id < %s AND (branch IS NOT NULL OR assignee IS NOT NULL)",
            (self.lot,))[0]["n"]
        self.assertGreaterEqual(int(older), 500)
        work.move(self.db, self.lot, "build", actor="deepseek2")
        work.move(self.db, self.lot, "qa", actor="deepseek2")
        self.db.execute("UPDATE work_items SET branch = %s, branch_target = 'main'"
                        " WHERE id = %s",
                        ("agent/deepseek2-9808-sigterm", self.lot))
        storage.of(self.db).work.add_milestone(
            self.lot, "frozen", sha=SHA, actor="deepseek2", verdict=None,
            note="ameesh-freeze-repo: %s" % REPO, proof=None)
        self.completed = False
        self.run_id = 47446814714

    def api(self, path):
        if path.endswith("/actions/runs/%d" % self.run_id):
            return {"id": self.run_id, "status": "completed" if self.completed
                    else "in_progress", "conclusion": "success" if self.completed else None,
                    "head_branch": "agent/deepseek2-9808-sigterm", "head_sha": SHA,
                    "path": ".github/workflows/tests.yml", "run_attempt": 1,
                    "event": "pull_request", "created_at": NOW,
                    "html_url": "https://github.com/%s/actions/runs/%d" % (REPO, self.run_id)}
        if "check-runs" in path:
            return {"total_count": 0, "check_runs": []}
        return {}

    def listed(self, repo, status):
        return [] if self.completed or status != "in_progress" else [self.api(
            "repos/%s/actions/runs/%d" % (repo, self.run_id))]

    def watcher(self):
        watcher = ci.Watcher(self.cfg, api=self.api)
        watcher.log = lambda text: None
        watcher._listed = self.listed
        watcher.followed_workflows = lambda repo: {"tests.yml"}
        watcher._unblock = lambda *a: []
        watcher._catch_up = lambda *a: []
        watcher._refresh_bases = lambda *a: None
        return watcher

    def test_a_green_companion_run_wakes_the_assignee(self):
        watcher = self.watcher()
        self.assertIn(REPO, watcher.watched_repos(self.db))
        watcher._watch(self.db, REPO)
        row = self.db.query(
            "SELECT repo, status, work_item_id FROM ci_runs"
            " WHERE repo = %s AND run_id = %s", (REPO, self.run_id))[0]
        self.assertEqual((row["status"], int(row["work_item_id"])), ("running", self.lot))
        self.completed = True
        watcher._watch(self.db, REPO)
        row = self.db.query(
            "SELECT repo, status, work_item_id FROM ci_runs"
            " WHERE repo = %s AND run_id = %s", (REPO, self.run_id))[0]
        self.assertEqual((row["repo"], row["status"], int(row["work_item_id"])),
                         (REPO, "success", self.lot))
        messages = self.db.query(
            "SELECT recipient, body FROM agent_mailbox WHERE work_item_id = %s"
            " ORDER BY id", (str(self.lot),))
        self.assertTrue(messages, "no verdict mail")
        self.assertEqual(messages[-1]["recipient"], "deepseek2")
        self.assertIn("green", messages[-1]["body"])


if __name__ == "__main__":
    unittest.main()
