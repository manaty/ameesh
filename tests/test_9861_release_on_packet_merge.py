# SPDX-License-Identifier: AGPL-3.0-only
"""#9861 (décision owner #244975 a) : release au fil des paquets.

`release.trigger: packet-merge` remplace les coupures à heure fixe : la
release part quand la tête de la cible porte une fusion de paquet non publiée,
verte, sans paquet qui tient le bail de la cible et après le délai
`release.debounce_seconds` sans nouvelle fusion. Une tête rouge ou en cours
attend sa CI, jamais une release d'un vert plus ancien ; rien n'est « manqué ».
"""
from __future__ import annotations

import fcntl
import os
import types
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

from ameesh import harness_adoption, mechanics, release_cutoff, stable_channel, staging_pending
from tests import test_2448_release_cutoff as base
from tests.test_2448_release_cutoff import ReleaseFixtureMixin, _paris

PACKET_MECHANICS = (base.MECHANICS.replace('cutoffs: ["11:00", "23:00"]\n', "")
                    + "release:\n  trigger: packet-merge\n  debounce_seconds: 300\n")


class MechanicsTriggerTest(unittest.TestCase):

    def test_packet_merge_makes_cutoffs_optional(self):
        document = mechanics.compile_document(PACKET_MECHANICS)
        self.assertEqual(document.cutoffs, ())
        self.assertEqual(document.release_trigger, "packet-merge")
        self.assertEqual(document.release_debounce_seconds, 300)
        self.assertEqual(document.to_dict()["release"],
                         {"trigger": "packet-merge", "debounce_seconds": 300})

    def test_a_document_without_the_block_compiles_as_before(self):
        document = mechanics.compile_document(base.MECHANICS)
        self.assertEqual(document.release_trigger, "cutoffs")
        self.assertIsNone(document.release_debounce_seconds)
        self.assertNotIn("release", document.to_dict())

    def test_neither_cutoffs_nor_packet_trigger_is_refused(self):
        without = base.MECHANICS.replace('cutoffs: ["11:00", "23:00"]\n', "")
        with self.assertRaisesRegex(mechanics.MechanicsError, "cutoffs"):
            mechanics.compile_document(without)
        with self.assertRaisesRegex(mechanics.MechanicsError, "cutoffs"):
            mechanics.compile_document(
                without + "release:\n  trigger: cutoffs\n  debounce_seconds: 0\n")

    def test_a_malformed_block_is_refused(self):
        for block in ("release:\n  trigger: hourly\n  debounce_seconds: 0\n",
                      "release:\n  trigger: packet-merge\n  debounce_seconds: -1\n",
                      "release:\n  trigger: packet-merge\n",
                      "release:\n  trigger: packet-merge\n  debounce_seconds: 0\n"
                      "  window: 3\n"):
            with self.subTest(block=block), self.assertRaises(mechanics.MechanicsError):
                mechanics.compile_document(base.MECHANICS + block)


class PacketRulesTest(unittest.TestCase):

    def rules(self, **extra):
        values = dict(on_packet_merge=True, release_debounce_seconds=300, cutoffs=(),
                      packet_cutoffs=(), staging=mechanics.Staging(3, 1200, 600),
                      zone=lambda: ZoneInfo("Europe/Paris"),
                      cutoffs_on=lambda day: ())
        values.update(extra)
        return types.SimpleNamespace(**values)

    def test_due_follows_the_slot_and_the_debounce(self):
        rules = self.rules()
        slot = (_paris(10), "paquet #100")
        self.assertIsNone(release_cutoff.due(rules, _paris(10, 4), {}, slot=slot))
        self.assertEqual(release_cutoff.due(rules, _paris(10, 5), {}, slot=slot),
                         {"at": _paris(10), "label": "paquet #100", "missed": False})
        # never missed, however late
        self.assertFalse(release_cutoff.due(rules, _paris(23), {}, slot=slot)["missed"])
        self.assertIsNone(release_cutoff.due(rules, _paris(11), {"last_cutoff": _paris(10)},
                                             slot=slot))
        self.assertIsNone(release_cutoff.due(rules, _paris(11), {}, slot=(0.0, "")))

    def test_staging_window_is_closed_only_during_a_release(self):
        cfg = types.SimpleNamespace(state_dir=self.enterContext(
            __import__("tempfile").TemporaryDirectory()))
        rules = self.rules()
        self.assertTrue(staging_pending._window(rules, _paris(22, 55), cfg)["window_ok"])
        lock = os.path.join(cfg.state_dir, "release", "release.lock")
        os.makedirs(os.path.dirname(lock))
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        report = staging_pending._window(rules, _paris(22, 55), cfg)
        self.assertTrue(report["release_in_progress"])
        self.assertFalse(report["window_ok"])
        self.assertEqual(harness_adoption._cutoff_seconds(cfg, "ameesh", _paris(10), rules),
                         0.0)
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(harness_adoption._cutoff_seconds(cfg, "ameesh", _paris(10), rules),
                         float("inf"))

    def test_stable_week_is_designated_at_the_start_of_monday(self):
        at = stable_channel.designation_at(self.rules(), "2026-W43")
        self.assertEqual(at, datetime(2026, 10, 19, tzinfo=ZoneInfo("Europe/Paris"))
                         .timestamp())


class PacketMergeReleaseTest(ReleaseFixtureMixin, unittest.TestCase):

    def setUp(self):
        patch = mock.patch.object(base, "MECHANICS", PACKET_MECHANICS)
        patch.start()
        super().setUp()
        patch.stop()
        self.base_sha = self.git(self.seed, "rev-parse", "v1.11.7^{commit}")

    def run_tick(self, now, *, reading=None, green=None, db=None):
        reading = {"green": True} if reading is None else reading
        with mock.patch.dict(os.environ,
                             {"GIT_COMMITTER_DATE": "2026-10-18T10:20:00+0200"}), \
                mock.patch.object(release_cutoff, "ci_reading", return_value=reading), \
                mock.patch.object(release_cutoff, "last_green",
                                  return_value=green or self.head), \
                mock.patch.object(release_cutoff, "tree_green", return_value=None):
            return release_cutoff.execute(self.cfg, db, self.project, now=now)

    def remote_head(self):
        self.git(self.clone, "fetch", "-q", "origin")
        return self.git(self.clone, "rev-parse", "origin/main")

    def merge_packet(self, number, branch, at):
        stamp = datetime.fromtimestamp(at, ZoneInfo("Europe/Paris")).isoformat()
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": stamp}):
            self.git(self.seed, "checkout", "-qb", branch)
            self.write("reviews/%s.md" % branch.replace("/", "-"),
                       base.MANIFEST.replace("integration/paquet-h-test", branch)
                       .replace("#2000", "#3000"))
            self.write("%s.txt" % number, "x\n")
            self.commit("paquet %s" % number)
            self.git(self.seed, "checkout", "-q", "main")
            self.git(self.seed, "merge", "--no-ff", "-q", branch, "-m",
                     "Merge pull request #%d from manaty/%s\n\nPaquet %s (#3000)"
                     % (number, branch, branch))
        self.head = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", "-q", "origin", "main")

    def test_a_green_packet_merge_is_released_after_the_debounce(self):
        waiting = self.run_tick(_paris(10, 2))
        self.assertEqual(waiting["result"], "debounce", waiting)
        self.assertEqual(waiting["resume_at"], _paris(10, 5))
        self.assertEqual(self.remote_head(), self.head)
        report = self.run_tick(_paris(10, 6))
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(report["version"], "1.11.8")
        self.assertEqual(report["label"], "paquet #100")
        self.assertEqual(report["cutoff_at"], _paris(10))
        state = release_cutoff.load_state(self.cfg)["projects"]["ameesh"]
        self.assertEqual(state["last_cutoff"], _paris(10))

    def test_nothing_without_a_new_packet_merge(self):
        first = self.run_tick(_paris(10, 6))
        self.assertEqual(first["result"], "released", first)
        again = self.run_tick(_paris(10, 30))
        self.assertEqual(again["result"], "already-recorded", again)
        # another host, without the local state: the merge is inside the tag
        os.unlink(release_cutoff.state_path(self.cfg))
        later = self.run_tick(_paris(12))
        self.assertEqual(later["result"], "already-released", later)
        self.assertEqual(later["tag"], "v1.11.8")
        self.assertEqual(self.remote_head(), first["release_sha"])

    def test_a_red_head_is_not_released_and_its_merge_is_not_consumed(self):
        red = {"green": False, "negative": ["tests (unit)"]}
        report = self.run_tick(_paris(10, 6), reading=red, green=self.base_sha)
        self.assertEqual(report["result"], "refused-red", report)
        self.assertEqual(self.remote_head(), self.head)
        state = release_cutoff.load_state(self.cfg)["projects"]["ameesh"]
        self.assertNotIn("last_cutoff", state)
        self.assertEqual(state["last_red_head"], self.head)
        again = self.run_tick(_paris(10, 7), reading=red, green=self.base_sha)
        self.assertEqual(again["result"], "refused-red")
        self.assertNotIn("report_path", again)  # said once per head
        released = self.run_tick(_paris(10, 30))
        self.assertEqual(released["result"], "released", released)

    def test_a_running_head_ci_waits(self):
        running = {"green": False, "pending": ["tests (unit)"]}
        report = self.run_tick(_paris(10, 6), reading=running, green=self.base_sha)
        self.assertEqual(report["result"], "waiting-ci", report)
        self.assertEqual(self.remote_head(), self.head)
        self.assertNotIn("last_cutoff",
                         release_cutoff.load_state(self.cfg)["projects"].get("ameesh", {}))

    def test_a_packet_holding_the_target_defers_the_release(self):
        store = types.SimpleNamespace(work=types.SimpleNamespace(
            land_holder=lambda key: {"owner": "train:pilot", "epoch": 4}))
        with mock.patch.object(release_cutoff.storage, "of", return_value=store):
            report = self.run_tick(_paris(10, 6), db=object())
        self.assertEqual(report["result"], "waiting-packet", report)
        self.assertEqual(report["holder"], "train:pilot")
        self.assertEqual(self.remote_head(), self.head)

    def test_two_close_packets_make_one_release(self):
        self.merge_packet(101, "integration/paquet-h-test2", _paris(10, 3))
        waiting = self.run_tick(_paris(10, 6))
        self.assertEqual(waiting["result"], "debounce", waiting)
        self.assertEqual(waiting["label"], "paquet #101")
        report = self.run_tick(_paris(10, 9))
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(len(report["packets"]), 2, report["packets"])
        self.assertIn("#3000", report["notes"])
        self.assertIn("#2000", report["notes"])
        self.assertEqual(self.run_tick(_paris(10, 30))["result"], "already-recorded")

    def test_a_pending_major_go_waits_without_consuming_the_merge(self):
        with mock.patch.object(release_cutoff, "build_plan",
                               side_effect=release_cutoff.MajorGoPending("waits for go")):
            with self.assertRaises(release_cutoff.MajorGoPending):
                self.run_tick(_paris(10, 6))
        self.assertEqual(self.remote_head(), self.head)
        self.assertNotIn("last_cutoff",
                         release_cutoff.load_state(self.cfg)["projects"].get("ameesh", {}))
        self.assertEqual(self.run_tick(_paris(10, 30))["result"], "released")

    def test_release_slot_is_the_newest_packet_merge(self):
        rules, _ = release_cutoff.compiled_rules(self.cfg, "ameesh")
        self.assertTrue(release_cutoff.packet_trigger(rules))
        self.assertEqual(release_cutoff.release_slot(self.project, rules, _paris(12)),
                         (_paris(10), "paquet #100"))


if __name__ == "__main__":
    unittest.main()
