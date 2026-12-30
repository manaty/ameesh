# SPDX-License-Identifier: AGPL-3.0-only
"""#11488: one Nexlink notice per (release, state), not one per cutoff.

Each cutoff builds a fresh pending: the inventory request and the preflight
refusal were mailed again at every cutoff while nothing had changed (24 and
22 identical notices in a night). The slot remembers the last notice sent.
"""
import dataclasses
import types
import unittest
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import release as nx

from tests.test_11044_cutoff_staging_guard import SHA, OLD_SHA, journal_request


class InventoryNoticeTests(unittest.TestCase):
    def setUp(self):
        self.project = rc.ProjectRelease(
            "nexlink", "/repo", target="develop", model="nexlink",
            github="acme/nexlink", staging_handoff="bureau")
        self.slot = {}
        self.events = []
        self.announcements = []
        self.calls = []
        self.delivery = {"bureau": True}

        def announce(cfg, db, project, body, report, **kwargs):
            self.announcements.append(body)
            only = kwargs.get("only")
            self.calls.append(tuple(only) if only is not None else None)
            return dict(self.delivery)

        def write_request(db, project, pending, *, lot_id=None):
            event = journal_request(len(self.events) + 1, sha=pending["sha"],
                                    version=pending["version"],
                                    cutoff_at=pending["cutoff_at"],
                                    created_ts=1000 + len(self.events))
            self.events.append(event)
            return dict(event, created_ts=event["created_ts"])

        for patcher in (
                mock.patch.object(nx, "_announce", side_effect=announce),
                mock.patch.object(nx, "open_preflight_lot", return_value=90),
                mock.patch.object(nx, "write_inventory_request",
                                  side_effect=write_request)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cutoff(self, cutoff_at, *, sha=SHA, version="11ac"):
        pending = {"sha": sha, "version": version, "cutoff_at": cutoff_at,
                   "label": "11:00", "main": "c" * 40}
        with mock.patch.object(nx, "_preflight_lot_events",
                               return_value=(90, list(self.events))):
            return nx.acquire_inventory_proof(
                object(), object(), self.project, pending, now=1000,
                save=lambda: None, slot=self.slot)

    def test_two_cutoffs_in_the_same_state_send_one_notice(self):
        self.assertEqual(self.cutoff(100), {"waiting": True})
        self.assertEqual(self.cutoff(200), {"waiting": True})
        self.assertEqual(len(self.events), 2)  # each cutoff keeps its request
        self.assertEqual(len(self.announcements), 1)

    def test_a_new_candidate_or_release_is_announced(self):
        self.cutoff(100)
        self.cutoff(200, sha=OLD_SHA)
        self.cutoff(300, sha=OLD_SHA, version="11ad")
        self.assertEqual(len(self.announcements), 3)

    def test_a_partial_delivery_retries_only_the_missing_recipients(self):
        # B cx2 (74dd22f7a): the handoff copy delivered, the pilot failed;
        # the next cutoffs serve the pilot alone, then nobody.
        with mock.patch.object(rc, "report_recipients", return_value=["pilote"]):
            self.delivery = {"pilote": False, "bureau": True}
            self.cutoff(100)
            self.assertEqual(self.slot["notices"]["waiting-inventory"],
                             {"key": ["11ac", SHA], "delivered": ["bureau"]})
            self.delivery = {"pilote": True}
            self.cutoff(200)
            self.cutoff(300)
        self.assertEqual(self.calls, [None, ("pilote",)])
        self.assertEqual(self.slot["notices"]["waiting-inventory"],
                         {"key": ["11ac", SHA], "delivered": ["pilote", "bureau"]})

    def test_a_missing_handoff_is_retried_within_the_same_cutoff(self):
        with mock.patch.object(rc, "report_recipients", return_value=["pilote"]):
            self.delivery = {"pilote": True, "bureau": False}
            self.cutoff(100)
            self.delivery = {"bureau": True}
            self.cutoff(100)
            self.cutoff(100)
        self.assertEqual(self.calls, [None, ("bureau",)])


class RefusalNoticeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = types.SimpleNamespace(state_dir="/unused", host="test-host")
        self.project = rc.ProjectRelease(
            "nexlink", "/unused", target="develop", github="acme/nexlink",
            model="nexlink", staging_handoff="bureau")
        self.slot = {}
        self.announcements = []
        self.delivery = {"bureau": True}
        self.calls = []

        def announce(*args, **kwargs):
            self.announcements.append(args[3])
            only = kwargs.get("only")
            self.calls.append(tuple(only) if only is not None else None)
            return self.delivery

        for patcher in (
                mock.patch.object(nx, "_announce", side_effect=announce),
                mock.patch.object(nx, "drop_abandoned", return_value="absent"),
                mock.patch.object(nx, "_close_preflight_lot"),
                mock.patch.object(nx, "_remember_abandoned_integration")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def refuse(self, cutoff_at, reason="inventaire incomplet", version="11bo"):
        pending = {"version": version, "sha": SHA, "cutoff_at": cutoff_at,
                   "label": "11:00"}
        self.slot["pending_nexlink"] = pending
        with self.assertRaises(rc.ReleaseError):
            nx._preflight_refused(self.cfg, None, self.project, self.slot,
                                  pending, rc.ReleaseError(reason),
                                  lambda: None, cutoff_at)

    def test_two_refusals_in_the_same_state_send_one_notice(self):
        self.refuse(100)
        self.refuse(200)
        self.assertEqual(len(self.announcements), 1)
        self.assertEqual(self.slot["last_cutoff"], 200)

    def test_a_new_reason_or_release_is_announced(self):
        self.refuse(100)
        self.refuse(200, reason="décision en attente")
        self.refuse(300, reason="décision en attente", version="11bp")
        self.assertEqual(len(self.announcements), 3)

    def test_a_failed_delivery_is_retried_then_recorded(self):
        self.delivery = {}
        self.refuse(100)
        self.delivery = {"bureau": False}
        self.refuse(200)
        self.assertEqual(self.slot["notices"]["refused-preflight"],
                         {"key": ["11bo", "inventaire incomplet"], "delivered": []})
        self.delivery = {"bureau": True}
        self.refuse(300)
        self.refuse(400)
        self.assertEqual(len(self.announcements), 3)
        self.assertEqual(self.slot["notices"]["refused-preflight"],
                         {"key": ["11bo", "inventaire incomplet"],
                          "delivered": ["bureau"]})

    def test_a_partial_delivery_retries_only_the_missing_recipients(self):
        with mock.patch.object(rc, "report_recipients",
                               return_value=["orchestrateur", "pilote"]):
            self.delivery = {"orchestrateur": True, "pilote": False,
                             "bureau": False}
            self.refuse(100)
            self.assertEqual(self.slot["notices"]["refused-preflight"]["delivered"],
                             ["orchestrateur"])
            self.delivery = {"pilote": True, "bureau": True}
            self.refuse(200)
            self.delivery = {"orchestrateur": True}
            self.refuse(300)
            self.refuse(400)
        self.assertEqual(self.calls, [None, ("pilote", "bureau")])
        self.assertEqual(len(self.announcements), 2)
        self.assertEqual(self.slot["notices"]["refused-preflight"],
                         {"key": ["11bo", "inventaire incomplet"],
                          "delivered": ["orchestrateur", "pilote", "bureau"]})

    def test_a_partial_delivery_keeps_a_missing_configured_recipient(self):
        self.project = dataclasses.replace(self.project, report="orchestrateur")
        self.delivery = {"orchestrateur": False, "bureau": True}
        self.refuse(100)
        self.assertEqual(self.slot["notices"]["refused-preflight"]["delivered"],
                         ["bureau"])
        self.delivery = {"orchestrateur": True}
        self.refuse(200)
        self.assertEqual(self.calls[-1], ("orchestrateur",))
        self.refuse(300)
        self.assertEqual(len(self.announcements), 2)
        self.assertEqual(self.slot["notices"]["refused-preflight"],
                         {"key": ["11bo", "inventaire incomplet"],
                          "delivered": ["orchestrateur", "bureau"]})


class SendReportOnlyTests(unittest.TestCase):
    def test_only_restricts_delivery_to_the_named_recipients(self):
        cfg = types.SimpleNamespace(state_dir="/unused", host="test-host")
        project = rc.ProjectRelease(
            "nexlink", "/unused", target="develop", github="acme/nexlink",
            model="nexlink", staging_handoff="bureau")
        sent = []
        with mock.patch.object(rc, "report_recipients",
                               return_value=["orchestrateur", "pilote"]), \
                mock.patch.object(rc.mail, "send",
                                  side_effect=lambda db, sender, recipient, *a, **k:
                                  (sent.append(recipient), 7)[1]), \
                mock.patch("ameesh.fil.record"):
            delivery = rc.send_report(cfg, object(), project, "corps", {},
                                      also=("bureau",), only=("pilote", "bureau"))
        self.assertEqual(sent, ["pilote", "bureau"])
        self.assertEqual(delivery, {"pilote": True, "bureau": True})


if __name__ == "__main__":
    unittest.main()
