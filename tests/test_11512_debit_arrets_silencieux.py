# SPDX-License-Identifier: AGPL-3.0-only
"""#11512 : `ameesh debit --check` signale trois arrêts silencieux.

Témoins du 30/12 : #11084 resté 2 h `validated` sans ligne `merge_queue`, sa
branche au-delà du gel ; #11458 resté 1 h 30 sous le hold de son porteur, la
réponse attendue arrivée. Chaque cas a son témoin négatif (l'arrêt est dit,
avec le geste et la personne) et ses contre-témoins (rien à dire).
"""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from ameesh import debit, debit_silent

T = 1_800_000_000.0
M = 60.0
SHA = "a" * 40
OTHER = "b" * 40


def item(lot=11084, app="nexlink", target="develop", assignee="dev-a"):
    return {"id": lot, "title": "lot %d" % lot, "app": app,
            "branch_target": target, "assignee": assignee}


def freeze(lot=11084, at=T - 3 * 3600, sha=SHA, mid=1):
    return {"work_item_id": lot, "id": mid, "kind": "frozen", "at_ts": at, "sha": sha}


def verdict(lot=11084, at=T - 2 * 3600, sha=SHA, mid=2):
    return {"work_item_id": lot, "id": mid, "kind": "verdict", "verdict": "ok",
            "at_ts": at, "sha": sha}


def event(state, at, lot=11084, eid=1, note=""):
    return {"work_item_id": lot, "id": eid, "state": state, "at_ts": at, "note": note}


def detect(**kw):
    base = dict(items=[item()], milestones=[], events=[], queue_targets=[],
                pilots={"nexlink": ["pilote-nx"], "ameesh": ["mesh-design"]}, now=T)
    base.update(kw)
    return debit_silent.detect(**base)


class ValidatedStalledTest(unittest.TestCase):
    """(a) validé sans file, sans paquet, ou tête déplacée."""

    def validated(self, **kw):
        kw.setdefault("milestones", [freeze(), verdict()])
        kw.setdefault("events", [event("validated", T - 2 * 3600)])
        kw.setdefault("queue_targets", [("nexlink", "develop")])
        return detect(**kw)

    def test_queue_target_without_queue_row_is_reported_to_the_pilot(self):
        rows = self.validated(queue_rows=[])
        self.assertEqual([r["kind"] for r in rows], ["no_queue"])
        self.assertEqual(rows[0]["who"], "pilote-nx")
        self.assertIn("ameesh work queue add 11084", rows[0]["gesture"])
        self.assertEqual(rows[0]["case"], "a")

    def test_ejected_or_other_head_row_is_no_queue_entry(self):
        for row in ({"work_item_id": 11084, "state": "ejected", "frozen_sha": SHA},
                    {"work_item_id": 11084, "state": "queued", "frozen_sha": OTHER}):
            self.assertEqual([r["kind"] for r in self.validated(queue_rows=[row])],
                             ["no_queue"])

    def test_queued_at_the_frozen_head_is_silent(self):
        row = {"work_item_id": 11084, "state": "queued", "frozen_sha": SHA}
        self.assertEqual(self.validated(queue_rows=[row]), [])

    def test_queue_grace_after_validation(self):
        rows = self.validated(events=[event("validated", T - 10 * M)],
                              milestones=[freeze(at=T - 20 * M), verdict(at=T - 10 * M)])
        self.assertEqual(rows, [])

    def test_default_target_is_the_single_queue_target_of_the_project(self):
        rows = self.validated(items=[item(target=None)])
        self.assertEqual([r["kind"] for r in rows], ["no_queue"])
        self.assertEqual(rows[0]["target"], "develop")

    def test_head_moved_past_the_freeze_is_reported_to_the_assignee(self):
        rows = self.validated(
            queue_rows=[{"work_item_id": 11084, "state": "queued", "frozen_sha": SHA}],
            branch_heads={11084: {"sha": OTHER, "at_ts": T - 30 * M}})
        self.assertEqual([r["kind"] for r in rows], ["head_moved"])
        self.assertEqual(rows[0]["who"], "dev-a")
        self.assertIn("frozen --sha", rows[0]["gesture"])

    def test_head_seen_before_the_freeze_or_equal_is_silent(self):
        queued = [{"work_item_id": 11084, "state": "queued", "frozen_sha": SHA}]
        self.assertEqual(self.validated(
            queue_rows=queued,
            branch_heads={11084: {"sha": OTHER, "at_ts": T - 4 * 3600}}), [])
        self.assertEqual(self.validated(
            queue_rows=queued,
            branch_heads={11084: {"sha": SHA[:12], "at_ts": T - 30 * M}}), [])

    def packet_lot(self, **kw):
        kw.setdefault("items", [item(lot=11418, app="ameesh", target="main")])
        kw.setdefault("milestones", [freeze(lot=11418, at=T - 4 * 3600),
                                     verdict(lot=11418, at=T - 3 * 3600)])
        kw.setdefault("events", [event("validated", T - 3 * 3600, lot=11418)])
        return self.validated(**kw)

    def test_packet_target_without_packet_after_two_hours(self):
        rows = self.packet_lot()
        self.assertEqual([r["kind"] for r in rows], ["no_packet"])
        self.assertEqual(rows[0]["who"], "mesh-design")

    def test_packet_target_carried_or_recent_is_silent(self):
        carrier = {"work_item_id": 11418, "package_id": 11511,
                   "package_state": "build", "frozen_sha": SHA}
        self.assertEqual(self.packet_lot(packets=[carrier]), [])
        self.assertEqual(self.packet_lot(train_packets=[carrier]), [])
        self.assertEqual(self.packet_lot(
            events=[event("validated", T - 90 * M, lot=11418)],
            milestones=[freeze(lot=11418, at=T - 100 * M)]), [])

    def test_finished_carrier_does_not_carry(self):
        carrier = {"work_item_id": 11418, "package_id": 1,
                   "package_state": "merged", "frozen_sha": SHA}
        self.assertEqual([r["kind"] for r in self.packet_lot(packets=[carrier])],
                         ["no_packet"])

    def test_merged_after_freeze_held_or_routed_is_silent(self):
        # témoin réel #8378 : un rafraîchissement de relecture écrit
        # `validated` après la fusion ; le lot est fini.
        merged = {"work_item_id": 11418, "id": 3, "kind": "merged", "at_ts": T - 2 * 3600}
        self.assertEqual(self.packet_lot(milestones=[
            freeze(lot=11418, at=T - 4 * 3600), merged]), [])
        # témoin réel #10979 : sous le hold de son assigné, la cause est dite
        self.assertEqual(self.packet_lot(holds=[{"lot": 11418, "by": "dev-a"}]), [])
        self.assertEqual(self.packet_lot(routed=[11418]), [])
        self.assertEqual(self.packet_lot(qa_rows=[{"lot": 11418, "depends_on": 11400}]), [])

    def test_unreadable_queue_targets_conclude_nothing(self):
        self.assertEqual(self.packet_lot(queue_targets=None), [])


class HoldAnsweredTest(unittest.TestCase):
    """(b) hold du porteur dont la réponse est arrivée."""

    def held(self, cause, **kw):
        hold = {"lot": 11458, "by": "dev-a", "posed_ts": T - 90 * M,
                "since_ts": T - 90 * M, "cause": cause}
        kw.setdefault("items", [item(lot=11458)])
        kw.setdefault("events", [event("build", T - 3 * 3600, lot=11458)])
        kw.setdefault("holds", [hold])
        kw.setdefault("agent_names", ["dev-a", "relais-b", "autre-c"])
        return detect(**kw)

    def test_mail_from_the_named_agent_on_the_lot(self):
        mail = {"id": 273106, "sender": "relais-b", "recipient": "dev-a",
                "work_item_id": 11458, "at_ts": T - 60 * M}
        rows = self.held("hold: attente réponse de relais-b sur le schéma", mails=[mail])
        self.assertEqual([r["kind"] for r in rows], ["hold_answered"])
        self.assertEqual(rows[0]["who"], "dev-a")
        self.assertEqual(rows[0]["answer"]["source"], "mail")
        self.assertIn("unhold:", rows[0]["gesture"])
        self.assertIn("273106", rows[0]["gesture"])

    def test_mail_too_recent_before_the_hold_or_from_someone_else_is_silent(self):
        cause = "hold: attente réponse de relais-b"
        for mail in ({"id": 1, "sender": "relais-b", "work_item_id": 11458,
                      "recipient": "dev-a", "at_ts": T - 10 * M},
                     # B ameesh-cx2 : adressé à un autre intervenant du lot
                     {"id": 5, "sender": "relais-b", "recipient": "autre-c",
                      "work_item_id": 11458, "at_ts": T - 60 * M},
                     {"id": 2, "sender": "relais-b", "work_item_id": 11458,
                      "recipient": "dev-a", "at_ts": T - 100 * M},
                     {"id": 3, "sender": "autre-c", "work_item_id": 11458, "recipient": "dev-a",
                      "at_ts": T - 60 * M},
                     {"id": 4, "sender": "dev-a", "work_item_id": 11458, "recipient": "dev-a",
                      "at_ts": T - 60 * M}):
            self.assertEqual(self.held(cause, mails=[mail]), [], mail)

    def test_closed_decision(self):
        decisions = {4242: {"state": "answered", "closed_ts": T - 30 * M}}
        rows = self.held("hold: attente décision #4242", decisions=decisions,
                         delivered={4242: T - 30 * M})
        self.assertEqual([r["answer"]["source"] for r in rows], ["decision"])
        self.assertEqual(self.held("hold: attente décision #4242",
                                   decisions={4242: {"state": "pending"}}), [])

    def test_prerequisite_lot_delivered(self):
        rows = self.held("hold: attente du prérequis #11400",
                         delivered={11400: T - 20 * M})
        self.assertEqual([r["answer"]["ref"] for r in rows], [11400])
        self.assertEqual(self.held("hold: attente du prérequis #11400",
                                   delivered={}), [])

    def test_hold_of_someone_else_or_lot_not_in_build_is_silent(self):
        delivered = {11400: T - 20 * M}
        self.assertEqual(self.held("hold: #11400", delivered=delivered, holds=[
            {"lot": 11458, "by": "pilote-nx", "posed_ts": T - 90 * M,
             "cause": "hold: #11400"}]), [])
        self.assertEqual(self.held("hold: #11400", delivered=delivered,
                                   events=[event("qa", T - 3 * 3600, lot=11458)]), [])


class QaNoVerdictTest(unittest.TestCase):
    """(c) qa sans verdict sur le dernier gel depuis 75 min."""

    def qa(self, **kw):
        kw.setdefault("items", [item(lot=11439)])
        kw.setdefault("milestones", [freeze(lot=11439, at=T - 80 * M)])
        kw.setdefault("events", [event("qa", T - 80 * M, lot=11439)])
        kw.setdefault("qa_rows", [{"lot": 11439, "pending_reviewers": ["codex1"]}])
        return detect(**kw)

    def test_qa_without_verdict_after_75_min_names_the_reviewer(self):
        rows = self.qa()
        self.assertEqual([r["kind"] for r in rows], ["qa_no_verdict"])
        self.assertEqual(rows[0]["who"], "codex1")
        self.assertEqual(rows[0]["case"], "c")

    def test_without_designated_reviewer_the_pilot_designates(self):
        rows = self.qa(qa_rows=[])
        self.assertEqual(rows[0]["who"], "pilote-nx")
        self.assertIn("ameesh work reviewer 11439", rows[0]["gesture"])

    def test_verdict_on_the_freeze_recent_freeze_or_hold_is_silent(self):
        self.assertEqual(self.qa(milestones=[
            freeze(lot=11439, at=T - 80 * M),
            {"work_item_id": 11439, "id": 2, "kind": "verdict", "verdict": "B",
             "at_ts": T - 5 * M, "sha": SHA}]), [])
        self.assertEqual(self.qa(milestones=[freeze(lot=11439, at=T - 60 * M)],
                                 events=[event("qa", T - 60 * M, lot=11439)]), [])
        self.assertEqual(self.qa(holds=[{"lot": 11439, "by": "dev-a"}]), [])

    def test_verdict_on_an_older_freeze_does_not_count(self):
        rows = self.qa(milestones=[
            freeze(lot=11439, at=T - 3 * 3600, sha=OTHER, mid=1),
            {"work_item_id": 11439, "id": 2, "kind": "verdict", "verdict": "ok",
             "at_ts": T - 2 * 3600, "sha": OTHER},
            freeze(lot=11439, at=T - 80 * M, mid=3)])
        self.assertEqual([r["kind"] for r in rows], ["qa_no_verdict"])


class CheckTest(unittest.TestCase):
    def _main(self, stops):
        report = {"totals": {"slow_waits": 0, "capacity_alerts": 0,
                             "silent_stops": stops}}
        with mock.patch.object(debit, "read", return_value=report), \
                mock.patch("ameesh.config.load"), \
                mock.patch("ameesh.db.connect", return_value=mock.Mock()), \
                mock.patch("ameesh.db.require_schema"), \
                mock.patch.object(debit, "format_text", return_value=""), \
                redirect_stdout(io.StringIO()):
            return debit.main(["--check"])

    def test_check_exits_two_on_a_silent_stop(self):
        self.assertEqual(self._main(1), 2)

    def test_check_exits_zero_without_one(self):
        self.assertEqual(self._main(0), 0)

    def test_text_lists_the_stop_with_its_gesture(self):
        lines = debit_silent.format_lines([{
            "lot": 11084, "kind": "no_queue", "age_s": 7200, "who": "pilote-nx",
            "gesture": "le mettre en file"}])
        self.assertIn("#11084 no_queue (120 min) · pilote-nx : le mettre en file",
                      "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
