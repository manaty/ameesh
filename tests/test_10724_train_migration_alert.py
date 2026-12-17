# SPDX-License-Identifier: AGPL-3.0-only
"""A blocked ready member alerts the project's pilot with its reservation holder."""
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import train_runner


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
