# SPDX-License-Identifier: AGPL-3.0-only
"""#11238 : le responsable d'un worktree gardé est déterminé (agent du lot,
sinon pilote du projet), relancé une fois par lot avec une échéance ; la
sortie mécanique préserve les commits (branche `preserve/<hôte>/<nom>`)
avant archive/retrait, et un orphelin aux seuls fichiers ignorés n'attend
plus indéfiniment."""
from __future__ import annotations

import os
import time
from unittest import mock

from ameesh import menage, registry, storage, work

from .support import PgTestCase
from .test_l73_housekeeping import (_Cfg, _age_tree, _git, _pose_system_tmp, _repo,
                                   _sans_processus)

AFTER = 6 * 3600.0
RETENTION = 14 * 24 * 3600.0
LATER = 30 * 24 * 3600.0


class KeptWorktreeResponsibleTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        for table in ("housekeeping_log", "managed_worktrees", "host_resources"):
            self.db.execute("DELETE FROM " + table)
        self.cfgl = _Cfg(self.state)
        self.cfgl.host = self.cfg.host
        os.makedirs(os.path.join(self.tmp, "system-tmp"), exist_ok=True)
        _pose_system_tmp(self, os.path.join(self.tmp, "system-tmp"))
        _sans_processus(self)
        registry.upsert(self.db, "a1", harness="claude", host="pc",
                        cwd=os.path.join(self.tmp, "a1"))
        proof = mock.patch("ameesh.housekeeping_archive.head_on_origin", return_value=True)
        proof.start()
        self.addCleanup(proof.stop)

    def _suivi(self, main: str, name: str, *, lot=None, agent: str = "a1",
               branch: str = "") -> str:
        wt = os.path.join(self.tmp, name)
        _git("worktree", "add", "-q", wt, "-b", branch or name, cwd=main)
        row = storage.of(self.db).housekeeping.register_worktree(
            host="pc", path=wt, repo=menage.common_dir(main), agent=agent,
            lot=str(lot) if lot is not None else None, turn_id="t",
            branch=branch or name, head="")
        storage.of(self.db).housekeeping.set_worktree_status(row["id"], "active", "")
        return wt

    def test_owner_notified_once_per_lot_then_mechanical_exit(self):
        main = _repo(self.tmp)
        lot = int(work.add(self.db, title="lot gardé", app="ameesh")["id"])
        work.assign(self.db, lot, "a1")
        branch = "lot/%d-garde" % lot
        wt = self._suivi(main, "lot-%d-garde" % lot, lot=lot, branch=branch)
        with open(os.path.join(wt, "wip.txt"), "w") as out:
            out.write("travail local\n")
        work.close(self.db, lot, abandoned=True)
        now = time.time() + 2 * 3600

        report = menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                                 actor="t", now=now)
        plan = {p["path"]: p for p in report["plan"] if p.get("kind") == "worktree"}
        self.assertEqual(plan[wt]["action"], "garde")
        self.assertTrue(any(e.get("action") == "owner_notified" and e.get("path") == wt
                            for e in report["entries"]))
        messages = self.db.query(
            "SELECT recipient, body FROM agent_mailbox WHERE recipient = %s", ("a1",))
        self.assertEqual(len(messages), 1)
        body = messages[0]["body"]
        self.assertIn(wt, body)
        self.assertIn("Échéance", body)
        self.assertIn("preserve/pc/lot-%d-garde" % lot, body)
        # une seconde passe ne relance pas le même lot
        menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                        actor="t", now=now + 60)
        self.assertEqual(len(self.db.query(
            "SELECT id FROM agent_mailbox WHERE recipient = %s", ("a1",))), 1)

    def _lot_garde_retire(self, main: str, name: str) -> tuple[int, str]:
        lot = int(work.add(self.db, title="lot gardé", app="ameesh")["id"])
        work.assign(self.db, lot, "a1")
        branch = "lot/%d-%s" % (lot, name)
        wt = self._suivi(main, "lot-%d-%s" % (lot, name), lot=lot, branch=branch)
        with open(os.path.join(wt, "wip.txt"), "w") as out:
            out.write("travail local\n")
        work.close(self.db, lot, abandoned=True)
        self.db.execute("UPDATE agent_registry SET retired_at = now() WHERE name = %s",
                        ("a1",))
        return lot, wt

    def test_retired_assignee_falls_back_to_pilot_once(self):
        """#11279 : l'assigné retiré n'est plus relancé à chaque passage
        (261 RecipientRetired sur 24 h) : l'avis part une fois au pilote."""
        main = _repo(self.tmp)
        _lot, wt = self._lot_garde_retire(main, "retire")
        now = time.time() + 2 * 3600
        with mock.patch("ameesh.alert_briefs.project_pilots",
                        return_value=["pilote-projet"]):
            for step in range(3):
                report = menage.run_pass(self.cfgl, self.db, menage.Policy(),
                                         host="pc", actor="t", now=now + 60 * step)
                self.assertFalse(any(e.get("action") == "notify_failed"
                                     for e in report["entries"]), report["entries"])
        rows = self.db.query(
            "SELECT recipient, body FROM agent_mailbox WHERE recipient = %s",
            ("pilote-projet",))
        self.assertEqual(len(rows), 1)
        self.assertIn("a1, agent du lot, est retiré", rows[0]["body"])
        self.assertIn(wt, rows[0]["body"])

    def test_retired_assignee_notice_goes_to_live_successor(self):
        main = _repo(self.tmp)
        _lot, wt = self._lot_garde_retire(main, "heritier")
        registry.upsert(self.db, "a2", harness="claude", host="pc",
                        cwd=os.path.join(self.tmp, "a2"))
        now = time.time() + 2 * 3600
        with mock.patch("ameesh.undeliverable.successor", return_value=["a2"]):
            report = menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                                     actor="t", now=now)
        self.assertTrue(any(e.get("action") == "owner_notified" and
                            e.get("agent") == "a2" for e in report["entries"]))
        rows = self.db.query(
            "SELECT body FROM agent_mailbox WHERE recipient = %s", ("a2",))
        self.assertEqual(len(rows), 1)
        self.assertIn("successeur de a1", rows[0]["body"])

    def test_retired_refusal_at_send_is_recorded_once(self):
        """Course : retiré entre la lecture et le dépôt → consigné une fois."""
        main = _repo(self.tmp)
        lot = int(work.add(self.db, title="lot gardé", app="ameesh")["id"])
        work.assign(self.db, lot, "a1")
        wt = self._suivi(main, "lot-%d-course" % lot, lot=lot,
                         branch="lot/%d-course" % lot)
        with open(os.path.join(wt, "wip.txt"), "w") as out:
            out.write("travail local\n")
        work.close(self.db, lot, abandoned=True)
        now = time.time() + 2 * 3600
        with mock.patch("ameesh.mail.send",
                        side_effect=storage.RecipientRetired("a1 is retired")) as send:
            first = menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                                    actor="t", now=now)
            menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                            actor="t", now=now + 60)
        self.assertTrue(any(e.get("action") == "owner_retired" and e.get("path") == wt
                            for e in first["entries"]))
        self.assertEqual(send.call_count, 1)

    def test_orphan_without_lot_notifies_the_project_pilot(self):
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-sans-lot", branch="brouillon-sans-lot")
        with open(os.path.join(wt, "wip.txt"), "w") as out:
            out.write("travail local\n")
        now = time.time() + LATER
        with mock.patch("ameesh.alert_briefs.project_pilots",
                        return_value=["pilote-projet"]) as pilots:
            report = menage.run_pass(self.cfgl, self.db, menage.Policy(), host="pc",
                                     actor="t", now=now)
        self.assertTrue(any(e.get("action") == "owner_notified" and
                            e.get("agent") == "pilote-projet"
                            for e in report["entries"]))
        self.assertTrue(pilots.called)
        rows = self.db.query(
            "SELECT recipient, body FROM agent_mailbox WHERE recipient = %s",
            ("pilote-projet",))
        self.assertEqual(len(rows), 1)
        self.assertIn("pilote du projet", rows[0]["body"])
        self.assertIn(wt, rows[0]["body"])

    def test_orphan_ignored_only_archived_after_policy_and_removed(self):
        main = _repo(self.tmp)
        wt = self._suivi(main, "orphelin-venv", branch="brouillon-venv")
        _git("push", "-q", "origin", "brouillon-venv", cwd=wt)
        os.makedirs(os.path.join(wt, ".venv"), exist_ok=True)
        with open(os.path.join(wt, ".venv", "marker"), "w") as out:
            out.write("cache locale\n")
        now = time.time() + LATER
        _age_tree(wt, LATER - 3600)
        policy = menage.Policy(dirty_worktree_after=AFTER,
                               dirty_archive_retention=RETENTION)
        report = menage.run_pass(self.cfgl, self.db, policy, host="pc",
                                 actor="t", dry_run=True, now=now)
        plan = {p["path"]: p for p in report["plan"] if p.get("kind") == "worktree"}
        self.assertEqual(plan[wt]["action"], "archivage", plan[wt])
        report = menage.run_pass(self.cfgl, self.db, policy, host="pc",
                                 actor="t", now=now)
        plan = {p["path"]: p for p in report["plan"] if p.get("kind") == "worktree"}
        self.assertEqual(plan[wt]["action"], "retrait", plan[wt])
        self.assertFalse(os.path.exists(wt))
