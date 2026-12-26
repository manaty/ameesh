# SPDX-License-Identifier: AGPL-3.0-only
"""#11215 : au plancher disque projeté, l'exécuteur applique le ménage lui-même.

26/12 20:15Z, ameesh-agents-1 à 83 %, plancher projeté dans 5,9 h :
l'alerte `host_disk_soon_full` demandait `ameesh menage`, dont `--apply`
n'est ouvert à aucune session d'agent — personne ne pouvait agir. Désormais
l'exécuteur de l'hôte lance un passage dès que le plancher est projeté sous
12 h (acteur runner, un par heure au plus), le journalise (`disk_floor`), et
l'alerte dit ce qui a été fait et ce que le ménage ne retire pas."""
from __future__ import annotations

import collections
import types
import unittest
from unittest import mock

from ameesh import exploitation, resources, runner, workspaces

GIB = 1024 ** 3
HOUR = 3600.0
PATH = "/home/ameesh/development"
Usage = collections.namedtuple("Usage", "total used free")


def series(start_free: int, per_hour: int, hours: int) -> list[dict]:
    """Relevés horaires finissant une heure avant `reading`, la place libre
    baissant de `per_hour` octets par heure."""
    return [{"id": i + 1, "sampled_ts": 99 * HOUR - (hours - 1 - i) * HOUR,
             "volumes": [{"path": PATH, "paths": [PATH],
                          "disk_free_bytes": start_free - per_hour * i,
                          "disk_total_bytes": 500 * GIB}]}
            for i in range(hours)]


def reading(free: int) -> dict:
    return {"id": 99, "host": "agents-1", "sampled_ts": 100 * HOUR,
            "volumes": [{"path": PATH, "paths": [PATH], "disk_free_bytes": free,
                         "disk_total_bytes": 500 * GIB}]}


def fake_runner(**extra):
    cfg = types.SimpleNamespace(housekeeping_interval=600.0, tenant="")
    fields = dict(cfg=cfg, once=False, mediated=False, host="agents-1",
                  runner_id="r1", _host_limits=resources.thresholds(None),
                  housekeeping_once=mock.Mock(return_value={"status": "done",
                                                            "entries": []}))
    fields.update(extra)
    return types.SimpleNamespace(**fields)


class RunnerDiskFloorPassTest(unittest.TestCase):
    def setUp(self):
        self.store = mock.MagicMock()
        patches = [mock.patch.object(runner.storage, "of", return_value=self.store),
                   mock.patch("ameesh.scoped_db.ScopedDb"),
                   mock.patch.object(runner.shutil, "disk_usage",
                                     return_value=Usage(500 * GIB, 490 * GIB, 10 * GIB)),
                   mock.patch.object(runner, "log_async")]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_pass(self, fake, free, history, now=1000.0):
        self.store.hosts.disk_history.return_value = history
        return runner.Runner.disk_floor_pass(fake, object(), reading(free), now=now,
                                             background=False)

    def test_floor_in_6h_triggers_the_runner_pass(self):
        """Témoin : 8 GiB libres, 1 GiB/h perdu, plancher 2 GiB → 6 h."""
        fake = fake_runner()
        self.assertTrue(self.run_pass(fake, 8 * GIB, series(31 * GIB, GIB, 23)))
        fake.housekeeping_once.assert_called_once_with()
        self.store.housekeeping.log.assert_called_once()
        args, kwargs = self.store.housekeeping.log.call_args
        self.assertEqual(args[0], "agents-1")
        self.assertEqual(kwargs["actor"], "runner:r1")
        entry = args[1][0]
        self.assertEqual(entry["kind"], workspaces.DISK_FLOOR_KIND)
        self.assertEqual(entry["action"], "applied")
        self.assertEqual(entry["path"], PATH)
        self.assertEqual(entry["bytes"], 2 * GIB)  # 8 → 10 GiB libres
        self.assertLessEqual(entry["data"]["floor_eta_s"], 6 * HOUR + 60)
        self.assertIn("housekeeping applied by the runner", entry["detail"])

    def test_floor_beyond_12h_waits_for_the_periodic_pass(self):
        fake = fake_runner()
        # 20 GiB libres, 1 GiB/h : plancher dans 18 h (alerte, pas de passage)
        self.assertFalse(self.run_pass(fake, 20 * GIB, series(43 * GIB, GIB, 23)))
        fake.housekeeping_once.assert_not_called()

    def test_one_pass_per_hour_and_one_reading_per_5_min(self):
        fake = fake_runner()
        history = series(31 * GIB, GIB, 23)
        self.assertTrue(self.run_pass(fake, 8 * GIB, history, now=1000.0))
        self.assertFalse(self.run_pass(fake, 8 * GIB, history, now=1000.0 + 0.5 * HOUR))
        self.assertTrue(self.run_pass(fake, 8 * GIB, history, now=1000.0 + HOUR + 1))
        self.assertEqual(fake.housekeeping_once.call_count, 2)
        # au repos, le plancher n'est relu qu'une fois par DISK_FLOOR_CHECK_S
        calm = fake_runner()
        self.store.hosts.disk_history.reset_mock()
        self.run_pass(calm, 20 * GIB, series(43 * GIB, GIB, 23), now=1000.0)
        self.run_pass(calm, 20 * GIB, series(43 * GIB, GIB, 23), now=1100.0)
        self.assertEqual(self.store.hosts.disk_history.call_count, 1)

    def test_a_pass_already_running_journals_nothing(self):
        fake = fake_runner(housekeeping_once=mock.Mock(return_value=None))
        self.assertTrue(self.run_pass(fake, 8 * GIB, series(31 * GIB, GIB, 23)))
        self.store.housekeeping.log.assert_not_called()

    def test_no_pass_without_periodic_housekeeping(self):
        for fake in (fake_runner(once=True), fake_runner(mediated=True),
                     fake_runner(cfg=types.SimpleNamespace(housekeeping_interval=0,
                                                           tenant=""))):
            self.assertFalse(self.run_pass(fake, 8 * GIB, series(31 * GIB, GIB, 23)))
            fake.housekeeping_once.assert_not_called()


class AlertFollowupTest(unittest.TestCase):
    def alert(self, journal, kept):
        store = mock.MagicMock()
        store.housekeeping.recent.return_value = journal
        store.housekeeping.worktrees.return_value = kept
        store.hosts.disk_history.return_value = series(31 * GIB, GIB, 23)
        with mock.patch.object(exploitation.storage, "of", return_value=store), \
                mock.patch.object(exploitation, "_worktrees_blocked", return_value=None), \
                mock.patch.object(exploitation, "_host_pass_blocked", return_value=None):
            return exploitation._disk_soon_full_alert(
                object(), reading(8 * GIB), resources.thresholds(None))

    def test_the_alert_names_the_runner_pass_and_what_remains(self):
        import time
        alert = self.alert(
            [{"at_ts": time.time() - 600, "bytes": 3 * GIB, "kind": "disk_floor"}],
            [{"detail": "/w/l1 — kept — 2 unpushed commit(s)"},
             {"detail": "/w/l2 — kept — 1 unpushed commit(s)"}])
        detail = alert["detail"]
        self.assertTrue(alert["critical"])
        self.assertIn("runner applies housekeeping by itself", detail)
        self.assertIn("last automatic pass 10 min ago: 3.0 GiB freed", detail)
        self.assertIn("cannot remove 2 kept worktree(s)", detail)
        self.assertNotIn("--apply", detail)

    def test_without_journal_nor_kept_worktree(self):
        detail = self.alert([], [])["detail"]
        self.assertIn("runner applies housekeeping by itself", detail)
        self.assertNotIn("last automatic pass", detail)
        self.assertNotIn("kept worktree", detail)
        self.assertIn("free some space on the listed volumes by hand", detail)
        self.assertNotIn("--apply", detail)


if __name__ == "__main__":
    unittest.main()
