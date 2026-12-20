# SPDX-License-Identifier: AGPL-3.0-only
"""#10943: an unreleased Nexlink integration ref orphaned by a host handover
must not refuse the next same-version cutoff; retiring a pending keeps its
integration ref recorded and drops it under its exact lease."""
import contextlib
import io
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from ameesh import release_cutoff as rc
from ameesh.modules.nexlink import release as nx


def pending(**change):
    row = dict(
        schema=rc.SCHEMA, project="nexlink", version="11fb", tag="release-11fb",
        integration="integration/release-11fb", head="b" * 40, base="b" * 40,
        main="d" * 40, sha="c" * 40, cutoff_at=100.0, label="11:00",
        previous="e" * 40, empty=False, ci_max_inflight=3,
        ci_parts=[{"workflow": "backend-suite.yml"}])
    row.update(change)
    return row


class IntegrationRefTests(unittest.TestCase):
    """One real bare remote: the orphan ref is deleted under its exact lease."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.remote, self.repo = root / "remote.git", root / "repo"
        subprocess.check_call(["git", "init", "-q", "--bare", str(self.remote)])
        subprocess.check_call(["git", "init", "-q", str(self.repo)])
        for key, value in (("user.name", "t"), ("user.email", "t@localhost")):
            self.git(self.repo, "config", key, value)
        self.git(self.repo, "remote", "add", "origin", str(self.remote))
        (self.repo / "f").write_text("old\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "old candidate")
        self.old = self.git(self.repo, "rev-parse", "HEAD").strip()
        (self.repo / "f").write_text("new\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "new candidate")
        self.new = self.git(self.repo, "rev-parse", "HEAD").strip()
        self.ref = "refs/heads/integration/release-11fb"
        self.git(self.repo, "push", "-q", "origin", self.old + ":" + self.ref)
        self.project = rc.ProjectRelease(
            "nexlink", str(self.repo), target="develop", model="nexlink")

    def git(self, repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args],
                                       text=True, stderr=subprocess.STDOUT)

    def remote_ref(self, ref):
        out = self.git(self.remote, "for-each-ref", "--format=%(objectname)", ref)
        return out.strip() or None

    def test_an_unreleased_orphan_ref_is_retired_then_the_new_candidate_pushed(self):
        cfg = types.SimpleNamespace(state_dir=str(Path(self.repo).parent / "state"))
        rc.save_state(cfg, {"schema": rc.SCHEMA, "projects": {
            "nexlink": {"pending_nexlink": pending(sha=self.new)}}})
        with mock.patch.object(rc, "compiled_rules",
                               return_value=(types.SimpleNamespace(),
                                             types.SimpleNamespace(commit="d" * 40))), \
                mock.patch.object(rc, "cutoff_slot", return_value=(1000.0, "11:00")), \
                mock.patch.object(nx, "fetch"), \
                mock.patch.object(nx, "workflow_step", return_value=False):
            report = nx.execute(cfg, None, self.project, now=1000.0)
        self.assertEqual(report["result"], "waiting-ci")
        self.assertEqual(self.remote_ref(self.ref), self.new)
        slot = rc.load_state(cfg)["projects"]["nexlink"]
        self.assertNotIn("abandoned_integration", slot)
        self.assertEqual(slot["pending_nexlink"]["sha"], self.new)
        trace = slot["retired_integrations"][-1]
        self.assertEqual((trace["ref"], trace["sha"], trace["version"]),
                         ("integration/release-11fb", self.old, "11fb"))
        self.assertEqual(report["sha"], self.new)

    def test_a_released_version_ref_is_never_retired(self):
        self.git(self.repo, "tag", "release-11fb", self.old)
        self.git(self.repo, "push", "-q", "origin", "refs/tags/release-11fb")
        slot, saves = {}, []
        with self.assertRaisesRegex(rc.ReleaseError, "immutable ref"):
            nx.ensure_ref(self.project, self.ref, self.new,
                          slot=slot, save=lambda: saves.append(1), version="11fb")
        self.assertEqual(self.remote_ref(self.ref), self.old)
        self.assertEqual(slot, {})
        self.assertEqual(saves, [])

    def test_an_active_handoff_with_tag_on_a_descendant_resumes(self):
        """B auditeur: `release retag` moves the tag before updating pending."""
        self.git(self.repo, "tag", "release-11fb", self.new)
        self.git(self.repo, "push", "-q", "origin", "refs/tags/release-11fb")
        active = pending(sha=self.old, handoff={"to": "bureau"})
        self.assertIsNone(nx.pending_already_cut(self.project, active))
        # The same tag without any handoff is a stale pending from a handover.
        self.assertEqual(nx.pending_already_cut(self.project,
                                                pending(sha=self.old)),
                         ("11fb", False))

    def test_an_unresolved_earlier_trace_is_not_overwritten_by_a_new_conflict(self):
        """B cx2: a failed drop leaves the earlier trace intact and refuses."""
        earlier = {"ref": "integration/release-11fa", "sha": "a" * 40}
        slot = {"abandoned_integration": dict(earlier)}
        with mock.patch.object(nx, "drop_abandoned",
                               side_effect=rc.ReleaseError("git push failed")):
            with self.assertRaisesRegex(rc.ReleaseError, "git push failed"):
                nx.ensure_ref(self.project, self.ref, self.new,
                              slot=slot, save=lambda: None, version="11fb")
        self.assertEqual(slot["abandoned_integration"], earlier)
        self.assertEqual(self.remote_ref(self.ref), self.old)

    def test_an_earlier_trace_is_retired_before_recording_the_new_conflict(self):
        earlier_ref = "refs/heads/integration/release-11fa"
        self.git(self.repo, "push", "-q", "origin", self.old + ":" + earlier_ref)
        slot = {"abandoned_integration": {
            "ref": "integration/release-11fa", "sha": self.old}}
        saves = []
        nx.ensure_ref(self.project, self.ref, self.new,
                      slot=slot, save=lambda: saves.append(1), version="11fb")
        self.assertIsNone(self.remote_ref(earlier_ref))
        self.assertEqual(self.remote_ref(self.ref), self.new)
        self.assertNotIn("abandoned_integration", slot)
        self.assertEqual(slot["retired_integrations"][-1]["ref"],
                         "integration/release-11fb")

    def test_a_ref_moved_during_the_lease_is_not_overwritten(self):
        slot = {}
        with mock.patch.object(nx, "drop_abandoned", return_value="moved"):
            with self.assertRaisesRegex(rc.ReleaseError, "immutable ref"):
                nx.ensure_ref(self.project, self.ref, self.new,
                              slot=slot, save=lambda: None, version="11fb")
        self.assertEqual(self.remote_ref(self.ref), self.old)
        self.assertEqual(slot["abandoned_integration"],
                         {"ref": "integration/release-11fb", "sha": self.old})


class PendingRetirementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=temp.name, host="test-host")
        self.project = rc.ProjectRelease(
            "nexlink", "/unused", target="develop", model="nexlink")

    def saved_state(self, slot):
        rc.save_state(self.cfg, {"schema": rc.SCHEMA, "projects": {"nexlink": slot}})
        return rc.load_state(self.cfg)["projects"]["nexlink"]

    def test_a_pending_superseded_by_another_sha_is_skipped(self):
        with mock.patch.object(nx, "release_tags", return_value={"11fb": "f" * 40}):
            self.assertEqual(nx.pending_already_cut(self.project, pending()),
                             ("11fb", False))
        with mock.patch.object(nx, "release_tags", return_value={"11fb": "c" * 40}):
            self.assertIsNone(nx.pending_already_cut(self.project, pending()))

    def test_skip_records_the_pending_integration_and_drops_it_under_lease(self):
        state = {"schema": rc.SCHEMA,
                 "projects": {"nexlink": {"pending_nexlink": pending()}}}
        slot = state["projects"]["nexlink"]
        seen = []

        def drop(project, current, save):
            seen.append(dict(current.get("abandoned_integration") or {}))
            current.pop("abandoned_integration")
            save()
            return "dropped"

        source = types.SimpleNamespace(commit="d" * 40)
        with mock.patch.object(nx, "drop_abandoned", side_effect=drop) as called, \
                mock.patch.object(rc, "write_report", return_value="/state/report.json"):
            nx._skip_cutoff(self.cfg, None, self.project, slot, 100.0, "11:00",
                            source, 300.0, lambda: rc.save_state(self.cfg, state),
                            version="11fb", head="b" * 40, base="b" * 40)
        called.assert_called_once()
        self.assertEqual(seen, [{"ref": "integration/release-11fb",
                                 "sha": "c" * 40}])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertNotIn("pending_nexlink", saved)
        self.assertNotIn("abandoned_integration", saved)
        self.assertEqual(saved["last_result"], "skipped")

    def test_a_failed_drop_keeps_abandoned_integration_for_the_next_tick(self):
        state = {"schema": rc.SCHEMA,
                 "projects": {"nexlink": {"pending_nexlink": pending()}}}
        slot = state["projects"]["nexlink"]
        source = types.SimpleNamespace(commit="d" * 40)
        with mock.patch.object(nx, "drop_abandoned",
                               side_effect=rc.ReleaseError("git push failed")), \
                mock.patch.object(rc, "write_report", return_value="/state/report.json"), \
                contextlib.redirect_stdout(io.StringIO()):
            nx._skip_cutoff(self.cfg, None, self.project, slot, 100.0, "11:00",
                            source, 300.0, lambda: rc.save_state(self.cfg, state),
                            version="11fb", head="b" * 40, base="b" * 40)
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertNotIn("pending_nexlink", saved)
        self.assertEqual(saved["abandoned_integration"],
                         {"ref": "integration/release-11fb", "sha": "c" * 40})

    def test_an_unresolved_trace_is_not_overwritten_when_retiring_a_pending(self):
        earlier = {"ref": "integration/release-11fa", "sha": "a" * 40}
        slot = {"pending_nexlink": pending(),
                "abandoned_integration": dict(earlier)}
        with mock.patch.object(nx, "drop_abandoned",
                               side_effect=rc.ReleaseError("git push failed")):
            with self.assertRaisesRegex(rc.ReleaseError, "git push failed"):
                nx._remember_abandoned_integration(
                    self.project, slot, lambda: None, pending())
        self.assertEqual(slot["abandoned_integration"], earlier)

    def test_cut_replacing_a_pending_keeps_the_old_integration_recorded(self):
        slot = {"pending_nexlink": pending(
            version="11fa", integration="integration/release-11fa", sha="a" * 40)}
        state = {"schema": rc.SCHEMA, "projects": {"nexlink": slot}}
        source = types.SimpleNamespace(commit="d" * 40)
        seen = []

        def drop(project, current, save):
            seen.append(dict(current.get("abandoned_integration") or {}))
            current.pop("abandoned_integration")
            save()
            return "dropped"

        project = rc.ProjectRelease("nexlink", "/unused", target="develop",
                                    model="nexlink")
        with mock.patch.object(nx, "snapshot",
                               return_value=("b" * 40, "b" * 40, "d" * 40, {}, None)), \
                mock.patch.object(nx, "previous_release", return_value="e" * 40), \
                mock.patch.object(nx, "already_cut", return_value=None), \
                mock.patch.object(nx, "choose_version", return_value="11fb"), \
                mock.patch.object(nx, "merge_candidate", return_value="c" * 40), \
                mock.patch.object(rc, "same_tree", return_value=False), \
                mock.patch.object(nx, "drop_abandoned", side_effect=drop):
            cut = nx._cut(self.cfg, None, project, slot, state,
                          types.SimpleNamespace(), source, now=300.0, at=100.0,
                          label="11:00", force=False, version=None,
                          save=lambda: rc.save_state(self.cfg, state))
        self.assertEqual(cut["pending"]["version"], "11fb")
        self.assertEqual(seen, [{"ref": "integration/release-11fa",
                                 "sha": "a" * 40}])
        self.assertNotIn("abandoned_integration", slot)


class RefusalTraceTests(unittest.TestCase):
    """B cx2: preflight and CI refusals never overwrite an unresolved trace."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=temp.name, host="test-host")
        self.project = rc.ProjectRelease(
            "nexlink", "/unused", target="develop", model="nexlink")
        self.earlier = {"ref": "integration/release-11fa", "sha": "a" * 40}

    def _state(self, row):
        slot = {"pending_nexlink": row,
                "abandoned_integration": dict(self.earlier)}
        state = {"schema": rc.SCHEMA, "projects": {"nexlink": slot}}
        rc.save_state(self.cfg, state)
        return slot, state

    def _dropping(self, seen):
        def drop(project, slot, save):
            seen.append(dict(slot.get("abandoned_integration") or {}))
            slot.pop("abandoned_integration", None)
            save()
            return "dropped"
        return drop

    def _red_pending(self):
        return pending(dispatches={"ci/backend-suite.yml": {
            "intent_at": 1.0, "accepted": True,
            "run": {"databaseId": 7, "status": "completed",
                    "conclusion": "failure", "url": "https://example/run/7"}}})

    def test_preflight_refusal_retires_the_earlier_trace_then_records_its_own(self):
        row = pending()
        slot, state = self._state(row)
        seen = []
        with mock.patch.object(nx, "drop_abandoned",
                               side_effect=self._dropping(seen)), \
                mock.patch.object(nx, "_announce"):
            with self.assertRaisesRegex(rc.ReleaseError, "preflight"):
                nx._preflight_refused(
                    self.cfg, None, self.project, slot, row,
                    rc.ReleaseError("bad preflight"),
                    lambda: rc.save_state(self.cfg, state), 500.0)
        self.assertEqual(seen, [
            self.earlier,
            {"ref": "integration/release-11fb", "sha": "c" * 40}])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertNotIn("pending_nexlink", saved)
        self.assertNotIn("abandoned_integration", saved)
        self.assertEqual(saved["last_result"], "refused-preflight")

    def test_preflight_refusal_failure_preserves_the_earlier_trace_and_pending(self):
        row = pending()
        slot, state = self._state(row)
        with mock.patch.object(nx, "drop_abandoned",
                               side_effect=rc.ReleaseError("git push failed")), \
                mock.patch.object(nx, "_announce"):
            with self.assertRaisesRegex(rc.ReleaseError, "git push failed"):
                nx._preflight_refused(
                    self.cfg, None, self.project, slot, row,
                    rc.ReleaseError("bad preflight"),
                    lambda: rc.save_state(self.cfg, state), 500.0)
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertEqual(saved["abandoned_integration"], self.earlier)
        self.assertEqual(saved["pending_nexlink"], row)
        self.assertNotEqual(saved.get("last_result"), "refused-preflight")

    def test_ci_refusal_retires_the_earlier_trace_then_records_its_own(self):
        row = self._red_pending()
        slot, state = self._state(row)
        seen = []
        with mock.patch.object(nx, "release_tags", return_value={}), \
                mock.patch.object(nx, "drop_abandoned",
                                  side_effect=self._dropping(seen)), \
                mock.patch.object(rc, "write_report", return_value="/state/r.json"), \
                mock.patch.object(rc, "send_report",
                                  return_value={"ok": True}):
            result = nx.abandon(self.cfg, None, self.project, now=500.0,
                                reason="red backend", actor="mesh-design")
        self.assertTrue(result["integration_dropped"])
        self.assertEqual(seen, [
            self.earlier,
            {"ref": "integration/release-11fb", "sha": "c" * 40}])
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertNotIn("pending_nexlink", saved)
        self.assertNotIn("abandoned_integration", saved)
        self.assertEqual(saved["last_result"], "refused-ci")
        self.assertEqual(saved["abandoned_pending"]["sha"], "c" * 40)

    def test_ci_refusal_failure_preserves_the_earlier_trace_and_pending(self):
        row = self._red_pending()
        slot, state = self._state(row)
        with mock.patch.object(nx, "release_tags", return_value={}), \
                mock.patch.object(nx, "drop_abandoned",
                                  side_effect=rc.ReleaseError("git push failed")):
            with self.assertRaisesRegex(rc.ReleaseError, "git push failed"):
                nx.abandon(self.cfg, None, self.project, now=500.0,
                           reason="red backend", actor="mesh-design")
        saved = rc.load_state(self.cfg)["projects"]["nexlink"]
        self.assertEqual(saved["abandoned_integration"], self.earlier)
        self.assertEqual(saved["pending_nexlink"], row)
        self.assertNotIn("abandoned_pending", saved)
        self.assertNotEqual(saved.get("last_result"), "refused-ci")


if __name__ == "__main__":
    unittest.main()
