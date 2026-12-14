# SPDX-License-Identifier: AGPL-3.0-only
"""Outgoing report contract: send only a new gap, keep action and summaries.

#7894 introduced the comparison with the last *sent* report. #10456 aligns the
trigger with the revised rule: a red debit is sent only when it is new, a wait
or an alert only when its id appears, the idle threshold only upward. A pilot
or gesture change, a disappearance and a return to green are quiet.
"""
import json
import unittest
from unittest import mock

from ameesh import auditor_report as report


QUIET = {"debit_check": 0, "waits": [], "alerts": [],
         "idle_over_threshold": False}
RED = dict(QUIET, debit_check=2)
WAIT = {"id": "lot:12", "pilot": "pilot-a", "gesture": "review"}
ALERT = "alert:8"


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.db = object()
        self.journal = []
        self.store = mock.Mock()
        self.store.events.recent_type.side_effect = self.previous
        self.storage = self.enterContext(mock.patch.object(
            report.storage, "of", return_value=self.store))
        self.send = self.enterContext(mock.patch.object(
            report.mail, "send", return_value=42))
        self.record = self.enterContext(mock.patch.object(
            report.events, "record", side_effect=self.record_event))
        self.status = self.enterContext(mock.patch.object(
            report.registry, "set_status_text", return_value=True))

    def previous(self, event, project, limit, *, object):
        return [row for row in reversed(self.journal)
                if row["type"] == event and row["object"] == object][:limit]

    def record_event(self, db, event, key, **data):
        self.journal.append({"type": event, "object": key, "data": data})
        return len(self.journal)

    def publish(self, state=None, **kwargs):
        return report.publish(self.db, agent="auditor-a", recipient="design-a",
                              state=QUIET if state is None else state,
                              body="Audit: observations", status="audit terminé",
                              **kwargs)

    def test_a_first_quiet_pass_is_not_a_report(self):
        result = self.publish()
        self.assertEqual(result["decision"], "skipped")
        self.send.assert_not_called()
        self.assertEqual([r["type"] for r in self.journal], [report.SKIPPED])
        self.status.assert_called_once()

    def test_first_new_gap_then_quiet_passes_do_not_replace_sent_baseline(self):
        first = self.publish(RED)
        self.assertEqual((first["decision"], first["reason"]), ("sent", "debit"))
        for _ in range(3):
            self.assertEqual(self.publish(RED)["decision"], "skipped")
        self.send.assert_called_once()
        self.assertEqual([r["type"] for r in self.journal],
                         [report.EVENT] + [report.SKIPPED] * 3)
        self.assertEqual(self.status.call_count, 4)
        self.assertEqual(self.send.call_args.kwargs["payload"], {"info": True})
        self.assertEqual(self.journal[0]["data"]["fingerprint"],
                         report.fingerprint(RED))

    def test_quiet_pass_uses_real_journal_validation_and_updates_status(self):
        # Exercise publish through the actual journal grammar, including the
        # quiet path; mocking record itself hid the invalid type in #7894.
        self.record.stop()
        self.store.events.record.side_effect = (
            lambda event, key, project, data:
            self.record_event(self.db, event, key, **data))
        self.assertEqual(self.publish(RED)["decision"], "sent")
        self.assertEqual(self.publish(RED)["decision"], "skipped")
        self.assertEqual(self.journal[-1]["type"], report.SKIPPED)
        self.send.assert_called_once()
        self.assertEqual(self.status.call_count, 2)

    def test_a_new_red_is_sent_once_then_a_persistent_red_is_quiet(self):
        self.assertEqual(self.publish()["decision"], "skipped")
        self.assertEqual(self.publish(RED)["reason"], "debit")
        self.assertEqual(self.publish(RED)["decision"], "skipped")
        self.assertEqual(self.publish(QUIET)["decision"], "skipped")
        # A skipped green passage does not move the sent baseline: the same
        # red already carried by the last sent report is not repeated.
        self.assertEqual(self.publish(RED)["decision"], "skipped")
        self.send.assert_called_once()

    def test_a_new_wait_or_alert_is_sent_once_and_a_known_id_is_not(self):
        self.assertEqual(self.publish(dict(QUIET, waits=[WAIT]))["reason"],
                         "changed")
        self.assertEqual(self.publish(dict(QUIET, waits=[WAIT]))["decision"],
                         "skipped")
        other = dict(WAIT, id="lot:13")
        # The first wait disappears while another appears: the new id counts.
        self.assertEqual(
            self.publish(dict(QUIET, waits=[other]))["reason"], "changed")
        self.assertEqual(
            self.publish(dict(QUIET, waits=[other]))["decision"], "skipped")
        self.assertEqual(
            self.publish(dict(QUIET, waits=[other], alerts=[ALERT]))["reason"],
            "changed")
        self.assertEqual(
            self.publish(dict(QUIET, waits=[other], alerts=[ALERT]))["decision"],
            "skipped")
        self.assertEqual(self.send.call_count, 3)

    def test_changes_without_a_new_gap_are_quiet(self):
        self.publish(dict(QUIET, waits=[WAIT], alerts=[ALERT],
                          idle_over_threshold=True))
        # A known wait changing pilot or gesture is not a new gap.
        moved = dict(WAIT, pilot="pilot-b", gesture="merge")
        self.assertEqual(
            self.publish(dict(QUIET, waits=[moved], alerts=[ALERT],
                              idle_over_threshold=True))["decision"], "skipped")
        # Disappearances and a return under the idle threshold are quiet too.
        self.assertEqual(
            self.publish(dict(QUIET, alerts=[ALERT],
                              idle_over_threshold=True))["decision"], "skipped")
        self.assertEqual(
            self.publish(dict(QUIET, idle_over_threshold=True))["decision"],
            "skipped")
        self.assertEqual(self.publish(QUIET)["decision"], "skipped")
        self.send.assert_called_once()

    def test_idle_threshold_upward_is_reported_and_downward_is_quiet(self):
        self.assertEqual(self.publish()["decision"], "skipped")
        self.assertEqual(
            self.publish(dict(QUIET, idle_over_threshold=True))["reason"],
            "changed")
        self.assertEqual(
            self.publish(dict(QUIET, idle_over_threshold=True))["decision"],
            "skipped")
        self.assertEqual(self.publish(QUIET)["decision"], "skipped")
        self.send.assert_called_once()

    def test_action_activity_and_summaries_always_send(self):
        cases = [({"activity": True}, "activity"),
                 ({"needs_action": True}, "action"),
                 ({"summary": "daily"}, "summary"),
                 ({"summary": "weekly"}, "summary")]
        for kwargs, reason in cases:
            for _ in range(2):
                with self.subTest(reason=reason):
                    result = self.publish(QUIET, **kwargs)
                    self.assertEqual((result["decision"], result["reason"]),
                                     ("sent", reason))
                    self.assertEqual(self.send.call_args.kwargs["payload"]["info"],
                                     not kwargs.get("needs_action", False))

    def test_order_and_duplicates_do_not_trigger_a_report(self):
        a = {"id": "lot:1", "pilot": "p", "gesture": "review"}
        b = dict(a, id="lot:2")
        first = dict(QUIET, waits=[a, b], alerts=["a", "b"])
        second = dict(QUIET, waits=[b, a, a], alerts=["b", "a", "a"])
        self.assertEqual(report.fingerprint(first), report.fingerprint(second))
        self.assertEqual(report.comparison(first), report.comparison(second))

    def test_failed_send_does_not_suppress_retry(self):
        self.send.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            self.publish(RED)
        self.record.assert_not_called()
        self.send.side_effect = None
        self.assertEqual(self.publish(RED)["decision"], "sent")

    def test_missing_baseline_read_is_an_error_not_quiet(self):
        self.store.events.recent_type.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            self.publish(RED)
        self.send.assert_not_called()
        self.record.assert_not_called()

    def test_a_baseline_without_stable_ids_reports_current_gaps_once(self):
        # Events sent before #10456 only carry the fingerprint. A current gap
        # is reported once, then the new baseline can compare stable ids.
        self.journal.append({"type": report.EVENT,
                             "object": "auditor-a:design-a",
                             "data": {"fingerprint": "old"}})
        self.assertEqual(
            self.publish(dict(QUIET, waits=[WAIT]))["reason"], "changed")
        self.assertEqual(
            self.publish(dict(QUIET, waits=[WAIT]))["decision"], "skipped")

    def test_a_string_baseline_is_read(self):
        self.journal.append({"type": report.EVENT,
                             "object": "auditor-a:design-a",
                             "data": json.dumps(dict(RED, wait_ids=[],
                                                     alert_ids=[]))})
        self.assertEqual(self.publish(RED)["decision"], "skipped")

    def test_invalid_observations_cannot_silently_become_quiet(self):
        for state in (None, [], {}, dict(QUIET, debit_check=1),
                      dict(QUIET, debit_check=False), dict(QUIET, alerts="a"),
                      dict(QUIET, idle_over_threshold=0),
                      dict(QUIET, waits=[{"id": "a"}])):
            with self.subTest(state=state), self.assertRaises(ValueError):
                report.fingerprint(state)

    def test_recipient_has_its_own_comparison_baseline(self):
        self.publish(RED)
        result = report.publish(self.db, agent="auditor-a", recipient="design-b",
                                state=RED, body="audit", status="done")
        self.assertEqual(result["decision"], "sent")


if __name__ == "__main__":
    unittest.main()
