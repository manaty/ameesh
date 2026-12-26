# SPDX-License-Identifier: AGPL-3.0-only
"""#3396 : un processus illisible n'est plus « a process is working in it ».

Le doute nomme les processus et la clé du canon dans le plan, le relevé de
l'hôte le porte (`worktrees_blocked`) et, passé six heures sur des worktrees
de lots finis, l'alerte `housekeeping_blocked` le dit ; `host_disk_soon_full`
le cite. Un détenteur CONSTATÉ reste distinct, et le fail-closed ne change
pas.
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from ameesh import exploitation, housekeeping as hk, platform, registry, resources, storage, work
from ameesh.platform import process
from ameesh.platform.process import HoldersUnreadable

from .support import PgTestCase
from .test_2022_disk_early_warning import reading
from .test_l73_housekeeping import _Cfg, _age_tree, _git, _repo

GIB = 1024 ** 3
HOUR = 3600.0
SECRET = "s3cr3t-3403"
DOUBT = ("holders unreadable: 23223 gpg-agent; "
         "policy.housekeeping.unreadable_ok if it is a daemon")


class HoldersDetailTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.wt = os.path.join(self.sandbox.name, "wt")
        os.makedirs(self.wt)

    def test_doubt_names_the_processes_and_the_canon_key(self):
        doubt = HoldersUnreadable(["23223 gpg-agent"])
        with mock.patch.object(platform, "holders", side_effect=doubt):
            held, detail = hk.worktree_holders(self.wt)
            self.assertTrue(hk.worktree_in_use(self.wt))       # fail-closed
        self.assertTrue(held)
        self.assertEqual(detail, DOUBT)

    def test_a_doubt_without_a_name_keeps_its_reason(self):
        mute = platform.NotAvailable("file holders", "neither psutil nor /proc",
                                     "macos")
        with mock.patch.object(platform, "holders", side_effect=mute):
            held, detail = hk.worktree_holders(self.wt)
        self.assertTrue(held)
        self.assertEqual(detail, "holders unreadable (neither psutil nor /proc)")

    def test_an_observed_holder_is_not_a_doubt(self):
        found = [{"pid": 42, "why": "working directory", "cmd": "sleep 30"}]
        with mock.patch.object(platform, "holders", return_value=found):
            held, detail = hk.worktree_holders(self.wt)
            self.assertTrue(hk.worktree_in_use(self.wt))
        self.assertTrue(held)
        self.assertEqual(detail, "processes inside (42 sleep)")

    def test_the_detail_never_carries_the_argv(self):
        """#3403 : pid et base d'argv[0] ; ni identifiant de session ni secret
        passé en argument dans le détail qui part au journal partagé."""
        argv = ["/usr/bin/psql", "postgresql://u:" + SECRET + "@db/x",
                "--resume", "sess-" + SECRET]
        found = [process._verdict(42, "working directory", argv, None, ())]
        with mock.patch.object(platform, "holders", return_value=found):
            held, detail = hk.worktree_holders(self.wt)
        self.assertTrue(held)
        self.assertEqual(detail, "processes inside (42 psql)")
        self.assertNotIn(SECRET, detail)


class HousekeepingBlockedTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM " + table)
        sandbox = tempfile.TemporaryDirectory(dir=self.tmp)
        self.addCleanup(sandbox.cleanup)
        self.root = sandbox.name
        system_tmp = os.path.join(self.root, "system-tmp")
        os.mkdir(system_tmp)
        patch = mock.patch.dict(os.environ, AMEESH_SYSTEM_TMP=system_tmp)
        patch.start()
        self.addCleanup(patch.stop)
        self.store = storage.of(self.db).housekeeping
        self.cfgl = _Cfg(self.state)
        self.main = _repo(self.root)
        registry.upsert(self.db, "dev1", harness="codex", host="pc")
        self.policy = hk.Policy(worktree_roots=(self.root,), artifacts=(), deps=False)

    def _ended_worktree(self):
        """A tracked worktree whose lot is closed (ended) and idle for days."""
        lot = work.add(self.db, title="ended", assignee="dev1", app="ameesh")["id"]
        path = os.path.join(self.root, "wt")
        branch = "lot/%s-x" % lot
        _git("worktree", "add", "-q", path, "-b", branch, cwd=self.main)
        work.close(self.db, lot, abandoned=True)
        self.store.register_worktree(host="pc", path=path, repo=hk.common_dir(self.main),
                                     agent="dev1", lot=str(lot), turn_id="t" * 32,
                                     branch=branch, head="")
        self.db.execute("UPDATE managed_worktrees SET created_at = now() - interval '3 days'"
                        " WHERE path = %s", (path,))
        _age_tree(path, 3 * 86400)
        return path

    def _pass(self, now):
        return hk.run_pass(self.cfgl, self.db, self.policy, host="pc", actor="test",
                           now=now, artifact_scan=False)

    def _alerts(self, kind="housekeeping_blocked"):
        return [alert for alert in exploitation._housekeeping_alerts([], self.db, readings=[])
                if alert["type"] == kind]

    def _measure(self, blocked):
        self.store.log("pc", [{"kind": "mesure", "action": "measured",
                               "path": os.path.join(self.root, "tmp"), "bytes": 0,
                               "detail": "housekeeping summary",
                               "data": {"worktrees_blocked": blocked}}], actor="test")

    def test_the_plan_names_the_doubt_and_the_measure_records_it(self):
        path = self._ended_worktree()
        # #8048 : le `now` du passage est capturé une fois ; une seconde lecture
        # d'horloge mesurait la durée du passage (rouge en CI chargée).
        now = time.time() - HOUR
        with mock.patch.object(hk, "worktree_holders", return_value=(True, DOUBT)):
            report = self._pass(now)
        plan = next(row for row in report["plan"] if row["path"] == path)
        self.assertEqual(plan["action"], "attend")
        self.assertIn("lot #", plan["detail"])
        self.assertIn(DOUBT, plan["detail"])
        blocked = report["measure"]["worktrees_blocked"]
        self.assertEqual(blocked["count"], 1)
        self.assertEqual(blocked["detail"], DOUBT)
        self.assertEqual(blocked["since"], now)
        self.assertTrue(os.path.isdir(path))              # fail-closed unchanged

    def test_the_measure_carries_the_unreadable_process_snapshot(self):
        """#9727 : le blocage par `user_paths` écrit dans le plan ET le relevé
        ce qui se lit sans root du processus, pour l'identifier après coup."""
        path = self._ended_worktree()
        snapshot = ("42 notify [comm=notify ppid=7 start=1700000000 "
                    "cgroup=/user.slice/x.service uid=1000]")
        scan = platform.UserPaths()
        scan.unreadable = [snapshot]
        with mock.patch.object(hk, "worktree_holders", return_value=(False, "")), \
                mock.patch.object(platform, "user_paths", return_value=scan):
            report = self._pass(time.time() + 30 * 86400)
        plan = next(row for row in report["plan"] if row["path"] == path)
        self.assertEqual(plan["action"], "garde")
        self.assertIn(snapshot, plan["detail"])
        blocked = report["measure"]["worktrees_blocked"]
        self.assertEqual(blocked["detail"], "holders unreadable (%s)" % scan.doubt())
        self.assertIn("ppid=7", blocked["detail"])
        self.assertTrue(os.path.isdir(path))              # fail-closed unchanged

    def test_the_episode_keeps_its_start_across_passes(self):
        self._ended_worktree()
        start = time.time() - HOUR
        with mock.patch.object(hk, "worktree_holders", return_value=(True, DOUBT)):
            first = self._pass(start)
            second = self._pass(time.time())
        self.assertEqual(first["measure"]["worktrees_blocked"]["since"], start)
        self.assertEqual(second["measure"]["worktrees_blocked"]["since"],
                         first["measure"]["worktrees_blocked"]["since"])

    def test_an_observed_holder_is_not_a_housekeeping_block(self):
        path = self._ended_worktree()
        observed = "processes inside (42 sleep)"
        with mock.patch.object(hk, "worktree_holders", return_value=(True, observed)):
            report = self._pass(time.time())
        plan = next(row for row in report["plan"] if row["path"] == path)
        self.assertEqual(plan["action"], "attend")
        self.assertIn(observed, plan["detail"])
        self.assertNotIn("worktrees_blocked", report["measure"])

    def test_a_secret_on_the_holder_argv_stays_out_of_the_journal(self):
        """#3403 (témoin) : un détenteur constaté dont l'argv porte un faux
        secret ; ni le plan ni le journal partagé ne le contiennent."""
        path = self._ended_worktree()
        argv = ["curl", "-H", "Authorization: Bearer " + SECRET, "https://x"]
        found = [process._verdict(42, "working directory", argv, None, ())]
        with mock.patch.object(platform, "holders", return_value=found):
            report = self._pass(time.time())
        plan = next(row for row in report["plan"] if row["path"] == path)
        self.assertEqual(plan["action"], "attend")
        self.assertIn("processes inside (42 curl)", plan["detail"])
        self.assertNotIn(SECRET, repr(report))
        rows = self.db.query("SELECT * FROM housekeeping_log")
        self.assertNotIn(SECRET, repr(rows))
        self.assertTrue(os.path.isdir(path))

    def test_alert_only_after_six_hours_and_names_process_and_key(self):
        self._measure({"count": 3, "since": time.time() - HOUR, "detail": DOUBT})
        self.assertEqual(self._alerts(), [])
        since = time.time() - 7 * HOUR
        self._measure({"count": 3, "since": since, "detail": DOUBT})
        alerts = self._alerts()
        self.assertEqual(len(alerts), 1, alerts)
        alert = alerts[0]
        self.assertEqual(alert["host"], "pc")
        self.assertEqual(alert["value"], 3)
        self.assertAlmostEqual(alert["since"], since, delta=0.001)  # arrondi à la ms
        self.assertIn("23223 gpg-agent", alert["detail"])
        self.assertIn("policy.housekeeping.unreadable_ok", alert["detail"])

    def test_a_stale_measure_no_longer_claims_an_active_block(self):
        self._measure({"count": 3, "since": time.time() - 7 * HOUR, "detail": DOUBT})
        self.db.execute("UPDATE housekeeping_log SET at = now() - interval '2 days'"
                        " WHERE kind = 'mesure'")
        self.assertEqual(self._alerts(), [])

    def test_host_disk_soon_full_cites_the_active_block(self):
        limits = resources.thresholds(None)
        low = reading(10 * GIB)
        self.assertNotIn("housekeeping blocked", exploitation._disk_soon_full_alert(
            self.db, low, limits)["detail"])
        self._measure({"count": 493, "since": time.time() - 7 * HOUR, "detail": DOUBT})
        alert = exploitation._disk_soon_full_alert(self.db, low, limits)
        self.assertIn("housekeeping blocked on this host", alert["detail"])
        self.assertIn("493 worktree(s) of ended lots", alert["detail"])
        self.assertIn("23223 gpg-agent", alert["detail"])

    def test_host_disk_soon_full_cites_a_held_host_pass(self):
        """#3802 B/P1 (cx1) : disque bas ET verrou host-pass bloqué — les
        deux conditions de l'alerte combinées ; `menage_mod` doit être
        importé dans la fonction, sinon NameError au lieu de l'alerte."""
        limits = resources.thresholds(None)
        low = reading(10 * GIB)
        self.store.log("pc", [{
            "kind": "host_pass", "action": "blocked",
            "path": os.path.join(self.root, "host-pass.lock"),
            "detail": "pass held",
            "data": {"since": time.time() - 2 * HOUR, "pid": 4242,
                     "runner": "runner-a", "phase": "worktrees"}}], actor="test")
        alert = exploitation._disk_soon_full_alert(self.db, low, limits)
        self.assertEqual(alert["type"], "host_disk_soon_full")
        self.assertIn("no housekeeping pass can run", alert["detail"])
        self.assertIn("held by runner-a (pid 4242) for", alert["detail"])
