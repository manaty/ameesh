# SPDX-License-Identifier: AGPL-3.0-only
import unittest

from ameesh import repair_signals, repair_triage
from tests.test_6323_repair_report_raccord import alert_row, build, capability


def signal(cause):
    return repair_signals.from_alert(
        {"key": "abc", "cause_key": cause}, project="ameesh",
        environment="staging", received_at="2026-12-25T00:00:00Z")


class AlertTriageTest(unittest.TestCase):
    def test_routes_and_missing_facts(self):
        cases = [
            ("operator_pause_long:dev", "operator_pause_long", None, "", "operational", "operator_pause_long"),
            ("runner_no_worker:host", "runner_no_worker", None, "", "operational", "runner_no_worker"),
            ("slo_breach:42", "slo_breach", "42", "", "lot", "alert_lot"),
            ("slo_breach:42", "slo_breach", None, "", "unknown", "missing_lot"),
            ("host_disk_low:h", "host_disk_low", None, "h", "host", "alert_host"),
            ("host_disk_low:h", "host_disk_low", None, "", "unknown", "missing_host"),
            ("unknown:x", "unknown", None, "", "unknown", "unrecognized_alert_type"),
            ("slo_breach:42", "host_disk_low", "42", "h", "unknown", "alert_type_mismatch"),
            ("", "slo_breach", "42", "h", "unknown", "missing_cause_key"),
        ]
        for cause, kind, lot, host, route, reason in cases:
            with self.subTest(cause=cause, kind=kind):
                item = repair_triage.qualify_alert(signal(cause), kind=kind, lot=lot, host=host)
                self.assertEqual((item.route, item.reason), (route, reason))

    def test_report_counts_operational_and_unknown_separately(self):
        rows = [alert_row(cle="a", alerte="operator_pause_long", cle_cause="operator_pause_long:dev"),
                alert_row(cle="b", alerte="slo_breach", cle_cause="slo_breach:42", lot="42"),
                alert_row(cle="c", alerte="host_disk_low", cle_cause="host_disk_low:h", hote=None)]
        result = capability(build(signal_alerts=rows), "A2")["counters"]["qualifications"]
        self.assertEqual(result["by_route"], {"lot": 1, "operational": 1, "unknown": 1})
        self.assertEqual(result["operational_by_type"], {"operator_pause_long": 1})
        self.assertEqual(result["unknown_reasons"], {"missing_host": 1})
        self.assertEqual(result["repair_cohort_signals"], 2)
        self.assertEqual(result["effects"], "none")
