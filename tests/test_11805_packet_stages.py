# SPDX-License-Identifier: AGPL-3.0-only
"""#11805 — veille d'âge des étapes de paquet : mesure, escalade et garde canon."""
from __future__ import annotations

import types
import unittest
from unittest import mock

from ameesh import mechanics, packet_stages, storage, work
from ameesh.mechanics import PacketStages

NOW = 1_800_000_000.0
A = "a" * 40
B = "b" * 40
C = "c" * 40
D = "d" * 40

MECHANICS = """schema: ameesh-mechanics/1
timezone: Europe/Paris
cutoffs: ["11:00", "23:00"]
build:
  max_in_build: 2
ci:
  packet: full
  incident_label: ci-full
  environment_red: does_not_block
  faulty_lot: removed_without_new_review
reviews:
  families: [claude, codex, deepseek]
  exclude_author_family: true
  distinct_families: true
merge:
  named_fire: false
  repeat_freeze: false
  on_green_packet: true
  post_merge_red: forward_or_revert
projects: {}
"""

BLOCK = {
    "ready_without_packet_seconds": 1800,
    "composed_without_executor_seconds": 900,
    "freeze_not_head_seconds": 1800,
    "green_without_merge_seconds": 900,
}

THRESHOLDS = {
    "ready_without_packet": 100.0,
    "composed_without_executor": 100.0,
    "freeze_not_head": 100.0,
    "green_without_merge": 100.0,
}


def watch():
    return types.SimpleNamespace(name="ameesh", app="ameesh", target="main",
                                 notify=("composer", "pilot"), repo="")


class CanonBlockTest(unittest.TestCase):
    def test_block_absent_is_none_and_present_is_compiled(self):
        absent = mechanics.compile_document(MECHANICS)
        self.assertIsNone(absent.packet_stages)
        text = MECHANICS + "packet_stages:\n" + "".join(
            "  %s: %d\n" % (key, value) for key, value in BLOCK.items())
        compiled = mechanics.compile_document(text)
        self.assertEqual(compiled.packet_stages, PacketStages(**BLOCK))
        self.assertEqual(compiled.to_dict()["packet_stages"], BLOCK)

    def test_malformed_block_is_refused(self):
        for body in (
                "  ready_without_packet_seconds: 1800\n",
                "".join("  %s: %d\n" % (k, v) for k, v in BLOCK.items())
                .replace("  green_without_merge_seconds: 900\n",
                         "  green_without_merge_seconds: 0\n"),
                "".join("  %s: %d\n" % (k, v) for k, v in BLOCK.items())
                + "  oops: 1\n"):
            with self.subTest(body=body), self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(MECHANICS + "packet_stages:\n" + body)


class InspectTest(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.carriers = {}
        self.details = {}
        self.ready_rows = []
        self.carrier_members = []
        self.ready_members = []
        self.ready_since = {}
        self.runs = {}
        self.held = set()
        self.pilots = {"pilot"}
        self.auto_merge_notes = []

    def rows(self, state, assignee, limit):
        if state == "validated":
            return list(self.ready_rows)
        return [row for row in self.carriers.values() if row.get("state") == state]

    def test_the_four_stages_are_measured_with_their_thresholds(self):
        self.ready_rows = [
            {"id": 10, "app": "ameesh", "state": "validated", "type": "evolution",
             "branch": "lot/10-x", "updated_ts": self.now - 130},
        ]
        self.ready_since = {10: self.now - 130}
        self.carriers = {
            20: {"id": 20, "app": "ameesh", "state": "intake",
                 "branch": "integration/paquet-h-20270102-01", "source": "paquet-horaire"},
            21: {"id": 21, "app": "ameesh", "state": "intake",
                 "branch": "integration/paquet-h-20270102-02", "source": "paquet-horaire"},
            22: {"id": 22, "app": "ameesh", "state": "intake",
                 "branch": "integration/paquet-h-20270102-03", "source": "paquet-horaire"},
        }
        self.details = {
            20: {"id": 20, "app": "ameesh", "state": "intake", "assignee": "pilot",
                 "started_ts": None, "delegated_by": None, "frozen_sha": "",
                 "branch_head": "", "branch_head_ts": None, "frozen_at": None,
                 "source": "paquet-horaire",
                 "branch": "integration/paquet-h-20270102-01"},
            21: {"id": 21, "app": "ameesh", "state": "intake", "assignee": "exec",
                 "started_ts": self.now - 5000, "delegated_by": None,
                 "frozen_sha": A, "frozen_at": self.now - 500,
                 "branch_head": B, "branch_head_ts": self.now - 140,
                 "source": "paquet-horaire",
                 "branch": "integration/paquet-h-20270102-02"},
            22: {"id": 22, "app": "ameesh", "state": "intake", "assignee": "exec",
                 "started_ts": self.now - 5000, "delegated_by": None,
                 "frozen_sha": A, "frozen_at": self.now - 500,
                 "branch_head": A, "branch_head_ts": self.now - 500,
                 "source": "paquet-horaire",
                 "branch": "integration/paquet-h-20270102-03"},
        }
        self.carrier_members = [
            {"package_id": 20, "work_item_id": 11, "recorded_ts": self.now - 130,
             "frozen_sha": C, "head_sha": A},
            {"package_id": 21, "work_item_id": 12, "recorded_ts": self.now - 900,
             "frozen_sha": C, "head_sha": A},
            {"package_id": 22, "work_item_id": 13, "recorded_ts": self.now - 900,
             "frozen_sha": C, "head_sha": A},
        ]
        member_details = {
            12: {"id": 12, "frozen_sha": D},
            13: {"id": 13, "frozen_sha": C},
        }
        self.runs = {22: [
            {"workflow": "tests", "head_sha": A, "status": "success",
             "run_id": 2, "run_attempt": 1, "concluded_ts": self.now - 150,
             "superseded_by": None, "event": "push"},
            {"workflow": "tests", "head_sha": A, "status": "failure",
             "run_id": 1, "run_attempt": 1, "concluded_ts": self.now - 400,
             "superseded_by": "2", "event": "push"},
        ]}

        def memberships(db, *, item_ids=None, package_ids=None):
            if package_ids is not None:
                return [m for m in self.carrier_members if m["package_id"] in package_ids]
            return [m for m in self.ready_members if m["work_item_id"] in item_ids]

        store = types.SimpleNamespace(
            work=types.SimpleNamespace(items=self.rows),
            ci=types.SimpleNamespace(for_lot=lambda lot, limit: self.runs.get(int(lot), ())),
        )
        with mock.patch("ameesh.storage.of", return_value=store), \
                mock.patch.object(packet_stages, "_held_ids", return_value=set()), \
                mock.patch.object(packet_stages, "_pilots", return_value={"pilot"}), \
                mock.patch.object(packet_stages, "_merged", return_value=False), \
                mock.patch.object(packet_stages.work, "get",
                                  side_effect=lambda db, ident: self.details.get(
                                      int(ident), member_details.get(int(ident)))), \
                mock.patch.object(packet_stages.work, "milestones", return_value=[]), \
                mock.patch.object(packet_stages.work, "events_noted", return_value=[]), \
                mock.patch("ameesh.packet_watch.ready_since",
                           side_effect=lambda db, ids: self.ready_since), \
                mock.patch("ameesh.packet_link.memberships", side_effect=memberships):
            found = packet_stages.inspect(None, object(), watch(), THRESHOLDS, now=self.now)

        by_stage = {f.stage: f for f in found}
        self.assertEqual(set(by_stage), {
            "ready_without_packet", "composed_without_executor",
            "freeze_not_head", "green_without_merge"})
        self.assertEqual(by_stage["ready_without_packet"].subject, 10)
        self.assertEqual(by_stage["ready_without_packet"].level, 1)
        self.assertEqual(by_stage["composed_without_executor"].subject, 20)
        self.assertEqual(by_stage["composed_without_executor"].level, 1)
        self.assertEqual(by_stage["freeze_not_head"].subject, 21)
        self.assertEqual(by_stage["freeze_not_head"].blocking, 12)
        self.assertTrue(by_stage["freeze_not_head"].recomposable)
        self.assertEqual(by_stage["green_without_merge"].subject, 22)
        self.assertEqual(by_stage["green_without_merge"].level, 1)
        self.assertAlmostEqual(by_stage["green_without_merge"].age_s, 150.0)

    def test_held_other_app_future_wake_and_designated_executor_are_silent(self):
        self.ready_rows = [
            {"id": 10, "app": "ameesh", "state": "validated", "type": "evolution",
             "branch": "lot/10-x", "updated_ts": self.now - 500},
            {"id": 11, "app": "nexlink", "state": "validated", "type": "evolution",
             "branch": "lot/11-x", "updated_ts": self.now - 500},
            {"id": 12, "app": "ameesh", "state": "validated", "type": "evolution",
             "branch": "lot/12-x", "updated_ts": self.now - 500},
            {"id": 13, "app": "ameesh", "state": "validated", "type": "evolution",
             "branch": "lot/13-x", "updated_ts": self.now - 500,
             "wake_ts": self.now + 1000},
        ]
        self.ready_since = {i: self.now - 500 for i in (10, 11, 12, 13)}
        self.carriers = {
            20: {"id": 20, "app": "ameesh", "state": "intake",
                 "branch": "integration/paquet-h-20270102-01", "source": "paquet-horaire"},
        }
        self.details = {
            20: {"id": 20, "app": "ameesh", "state": "intake", "assignee": "exec",
                 "started_ts": None, "delegated_by": None, "frozen_sha": "",
                 "branch_head": "", "branch_head_ts": None, "frozen_at": None,
                 "source": "paquet-horaire",
                 "branch": "integration/paquet-h-20270102-01"},
        }
        self.carrier_members = [
            {"package_id": 20, "work_item_id": 11, "recorded_ts": self.now - 500,
             "frozen_sha": C, "head_sha": A},
        ]
        store = types.SimpleNamespace(
            work=types.SimpleNamespace(items=self.rows), ci=None)
        with mock.patch("ameesh.storage.of", return_value=store), \
                mock.patch.object(packet_stages, "_held_ids", return_value={10, 12}), \
                mock.patch.object(packet_stages, "_pilots", return_value={"pilot"}), \
                mock.patch.object(packet_stages, "_merged", return_value=False), \
                mock.patch.object(packet_stages.work, "get",
                                  side_effect=lambda db, ident: self.details.get(int(ident))), \
                mock.patch("ameesh.packet_watch.ready_since", side_effect=lambda db, ids: self.ready_since), \
                mock.patch("ameesh.packet_link.memberships", return_value=self.carrier_members):
            found = packet_stages.inspect(None, object(), watch(), THRESHOLDS, now=self.now)
        self.assertEqual(found, [])

    def test_auto_merge_held_mark_names_the_blocking_member(self):
        events = [{"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                           "#13 review missing" % A, "created_ts": 110.0}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=events):
            self.assertEqual(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 100.0), 13)
        with mock.patch.object(packet_stages.work, "events_noted", return_value=[]):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 100.0))

    def test_auto_merge_blocking_is_bounded_to_current_freeze_and_last_state(self):
        # Un held d'un gel antérieur ne bloque pas le gel courant.
        old = [{"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                        "#13 review missing" % B, "created_ts": 110.0}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=old):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 100.0))
        # Le dernier état pertinent fait foi : un réarmement efface le held.
        rearmed = old + [
            {"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                     "#13 review missing" % A, "created_ts": 110.0},
            {"note": "auto-merge armed repo=x/y pr=4 sha=%s base=main "
                     "required=tests" % A, "created_ts": 120.0}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=rearmed):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 100.0))
        # Un dernier held sans membre nommé n'accuse pas un ancien membre.
        reheld = old + [
            {"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                     "#13 review missing" % A, "created_ts": 110.0},
            {"note": "auto-merge not-armed repo=x/y pr=4 sha=%s — "
                     "another cause" % A, "created_ts": 120.0}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=reheld):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 100.0))
        # Le dernier état courant nommant un membre le désigne.
        current = old + [
            {"note": "auto-merge not-armed repo=x/y pr=4 sha=%s — "
                     "blocked by #12" % A, "created_ts": 110.0}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=current):
            self.assertEqual(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 100.0), 12)

    def test_auto_merge_blocking_is_bounded_to_freeze_episode_on_same_sha(self):
        # Regel sur le même SHA : un held antérieur au gel courant reste le
        # dernier état pour cette tête mais ne prouve aucun blocage de
        # l'épisode courant.
        old = [{"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                        "#13 review missing" % A, "created_ts": 100.0}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=old):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 200.0))
        # Un held postérieur au regel nomme le bloquant courant.
        fresh = old + [
            {"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                     "#12 review missing" % A, "created_ts": 210.0}]
        with mock.patch.object(packet_stages.work, "events_noted",
                               return_value=fresh) as noted:
            self.assertEqual(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 200.0), 12)
            self.assertEqual(noted.call_args.args[3], 200.0)
        # Date de gel ou de marque illisible : aucun bloquant inventé (doute
        # escaladé au pilote par l'appelant).
        with mock.patch.object(packet_stages.work, "events_noted", return_value=fresh):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, None))
        undated = [{"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                            "#12 review missing" % A}]
        with mock.patch.object(packet_stages.work, "events_noted", return_value=undated):
            self.assertIsNone(
                packet_stages._auto_merge_blocking(None, 22, {12, 13}, A, 200.0))

    def test_refreeze_same_sha_ignores_held_before_current_freeze(self):
        self.ready_rows = []
        self.carriers = {
            22: {"id": 22, "app": "ameesh", "state": "intake",
                 "branch": "integration/paquet-h-20270102-03",
                 "source": "paquet-horaire"},
        }
        self.details = {
            22: {"id": 22, "app": "ameesh", "state": "intake", "assignee": "exec",
                 "started_ts": self.now - 5000, "delegated_by": None,
                 "frozen_sha": A, "frozen_at": self.now - 200,
                 "branch_head": A, "branch_head_ts": self.now - 200,
                 "source": "paquet-horaire",
                 "branch": "integration/paquet-h-20270102-03"},
        }
        self.carrier_members = [
            {"package_id": 22, "work_item_id": 13, "recorded_ts": self.now - 900,
             "frozen_sha": C, "head_sha": A}]
        self.runs = {22: [
            {"workflow": "tests", "head_sha": A, "status": "success",
             "run_id": 2, "run_attempt": 1, "concluded_ts": self.now - 400,
             "superseded_by": None, "event": "push"}]}
        old_held = [{"note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                             "#13 review missing" % A,
                     "created_ts": self.now - 300}]
        store = types.SimpleNamespace(
            work=types.SimpleNamespace(items=self.rows),
            ci=types.SimpleNamespace(
                for_lot=lambda lot, limit: self.runs.get(int(lot), ())),
        )

        def run(events):
            with mock.patch("ameesh.storage.of", return_value=store), \
                    mock.patch.object(packet_stages, "_pilots", return_value={"pilot"}), \
                    mock.patch.object(packet_stages, "_merged", return_value=False), \
                    mock.patch.object(packet_stages.work, "get",
                                      side_effect=lambda db, ident: self.details.get(int(ident))), \
                    mock.patch.object(packet_stages.work, "events_noted",
                                      return_value=events), \
                    mock.patch("ameesh.packet_watch.ready_since",
                               side_effect=lambda db, ids: self.ready_since), \
                    mock.patch("ameesh.packet_link.memberships",
                               return_value=self.carrier_members):
                found = packet_stages.inspect(None, object(), watch(), THRESHOLDS,
                                              now=self.now)
            return {f.stage: f for f in found}.get("green_without_merge")

        before = run(old_held)
        self.assertIsNotNone(before)
        self.assertEqual(before.level, 3)
        self.assertIsNone(before.blocking)
        self.assertFalse(before.recomposable)
        after = run(old_held + [{
            "note": "auto-merge held repo=x/y pr=4 sha=%s base=main — "
                    "#13 review missing" % A,
            "created_ts": self.now - 100}])
        self.assertIsNotNone(after)
        self.assertEqual(after.blocking, 13)
        self.assertTrue(after.recomposable)

    def test_green_counts_the_pr_suite_of_a_covered_packet(self):
        # tête couverte par sa PR : la suite part en `pull_request`, le
        # portier poussé finit vert sans tests ; le vert est le plus tardif.
        runs = [{"workflow": "paquet", "head_sha": A, "status": "success",
                 "run_id": 3, "run_attempt": 1, "concluded_ts": 100.0,
                 "superseded_by": None, "event": "push"},
                {"workflow": "tests", "head_sha": A, "status": "success",
                 "run_id": 4, "run_attempt": 1, "concluded_ts": 900.0,
                 "superseded_by": None, "event": "pull_request"}]
        store = types.SimpleNamespace(ci=types.SimpleNamespace(
            for_lot=lambda lot, limit: runs))
        with mock.patch("ameesh.storage.of", return_value=store):
            self.assertEqual(packet_stages._green_at(None, 22, A), 900.0)
            runs[1] = dict(runs[1], status="failure")
            self.assertIsNone(packet_stages._green_at(None, 22, A))

    def test_not_green_or_stale_freeze_head_do_not_fire_green(self):
        self.ready_rows = []
        self.carriers = {
            22: {"id": 22, "app": "ameesh", "state": "intake",
                 "branch": "integration/paquet-h-20270102-03", "source": "paquet-horaire"},
        }
        self.details = {
            22: {"id": 22, "app": "ameesh", "state": "intake", "assignee": "exec",
                 "started_ts": self.now - 5000, "delegated_by": None,
                 "frozen_sha": A, "frozen_at": self.now - 500,
                 "branch_head": A, "branch_head_ts": self.now - 500,
                 "source": "paquet-horaire",
                 "branch": "integration/paquet-h-20270102-03"},
        }
        self.carrier_members = [
            {"package_id": 22, "work_item_id": 13, "recorded_ts": self.now - 900,
             "frozen_sha": C, "head_sha": A}]
        for runs in (
                [{"workflow": "tests", "head_sha": A, "status": "failure",
                  "run_id": 2, "run_attempt": 1, "concluded_ts": self.now - 50,
                  "superseded_by": None, "event": "push"}],
                [{"workflow": "tests", "head_sha": A, "status": "running",
                  "run_id": 2, "run_attempt": 1, "concluded_ts": None,
                  "superseded_by": None, "event": "push"}],
                [{"workflow": "tests", "head_sha": B, "status": "success",
                  "run_id": 2, "run_attempt": 1, "concluded_ts": self.now - 50,
                  "superseded_by": None, "event": "push"}],
                # portier poussé vert sans tests, suite de la PR en cours
                [{"workflow": "paquet", "head_sha": A, "status": "success",
                  "run_id": 3, "run_attempt": 1, "concluded_ts": self.now - 400,
                  "superseded_by": None, "event": "push"},
                 {"workflow": "tests", "head_sha": A, "status": "running",
                  "run_id": 4, "run_attempt": 1, "concluded_ts": None,
                  "superseded_by": None, "event": "pull_request"}]):
            self.runs = {22: runs}
            store = types.SimpleNamespace(
                work=types.SimpleNamespace(items=self.rows),
                ci=types.SimpleNamespace(for_lot=lambda lot, limit: self.runs.get(int(lot), ())),
            )
            with mock.patch("ameesh.storage.of", return_value=store), \
                    mock.patch.object(packet_stages, "_pilots", return_value={"pilot"}), \
                    mock.patch.object(packet_stages, "_merged", return_value=False), \
                    mock.patch.object(packet_stages.work, "get",
                                      side_effect=lambda db, ident: self.details.get(int(ident))), \
                    mock.patch("ameesh.packet_link.memberships",
                               return_value=self.carrier_members):
                found = packet_stages.inspect(None, object(), watch(), THRESHOLDS, now=self.now)
            self.assertEqual(found, [])


class EscalateTest(unittest.TestCase):
    def setUp(self):
        self.notes = []
        self.sent = []
        self.assigned = []
        self.recomposed = []
        self.note_patch = mock.patch.object(
            packet_stages.work, "note",
            side_effect=lambda db, lot, text, actor="": self.notes.append(
                (int(lot), text, actor)))
        self.events_patch = mock.patch.object(
            packet_stages.work, "events_noted",
            side_effect=lambda db, lot, prefix, since: [
                {"note": text} for ident, text, _actor in self.notes
                if ident == int(lot) and text.startswith(prefix)])
        self.note_patch.start()
        self.events_patch.start()
        self.addCleanup(self.note_patch.stop)
        self.addCleanup(self.events_patch.stop)

    def send(self, recipient, body, data, subject):
        self.sent.append((recipient, body, data, subject))

    def assign(self, carrier, new, current, finding):
        self.assigned.append((carrier, new, current, finding))

    def recompose(self, carrier, blocking, expect_head, reason):
        self.recomposed.append((carrier, blocking, expect_head, reason))
        return "unit packet-recompose"

    def finding(self, **kw):
        base = dict(stage="ready_without_packet", subject=10, carrier=None,
                    blocking=None, anchor="r1", since_ts=NOW - 500,
                    age_s=500.0, threshold_s=100.0, level=2,
                    executor="composer", current="", recomposable=False,
                    frozen_sha="")
        base.update(kw)
        return packet_stages.Finding(**base)

    def test_level1_reminds_once_and_journals_at_the_subject(self):
        f = self.finding(level=1)
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     send=self.send, notes={})
        self.assertEqual(out["action"], "reminded")
        self.assertEqual([to for to, *_ in self.sent], ["composer"])
        self.assertTrue(self.sent[0][2]["urgent"])
        self.assertEqual(self.notes[0][0], 10)
        self.assertIn("packet-age: ready_without_packet level=1", self.notes[0][1])
        # second pass: already handled, no second mail
        again = packet_stages.escalate(None, object(), watch(), f, now=NOW + 10,
                                       send=self.send, notes={})
        self.assertEqual(again["action"], "already-handled")
        self.assertEqual(len(self.sent), 1)

    def test_level2_reassigns_carrier_to_idle_agent(self):
        f = self.finding(stage="composed_without_executor", subject=20, carrier=20,
                         anchor="c1", executor="pilot", current="pilot")
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     send=self.send, assign=self.assign,
                                     idle=lambda: ["exec-2"], notes={})
        self.assertEqual(out["action"], "reassigned")
        self.assertEqual(self.assigned, [(20, "exec-2", "pilot", f)])
        self.assertEqual([to for to, *_ in self.sent], ["exec-2"])
        self.assertEqual(self.notes[0][0], 20)
        self.assertIn("level=2", self.notes[0][1])

    def test_level2_without_carrier_asks_the_pilot_for_another_composer(self):
        f = self.finding(level=2)
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     send=self.send, notes={})
        self.assertEqual(out["action"], "escalated")
        self.assertEqual([to for to, *_ in self.sent], ["pilot"])
        self.assertEqual(self.notes[0][0], 10)

    def test_level2_without_idle_agent_defers_without_note(self):
        f = self.finding(stage="composed_without_executor", subject=20, carrier=20,
                         anchor="c1", executor="pilot", current="pilot")
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     send=self.send, assign=self.assign,
                                     idle=lambda: [], notes={})
        self.assertEqual(out["action"], "deferred")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.notes, [])

    def test_level3_excludes_blocking_member_of_hourly_carrier(self):
        f = self.finding(stage="freeze_not_head", subject=21, carrier=21,
                         blocking=12, anchor="f1", executor="exec", current="exec",
                         recomposable=True, frozen_sha=A, level=3)
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     send=self.send, recompose=self.recompose,
                                     notes={})
        self.assertEqual(out["action"], "excluded")
        self.assertEqual(len(self.recomposed), 1)
        carrier, blocking, head, reason = self.recomposed[0]
        self.assertEqual((carrier, blocking, head), (21, 12, A))
        self.assertIn("level=3", reason)
        self.assertEqual(self.notes[0][0], 21)
        self.assertIn("excluded #12", self.notes[0][1])

    def test_level3_without_blocking_member_fails_closed_to_pilot(self):
        f = self.finding(stage="composed_without_executor", subject=20, carrier=20,
                         anchor="c1", level=3)
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     send=self.send, notes={})
        self.assertEqual(out["action"], "escalated")
        self.assertIn("no blocking member", out["reason"])
        self.assertEqual([to for to, *_ in self.sent], ["pilot"])
        self.assertIn("level=3", self.notes[0][1])

    def test_dry_run_writes_nothing(self):
        f = self.finding(stage="freeze_not_head", subject=21, carrier=21,
                         blocking=12, anchor="f1", recomposable=True,
                         frozen_sha=A, level=3)
        out = packet_stages.escalate(None, object(), watch(), f, now=NOW,
                                     dry_run=True, send=self.send,
                                     recompose=self.recompose, notes={})
        self.assertEqual(out["action"], "would-exclude")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.recomposed, [])
        self.assertEqual(self.notes, [])

    def test_watch_is_disabled_without_canon_block(self):
        rules = types.SimpleNamespace(packet_stages=None)
        self.assertEqual(packet_stages.watch(None, object(), watch(), rules,
                                             now=NOW), [])


class TickIntegrationTest(unittest.TestCase):
    def test_packet_watch_tick_runs_stage_watch_with_compiled_rules(self):
        import tempfile
        from tests.test_2601_packet_watch import cfg_with, Hourly
        from ameesh import packet_watch

        rules = Hourly()
        rules.packet_stages = PacketStages(**BLOCK)
        stage_result = {"project": "ameesh", "result": "packet-stage-ready_without_packet",
                        "action": "reminded"}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_with(tmp)
            with mock.patch.object(packet_watch, "check",
                                   return_value={"project": "ameesh",
                                                 "result": "nothing-ready"}), \
                    mock.patch.object(packet_watch, "_auto_merge", return_value=[]), \
                    mock.patch("ameesh.packet_stages.watch",
                               return_value=[stage_result]) as stage_watch:
                results = packet_watch.tick(cfg, object(), now=NOW,
                                            rules_of=lambda name: rules)
        self.assertIn(stage_result, results)
        stage_watch.assert_called_once()
        self.assertIs(stage_watch.call_args.args[3], rules)


if __name__ == "__main__":
    unittest.main()
