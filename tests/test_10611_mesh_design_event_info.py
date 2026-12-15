# SPDX-License-Identifier: AGPL-3.0-only
"""#10611 : les quatre avis de suivi destinés au pilote deviennent passifs.

Mesure de #10453 : quatre avis restaient encore en event sans `info` vers
mesh-design — « Staging executor runs an old version », « ready packet
candidate(s) wait », « Designation at freeze impossible » (et incomplète) et
« canon policy changed ». Même mécanique que #10453 : le pilote les lit à son
tour suivant sans être réveillé, et un écart urgent garde son réveil.
"""
from __future__ import annotations

import dataclasses
import os
import unittest

from ameesh import alert_briefs, mail, review_canon_refresh as refresh
from ameesh import review_designation as rd

from . import test_2447_review_designation_activation as base
from .support import PgTestCase


class FollowUpAlertQuietTest(unittest.TestCase):
    def test_staging_executor_stale_and_packet_ready_waiting_are_info(self):
        for kind in ("staging_executor_stale", "packet_ready_waiting"):
            with self.subTest(kind=kind):
                alert = {"type": kind, "urgent": False}
                self.assertEqual(
                    alert_briefs.quiet_payloads(alert, ["pilot"], {}),
                    {"pilot": {"info": True}})
                self.assertEqual(
                    alert_briefs.quiet_payloads(
                        dict(alert, urgent=True), ["pilot"], {}), {})
                self.assertEqual(
                    alert_briefs.quiet_payloads(
                        dict(alert, critical=True), ["pilot"], {}), {})


class CapacityNoticeInfoTest(base._ActivationFixture, PgTestCase):
    def test_impossible_designation_notice_is_passive(self):
        for name in ("r1", "r2"):
            base.register_agent(self.db, name, harness="deepseek")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.WAITING, out)
        rows = self.mailbox()
        self.assertEqual([row["recipient"] for row in rows], ["pilot"])
        self.assertIn("Designation at freeze impossible", rows[0]["body"])
        self.assertEqual(mail.passive_reason(rows[0]), "info")

    def test_incomplete_notice_is_passive_and_review_request_wakes(self):
        self.db.execute(
            "UPDATE agent_registry SET status = 'stopped' WHERE name = 'r2'")
        _mark, out = self.freeze()
        self.assertEqual(out["state"], rd.WAITING, out)
        rows = {row["recipient"]: row for row in self.mailbox()}
        self.assertEqual(sorted(rows), ["pilot", "r1"])
        self.assertIn("Designation at freeze incomplete", rows["pilot"]["body"])
        self.assertEqual(mail.passive_reason(rows["pilot"]), "info")
        self.assertEqual(mail.passive_reason(rows["r1"]), "")


class CanonPolicyNoticeInfoTest(base._ActivationFixture, PgTestCase):
    def setUp(self):
        super().setUp()
        self.canon = base._Canon(
            os.path.join(self.tmp, "one-review"),
            federation=base.FEDERATION.replace("            reviews: 2",
                                               "            reviews: 1"))
        self.cfg = dataclasses.replace(self.cfg, canon=self.canon.root,
                                       canon_ref="HEAD")

    def test_canon_policy_changed_notice_is_passive(self):
        self.canon.update("federation.yaml", base.FEDERATION)
        self.db.execute(
            "UPDATE agent_registry SET status = 'stopped' WHERE name = 'r2'")
        self.freeze()
        self.canon.update("index.md", "# canon move\n")
        before = len(self.mailbox())
        result = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(result["errors"], [], result)
        pilot = [row for row in self.mailbox()[before:]
                 if row["recipient"] == "pilot"]
        self.assertEqual(len(pilot), 1, pilot)
        self.assertIn("canon policy changed", pilot[0]["body"])
        self.assertEqual(mail.passive_reason(pilot[0]), "info")


if __name__ == "__main__":
    unittest.main()
