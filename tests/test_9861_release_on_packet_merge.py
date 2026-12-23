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

    def test_an_unattested_tag_after_the_window_reconciles_staging(self):
        # #10743: the tag was pushed, its staging never proved it (busy window
        # expired, crash). The old packet is reconciled and staged, never
        # consumed as already-released.
        first = self.run_tick(_paris(10, 6))
        self.assertEqual(first["result"], "released", first)
        sha = first["release_sha"]
        os.unlink(release_cutoff.attestation_path(sha))
        os.unlink(release_cutoff.state_path(self.cfg))
        later = self.run_tick(_paris(12))
        self.assertEqual(later["result"], "reconciled", later)
        self.assertEqual(later["release_sha"], sha)
        self.assertEqual(later["tag"], "v1.11.8")
        self.assertEqual(later["staging"]["exit"], 0, later)
        self.assertTrue(os.path.exists(release_cutoff.attestation_path(sha)))
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"), sha)
        slot = release_cutoff.load_state(self.cfg)["projects"]["ameesh"]
        self.assertEqual(slot["last_cutoff"], _paris(10))
        self.assertEqual(slot["last_result"], "reconciled")

    def test_an_unattested_tag_after_the_window_waits_for_queued_staging(self):
        first = self.run_tick(_paris(10, 6))
        self.assertEqual(first["result"], "released", first)
        sha = first["release_sha"]
        os.unlink(release_cutoff.attestation_path(sha))
        os.unlink(release_cutoff.state_path(self.cfg))
        queued = {"exit": 75, "queued": True, "request": "req-1",
                  "request_state": "running", "request_host": "ameesh-agents-1",
                  "duration_s": 0.0, "log": "", "summary": [], "attestation": None}
        with mock.patch.object(release_cutoff, "maybe_staging",
                               return_value=queued):
            later = self.run_tick(_paris(12))
        self.assertEqual(later["result"], "reconciled", later)
        self.assertTrue(later["staging_pending"])
        self.assertEqual(later["release_sha"], sha)
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"), sha)
        slot = release_cutoff.load_state(self.cfg)["projects"].get("ameesh", {})
        self.assertNotIn("last_cutoff", slot)

    def test_an_unattested_tag_behind_a_live_holder_is_not_consumed(self):
        first = self.run_tick(_paris(10, 6))
        self.assertEqual(first["result"], "released", first)
        sha = first["release_sha"]
        os.unlink(release_cutoff.attestation_path(sha))
        os.unlink(release_cutoff.state_path(self.cfg))
        busy = release_cutoff.ReleaseBusy(
            "staging execution busy; request not replaced")
        with mock.patch.object(release_cutoff, "maybe_staging", side_effect=busy):
            with self.assertRaises(release_cutoff.ReleaseBusy):
                self.run_tick(_paris(12))
        slot = release_cutoff.load_state(self.cfg)["projects"].get("ameesh", {})
        self.assertNotIn("last_cutoff", slot)
        self.assertNotEqual(slot.get("last_result"), "already-released")
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"), sha)

    def test_an_unattested_tag_after_the_window_never_downgrades_a_newer_tag(self):
        first = self.run_tick(_paris(10, 6))
        self.assertEqual(first["result"], "released", first)
        sha = first["release_sha"]
        os.unlink(release_cutoff.attestation_path(sha))
        os.unlink(release_cutoff.state_path(self.cfg))
        stamp = datetime.fromtimestamp(_paris(10, 30),
                                       ZoneInfo("Europe/Paris")).isoformat()
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": stamp}):
            self.git(self.seed, "fetch", "-q", "origin")
            self.git(self.seed, "checkout", "-q", "main")
            self.git(self.seed, "reset", "-q", "--hard", "origin/main")
            self.write("newer.txt", "x\n")
            self.commit("newer content")
            new_sha = self.git(self.seed, "rev-parse", "HEAD")
            self.git(self.seed, "tag", "-a", "v1.11.9", "-m", "ameesh 1.11.9")
            self.git(self.seed, "push", "-q", "origin", "main", "--tags")
        later = self.run_tick(_paris(12))
        self.assertEqual(later["result"], "reconciled", later)
        self.assertEqual(later["version"], "1.11.9")
        self.assertEqual(later["tag"], "v1.11.9")
        self.assertEqual(later["release_sha"], new_sha)
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.8^{commit}"), sha)
        self.assertEqual(self.git(self.clone, "rev-parse", "v1.11.9^{commit}"), new_sha)
        self.assertTrue(os.path.exists(release_cutoff.attestation_path(new_sha)))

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

    def test_a_red_head_without_any_green_ancestor_keeps_the_slot(self):
        # review #51223 B3: no green ancestor, base = head; still a wait
        red = {"green": False, "negative": ["tests (unit)"]}
        with mock.patch.object(release_cutoff, "last_green", return_value=None), \
                mock.patch.object(release_cutoff, "ci_reading", return_value=red), \
                mock.patch.object(release_cutoff, "tree_green", return_value=None):
            report = release_cutoff.execute(self.cfg, None, self.project,
                                            now=_paris(10, 6))
        self.assertEqual(report["result"], "refused-red", report)
        self.assertEqual(self.remote_head(), self.head)
        self.assertNotIn("last_cutoff",
                         release_cutoff.load_state(self.cfg)["projects"]["ameesh"])
        released = self.run_tick(_paris(10, 30))
        self.assertEqual(released["result"], "released", released)
        self.assertEqual(released["label"], "paquet #100")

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

    def land_train(self, at, lots):
        """#9969: a train lands as the one commit `train_git.compose` writes."""
        stamp = datetime.fromtimestamp(at, ZoneInfo("Europe/Paris")).isoformat()
        self.git(self.seed, "pull", "-q", "--ff-only", "origin", "main")
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": stamp}):
            self.git(self.seed, "checkout", "-qb", "lot/%d-train" % lots[0])
            self.write("train-%d.txt" % lots[0], "x\n")
            self.commit("lot %d" % lots[0])
            self.git(self.seed, "checkout", "-q", "main")
            self.git(self.seed, "merge", "--no-ff", "-q", "lot/%d-train" % lots[0], "-m",
                     "Integration train\n\n{\"members\": []}\n\n"
                     + "".join("ameesh-work: %d\n" % lot for lot in lots))
        self.head = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", "-q", "origin", "main")
        return self.head

    def test_a_train_commit_is_a_packet_merge(self):
        # #9969: a target fed by trains has no PR merge after its last packet
        first = self.run_tick(_paris(10, 6))
        self.assertEqual(first["result"], "released", first)
        train = self.land_train(_paris(11), [9935, 9950])
        rules, _ = release_cutoff.compiled_rules(self.cfg, "ameesh")
        self.assertEqual(release_cutoff.release_slot(self.project, rules, _paris(12)),
                         (_paris(11), "train %s" % train[:9]))
        waiting = self.run_tick(_paris(11, 2))
        self.assertEqual(waiting["result"], "debounce", waiting)
        self.assertEqual(waiting["packet_merge"], train)
        report = self.run_tick(_paris(11, 6))
        self.assertEqual(report["result"], "released", report)
        self.assertEqual(report["label"], "train %s" % train[:9])
        self.assertEqual(report["cutoff_at"], _paris(11))
        self.assertIn("train %s" % train[:9], report["notes"])
        self.assertEqual(self.run_tick(_paris(11, 30))["result"], "already-recorded")

    def test_a_pending_major_go_waits_without_consuming_the_merge(self):
        with mock.patch.object(release_cutoff, "build_plan",
                               side_effect=release_cutoff.MajorGoPending("waits for go")):
            with self.assertRaises(release_cutoff.MajorGoPending):
                self.run_tick(_paris(10, 6))
        self.assertEqual(self.remote_head(), self.head)
        self.assertNotIn("last_cutoff",
                         release_cutoff.load_state(self.cfg)["projects"].get("ameesh", {}))
        self.assertEqual(self.run_tick(_paris(10, 30))["result"], "released")

    def lease_store(self, *, lock=None, holder=None):
        work = types.SimpleNamespace(
            land_lock=mock.Mock(side_effect=lock or (lambda key, owner, ttl, epoch=None: 7)),
            land_unlock=mock.Mock(return_value=True),
            land_holder=mock.Mock(side_effect=holder or (lambda key: None)))
        # the plan itself reads no registry here (no major subject)
        plan = release_cutoff.build_plan
        self.enterContext(mock.patch.object(
            release_cutoff, "build_plan",
            side_effect=lambda *a, **k: plan(*a, **dict(k, db=None))))
        return types.SimpleNamespace(work=work)

    def test_a_packet_taking_the_lease_after_the_first_read_defers(self):
        # review #51223: the holder read before the lock is free, the lease is not
        reads = iter([None, {"owner": "train:pilot", "epoch": 5}])
        store = self.lease_store(lock=lambda key, owner, ttl, epoch=None: None,
                                 holder=lambda key: next(reads))
        with mock.patch.object(release_cutoff.storage, "of", return_value=store):
            report = self.run_tick(_paris(10, 6), db=object())
        self.assertEqual(report["result"], "waiting-packet", report)
        self.assertEqual(report["holder"], "train:pilot")
        self.assertEqual(self.remote_head(), self.head)
        self.assertNotIn("last_cutoff",
                         release_cutoff.load_state(self.cfg)["projects"].get("ameesh", {}))

    def test_the_slot_is_selected_again_under_the_lease(self):
        # a packet merges between the first read and the lease: its merge is
        # the slot, still inside the debounce; nothing is released
        def lock(key, owner, ttl, epoch=None):
            self.merge_packet(101, "integration/paquet-h-test2", _paris(10, 5))
            return 7
        store = self.lease_store(lock=lock)
        with mock.patch.object(release_cutoff.storage, "of", return_value=store):
            report = self.run_tick(_paris(10, 6), db=object())
        self.assertEqual(report["result"], "debounce", report)
        self.assertEqual(report["label"], "paquet #101")
        self.assertEqual(self.remote_head(), self.head)
        store.work.land_unlock.assert_called_once()
        self.assertEqual(self.run_tick(_paris(10, 11))["label"], "paquet #101")

    def test_a_refused_push_does_not_consume_the_packet(self):
        store = self.lease_store()
        refused = release_cutoff.TransientReleaseError("target moved")
        with mock.patch.object(release_cutoff.storage, "of", return_value=store), \
                mock.patch.object(release_cutoff, "land_release", side_effect=refused), \
                mock.patch.object(release_cutoff, "send_report") as sent:
            report = self.run_tick(_paris(10, 6), db=object())
            again = self.run_tick(_paris(10, 7), db=object())
        self.assertEqual(report["result"], "refused-push", report)
        self.assertTrue(report["retry"])
        self.assertEqual(again["result"], "refused-push")
        self.assertNotIn("report_path", again)  # said once per head
        self.assertEqual(sent.call_count, 1)
        # renewed at the lease's epoch, never taken a second time
        self.assertEqual(store.work.land_lock.call_args.kwargs.get("epoch"), 7)
        state = release_cutoff.load_state(self.cfg)["projects"]["ameesh"]
        self.assertNotIn("last_cutoff", state)
        self.assertEqual(self.remote_head(), self.head)
        released = self.run_tick(_paris(10, 30))
        self.assertEqual(released["result"], "released", released)
        self.assertEqual(released["label"], "paquet #100")

    def test_a_lease_lost_before_landing_is_retried(self):
        store = self.lease_store(
            lock=lambda key, owner, ttl, epoch=None: None if epoch else 7)
        with mock.patch.object(release_cutoff.storage, "of", return_value=store), \
                mock.patch.object(release_cutoff, "send_report"):
            report = self.run_tick(_paris(10, 6), db=object())
        self.assertEqual(report["result"], "refused-push", report)
        self.assertIn("lease", report["deviations"][0])
        self.assertEqual(self.remote_head(), self.head)
        self.assertNotIn("last_cutoff",
                         release_cutoff.load_state(self.cfg)["projects"]["ameesh"])

    def test_release_slot_is_the_newest_packet_merge(self):
        rules, _ = release_cutoff.compiled_rules(self.cfg, "ameesh")
        self.assertTrue(release_cutoff.packet_trigger(rules))
        self.assertEqual(release_cutoff.release_slot(self.project, rules, _paris(12)),
                         (_paris(10), "paquet #100"))


    def test_dry_run_without_a_packet_merge_is_not_due(self):
        # #9867: never a plan for the empty slot (0.0, "")
        import contextlib
        import io
        import json
        from ameesh import release
        out = io.StringIO()
        with mock.patch.object(release_cutoff, "release_slot", return_value=(0.0, "")), \
                mock.patch.object(release_cutoff, "build_plan") as plan, \
                mock.patch("ameesh.db.open_db", return_value=mock.Mock()), \
                contextlib.redirect_stdout(out):
            self.assertEqual(release._dry_run(self.cfg, self.project, now=_paris(12),
                                              version=None, as_json=True), 0)
        plan.assert_not_called()
        report = json.loads(out.getvalue())
        self.assertEqual(report["result"], "not-due", report)
        self.assertEqual(report["trigger"], "packet-merge")

    def test_dry_run_plans_the_newest_packet_merge(self):
        import contextlib
        import io
        from ameesh import release
        captured = {}

        def fake_plan(*args, **kwargs):
            captured.update(kwargs)
            raise release_cutoff.ReleaseError("stop")
        with mock.patch.object(release_cutoff, "build_plan", side_effect=fake_plan), \
                mock.patch("ameesh.db.open_db", return_value=mock.Mock()), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(release_cutoff.ReleaseError):
                release._dry_run(self.cfg, self.project, now=_paris(12), version=None,
                                 as_json=True)
        self.assertEqual(captured["slot"], (_paris(10), "paquet #100"))


class WaitCoverageTest(unittest.TestCase):

    def test_packet_waits_leave_the_coverage_untouched(self):
        # #9867: a wait is not a cutoff; recording it set published_head NULL
        from ameesh import release_progress, role_run
        db = mock.Mock()
        project = types.SimpleNamespace(name="p", target="main", repo=".", remote="origin")
        env = {role_run.ENV_ROLE: "role", role_run.ENV_PASS: "release"}
        with mock.patch.dict(os.environ, env):
            for result in ("debounce", "waiting-packet", "waiting-ci", "refused-red",
                           "refused-push", "head-moved", "already-released"):
                with self.subTest(result=result):
                    report = {"trigger": "packet-merge", "result": result,
                              "cutoff_at": _paris(10), "target_head": "b" * 40}
                    self.assertFalse(release_progress.record_report(None, db, project,
                                                                    report))
            db.execute.assert_not_called()
            released = {"trigger": "packet-merge", "result": "released",
                        "cutoff_at": _paris(10), "target_head": "b" * 40,
                        "base": "b" * 40}
            self.assertTrue(release_progress.record_report(None, db, project, released))
            self.assertEqual(db.execute.call_args[0][1][4], "b" * 40)


class TickExitTest(unittest.TestCase):

    def test_packet_waits_are_not_failures(self):
        # review #51223 B2: the timer must not mark the unit failed
        from ameesh import release
        for result in ("debounce", "waiting-packet", "already-released", "refused-red",
                       "refused-push", "head-moved", "waiting-ci", "released"):
            with self.subTest(result=result):
                self.assertTrue(release.tick_ok({"trigger": "packet-merge",
                                                 "result": result}))
        # a cutoff's refused push stays a failure
        self.assertFalse(release.tick_ok({"result": "refused-push"}))
        self.assertFalse(release.tick_ok({"result": "refused-no-green"}))


class NexlinkPacketCutTest(unittest.TestCase):
    """Review #51223: the Nexlink model cuts under the develop lease, and only
    a develop head green itself; `snapshot`'s `last_green` fallback is never
    released under `packet-merge`."""

    def setUp(self):
        from ameesh.modules.nexlink import release as nx
        self.nx = nx
        self.temp = self.enterContext(__import__("tempfile").TemporaryDirectory(
            dir=os.environ.get("TMPDIR")))
        self.cfg = types.SimpleNamespace(state_dir=self.temp)
        self.project = release_cutoff.ProjectRelease(
            "nexlink", "/unused", target="develop", github="acme/nexlink", model="nexlink")
        rules = types.SimpleNamespace(on_packet_merge=True, release_debounce_seconds=0)
        for name, value in (
                ("compiled_rules", (rules, types.SimpleNamespace(commit="d" * 40))),
                ("release_slot", (1000.0, "paquet #50")),
                ("fetch", None), ("send_report", {}),
                ("write_report", "/tmp/report.json")):
            self.enterContext(mock.patch.object(release_cutoff, name, return_value=value))
        self.store = types.SimpleNamespace(work=types.SimpleNamespace(
            land_lock=mock.Mock(return_value=3), land_unlock=mock.Mock(return_value=True),
            land_holder=mock.Mock(return_value={"owner": "train:pilot"})))
        self.enterContext(mock.patch.object(release_cutoff.storage, "of",
                                            return_value=self.store))
        self.enterContext(mock.patch.object(nx, "drop_abandoned"))
        self.enterContext(mock.patch.object(nx, "_signature_held_candidates", return_value=[]))
        self.merge = self.enterContext(mock.patch.object(nx, "merge_candidate",
                                                         return_value="e" * 40))

    def tick(self, head, base, reading):
        with mock.patch.object(self.nx, "snapshot",
                               return_value=(head, base, "a" * 40, reading, None)) as snap:
            report = self.nx.execute(self.cfg, object(), self.project, now=2000.0)
        return report, snap

    def slot(self):
        return release_cutoff.load_state(self.cfg)["projects"].get("nexlink", {})

    def test_a_red_develop_is_not_cut_from_an_older_green(self):
        red = {"green": False, "negative": ["backend-suite"]}
        report, _ = self.tick("b" * 40, "c" * 40, red)
        self.assertEqual(report["result"], "refused-red", report)
        self.merge.assert_not_called()
        self.assertNotIn("last_cutoff", self.slot())
        self.assertNotIn("pending_nexlink", self.slot())
        release_cutoff.send_report.assert_called_once()
        again, _ = self.tick("b" * 40, "c" * 40, red)
        self.assertNotIn("report_path", again)
        release_cutoff.send_report.assert_called_once()
        self.store.work.land_unlock.assert_called()

    def test_a_running_develop_ci_waits(self):
        report, _ = self.tick("b" * 40, "c" * 40, {"green": False, "pending": ["x"]})
        self.assertEqual(report["result"], "waiting-ci", report)
        self.merge.assert_not_called()
        self.assertNotIn("pending_nexlink", self.slot())

    def test_a_packet_holding_develop_defers_the_cut(self):
        # #10267: a train holder is cut beside (test_10267_nexlink_cut_beside_train)
        self.store.work.land_lock.return_value = None
        self.store.work.land_holder.return_value = {"owner": "land:pilot"}
        report, snap = self.tick("b" * 40, "b" * 40, {"green": True})
        self.assertEqual(report["result"], "waiting-packet", report)
        self.assertEqual(report["holder"], "land:pilot")
        snap.assert_not_called()
        self.merge.assert_not_called()
        self.assertNotIn("last_cutoff", self.slot())

    def test_a_red_develop_without_any_green_waits(self):
        # review #51223 B3: `snapshot` no longer falls back nor raises
        report, snap = self.tick("b" * 40, None, {"green": False, "negative": ["x"]})
        self.assertEqual(report["result"], "refused-red", report)
        self.assertEqual(snap.call_args.kwargs, {"fallback": False})
        self.assertNotIn("last_cutoff", self.slot())

    def test_snapshot_without_fallback_never_reads_an_older_green(self):
        with mock.patch.object(self.nx, "fetch"), \
                mock.patch.object(release_cutoff, "commit_of", side_effect=["h", "m"]), \
                mock.patch.object(release_cutoff, "ci_reading", return_value={}), \
                mock.patch.object(release_cutoff, "commit_is_green", return_value=False), \
                mock.patch.object(self.nx, "tree_green", return_value=None), \
                mock.patch.object(release_cutoff, "last_green") as older:
            self.assertEqual(self.nx.snapshot(self.project, fallback=False),
                             ("h", None, "m", {}, None))
        older.assert_not_called()

    def test_a_green_develop_is_cut_under_the_lease(self):
        order = []
        self.store.work.land_lock.side_effect = lambda *a, **k: order.append("lock") or 3
        self.store.work.land_unlock.side_effect = lambda *a: order.append("unlock") or True
        self.merge.side_effect = lambda *a, **k: order.append("cut") or "e" * 40
        with mock.patch.object(self.nx, "previous_release", return_value="a" * 40), \
                mock.patch.object(self.nx, "already_cut", return_value=None), \
                mock.patch.object(self.nx, "choose_version", return_value="12a"), \
                mock.patch.object(release_cutoff, "same_tree", return_value=False), \
                mock.patch.object(self.nx, "ensure_ref"), \
                mock.patch.object(self.nx, "fetch"), \
                mock.patch.object(self.nx, "ci_plan",
                                  return_value={"parts": [{"workflow": "w.yml"}],
                                                "max_inflight": 1}), \
                mock.patch.object(self.nx, "workflow_step", return_value=False):
            report, _ = self.tick("b" * 40, "b" * 40, {"green": True})
        self.assertEqual(report["result"], "waiting-ci", report)
        self.assertEqual(order, ["lock", "cut", "unlock"])
        self.assertEqual(self.slot()["pending_nexlink"]["label"], "paquet #50")


if __name__ == "__main__":
    unittest.main()
