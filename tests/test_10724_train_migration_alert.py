# SPDX-License-Identifier: AGPL-3.0-only
"""#10724 : a ready member takes over an unready, less urgent legacy reservation;
otherwise the project's pilot is alerted with the holder."""
import dataclasses
import os
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import migration_reservations as reservations
from ameesh import storage, train_migrations, train_runner, work

from .support import PgTestCase
from .test_l122_numeros_de_migration import NEXLINK, _depot


class MigrationAlertTest(unittest.TestCase):
    def test_composition_reservation_alert_and_idempotent_retry(self):
        passage = object.__new__(train_runner.Passage)
        passage.cfg = object()
        passage.project = SimpleNamespace(name="nexlink", target="develop")
        runtime = mock.Mock()
        runtime.load.return_value = {"enrollment_deferred": [
            {"lot": 10529, "frozen_sha": "abc", "stage": "composition",
             "reason": "migration 850 -> 847: migration 847 of nexlink already reserved by lot #10137 (title)"},
            {"lot": 10530, "frozen_sha": "def", "stage": "composition",
             "reason": "unrelated conflict"}]}
        db = object()
        with mock.patch("ameesh.train_canon.pilot_of", return_value=lambda db: "pilot"), \
             mock.patch("ameesh.mail.send") as send:
            passage._notify_migration_blocked(db, runtime)
            passage._notify_migration_blocked(db, runtime)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        args = send.call_args.args
        self.assertEqual(args[:3], (db, "ameesh", "pilot"))
        for text in ("#10529", "#10137", "847", "abc"):
            self.assertIn(text, args[3])

    def test_no_alert_for_dependency_or_noncomposition(self):
        passage = object.__new__(train_runner.Passage)
        runtime = mock.Mock()
        runtime.load.return_value = {"enrollment_deferred": [
            {"lot": 2, "frozen_sha": "abc", "stage": "composition",
             "reason": "depends on deferred #1: migration 850 -> 847: migration 847 of nexlink already reserved by lot #10137 (title)"},
            {"lot": 3, "frozen_sha": "abc", "stage": "publication",
             "reason": "migration 850 -> 847: migration 847 of nexlink already reserved by lot #10137 (title)"}]}
        with mock.patch("ameesh.mail.send") as send:
            passage._notify_migration_blocked(None, runtime)
        send.assert_not_called()


class _Blocked(unittest.TestCase):
    def passage(self, reason):
        passage = object.__new__(train_runner.Passage)
        passage.cfg = object()
        passage.project = SimpleNamespace(name="nexlink", target="develop")
        runtime = mock.Mock()
        runtime.load.return_value = {"enrollment_deferred": [
            {"lot": 10529, "frozen_sha": "abc", "stage": "composition", "reason": reason}]}
        with mock.patch("ameesh.train_canon.pilot_of", return_value=lambda db: "pilot"), \
             mock.patch("ameesh.mail.send") as send:
            passage._notify_migration_blocked(object(), runtime)
        return send.call_args.args[3]


class RefusalAlertTest(_Blocked):
    def test_named_slot_alert_gives_the_reservation_commands(self):
        body = self.passage(
            "migration 850 -> 847: migration 847 of manaty/nexlink already reserved by lot "
            "#10137 (title); not preempted: named slot hub of lot #10137 targets branch develop")
        self.assertIn("ameesh work migration 10137 --slot hub --release", body)
        self.assertIn("--slot hub --target-branch develop --target-sha", body)

    def test_refusal_reason_is_in_the_alert(self):
        body = self.passage(
            "migration 850 -> 847: migration 847 of manaty/nexlink already reserved by lot "
            "#10137 (title); not preempted: holder #10137 is validated")
        self.assertIn("Pas de transfert : holder #10137 is validated.", body)


class TransferTest(PgTestCase):
    """#10724 witnesses: the train takes over a legacy number held by a lot
    that is neither ready nor more urgent, in one transaction."""

    def setUp(self):
        super().setUp()
        self.repo = _depot(os.path.join(self.tmp, "nexlink"), "manaty/nexlink",
                           NEXLINK.directory, ["846_base.sql"])
        radar_block = {"projects": {"nexlink": {
            "repo": self.repo, "github": "manaty/nexlink",
            "migrations": NEXLINK.directory}}}
        self.cfg = dataclasses.replace(self.cfg, radar=radar_block)
        self.db.cfg = self.cfg
        self.holder = self.lot("holder", 847, "build", 3)
        self.member = self.lot("member", 850, "validated", 2)
        self.notices = []

    def lot(self, title, number, state, priority):
        lot = work.add(self.db, title=title, issue_ref="manaty/nexlink#1", app="nexlink",
                       actor="mesh-design", branch="lot/" + title, branch_target="develop")
        work.reserve_migration(self.db, lot["id"], number, repo=self.repo)
        self.db.execute("UPDATE work_items SET state = %s, priority = %s, assignee = %s"
                        " WHERE id = %s", (state, priority, "dev-" + title, lot["id"]))
        return lot

    def numbers(self, lot):
        return [row["number"] for row in work.get(self.db, lot["id"])["migrations"]]

    def notify(self, tx, holder, member, after):
        self.notices.append((int(holder["id"]), int(member["id"])))
        train_migrations.Allocator._notify_transfer(tx, holder, member, after, "847", "pilot")

    def take(self, db=None, lot=None):
        return work.reserve_migration(db or self.db, (lot or self.member)["id"], 847,
                                      repo=self.repo, actor="ameesh train",
                                      target="develop", preempt=self.notify)

    def events(self, lot):
        return [row["note"] for row in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s ORDER BY id",
            (lot["id"],))]

    def test_p3_unready_holder_cedes_to_p2_ready_member(self):
        self.take()
        self.assertEqual(self.numbers(self.member), [847, 850])
        self.assertEqual(self.numbers(self.holder), [])
        holder = storage.of(self.db).work.migration_holder(847, "manaty/nexlink")
        self.assertEqual(int(holder["id"]), self.member["id"])
        self.assertIn("ceded to ready lot #%s" % self.member["id"], self.events(self.holder)[-1])
        self.assertIn("ceded by lot #%s" % self.holder["id"], self.events(self.member)[-1])
        self.assertEqual(self.notices, [(self.holder["id"], self.member["id"])])
        mails = self.db.query("SELECT recipient, body FROM agent_mailbox"
                              " WHERE work_item_id = %s ORDER BY id", (str(self.holder["id"]),))
        self.assertEqual([row["recipient"] for row in mails], ["dev-holder", "pilot"])
        self.assertIn("cédée au lot prêt #%s" % self.member["id"], mails[0]["body"])

    def assertRefused(self, why):
        with self.assertRaisesRegex(work.WorkError,
                                    r"already reserved by lot #%s \(.*not preempted: .*%s"
                                    % (self.holder["id"], why)):
            self.take()
        self.assertEqual(self.numbers(self.holder), [847])
        self.assertEqual(self.numbers(self.member), [850])
        self.assertEqual(self.notices, [])

    def test_validated_holder_keeps_its_number(self):
        self.db.execute("UPDATE work_items SET state = 'validated' WHERE id = %s",
                        (self.holder["id"],))
        self.assertRefused("is validated")

    def test_more_urgent_holder_keeps_its_number(self):
        self.db.execute("UPDATE work_items SET priority = 1 WHERE id = %s",
                        (self.holder["id"],))
        self.assertRefused("priority P1")

    def test_unready_member_takes_nothing(self):
        self.db.execute("UPDATE work_items SET state = 'qa' WHERE id = %s",
                        (self.member["id"],))
        self.assertRefused("not validated")

    def test_named_slot_is_never_taken_over(self):
        for lot in (self.holder, self.member):
            work.reserve_migration(self.db, lot["id"], release=True, repo=self.repo)
        tip = subprocess.run(["git", "-C", self.repo, "rev-parse", "develop"], check=True,
                             capture_output=True, text=True).stdout.strip()
        slots = reservations.update(self.db, self.holder["id"], ["hub"], repo=self.repo,
                                    target_branch="develop", target_sha=tip, actor="dev")
        self.assertEqual([row["number"] for row in slots], [847])
        work.reserve_migration(self.db, self.member["id"], 850, repo=self.repo)
        with self.assertRaisesRegex(work.WorkError, "not preempted: named slot hub of lot #%s "
                                    "targets branch develop" % self.holder["id"]):
            self.take()
        self.assertEqual(self.numbers(self.holder), [847])
        self.assertEqual(self.notices, [])

    def test_failed_notice_rolls_the_transfer_back(self):
        def fail(tx, holder, member, after):
            raise RuntimeError("mailbox down")
        with self.assertRaisesRegex(work.WorkError, "transfer failed: mailbox down"):
            work.reserve_migration(self.db, self.member["id"], 847, repo=self.repo,
                                   target="develop", preempt=fail)
        self.assertEqual(self.numbers(self.holder), [847])
        self.assertEqual(self.numbers(self.member), [850])
        self.assertFalse(any("ceded" in note for note in self.events(self.holder)))

    def test_two_concurrent_compositions_have_one_winner(self):
        other = self.lot("other", 851, "validated", 2)
        barrier = threading.Barrier(2)
        won, lost = [], []

        def compose(lot):
            conn = self.connect()
            conn.cfg = self.cfg
            try:
                barrier.wait(timeout=10)
                self.take(conn, lot)
                won.append(lot["id"])
            except work.WorkError as exc:
                lost.append((lot["id"], str(exc)))
            finally:
                conn.close()
        threads = [threading.Thread(target=compose, args=(lot,))
                   for lot in (self.member, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(won), 1, (won, lost))
        self.assertEqual(len(lost), 1, (won, lost))
        self.assertIn("already reserved by lot #%s" % won[0], lost[0][1])
        self.assertIn("not preempted: holder #%s is validated" % won[0], lost[0][1])
        holder = storage.of(self.db).work.migration_holder(847, "manaty/nexlink")
        self.assertEqual(int(holder["id"]), won[0])
        self.assertEqual(len(self.notices), 1)
