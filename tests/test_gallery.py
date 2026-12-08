# SPDX-License-Identifier: AGPL-3.0-only
from contextlib import nullcontext
from unittest import TestCase, mock

from ameesh import gallery


class GalleryTest(TestCase):
    @mock.patch.object(gallery.decisions, "answering_human",
                       side_effect=gallery.decisions.DecisionError("agent"))
    @mock.patch.object(gallery.identity, "resolve_binding")
    def test_unverified_agent_cannot_read_dashboard(self, binding, _human):
        binding.return_value = gallery.identity.Binding(name="somebody", source="explicit", ok=True)
        with self.assertRaisesRegex(ValueError, "non vérifiée"):
            gallery._viewer(mock.Mock(), mock.Mock())

    @mock.patch.object(gallery.decisions, "answering_human",
                       side_effect=gallery.decisions.DecisionError("agent"))
    @mock.patch.object(gallery.identity, "resolve_binding")
    def test_verified_agent_uses_scope_from_lease(self, binding, _human):
        binding.return_value = gallery.identity.Binding(
            name="agent", source="runner", ok=True, projects=("nexlink",))
        self.assertEqual(gallery._viewer(mock.Mock(), mock.Mock()), ("agent", False, ["nexlink"]))

    def test_snapshot_reads_once_and_keeps_only_addressed_decisions(self):
        db = mock.Mock()
        db.transaction.return_value = nullcontext(db)
        db.query.return_value = []
        row = dict(id=7, title="Recette", app="nexlink", state="waiting_human",
                   assignee="agent", external_executor=None, workflow_stage=None,
                   issue_ref=None, due=None)
        person = "human:owner"
        requests = [
            dict(id=i, lot=7, project="nexlink", question="Check", due_ts=None,
                 urgent=False, needs_signature=True, owner=owner)
            for i, owner in enumerate((person, "human:other", None))
        ]
        with (mock.patch.object(gallery, "_viewer", return_value=(person, True, None)),
              mock.patch.object(gallery, "_lots", return_value=[row]),
              mock.patch.object(gallery, "_roadmap", return_value=[]),
              mock.patch.object(gallery.storage, "of"),
              mock.patch.object(gallery.planned_waits, "active_holds", return_value={}),
              mock.patch.object(gallery.decisions, "pending", return_value=requests)):
            result = gallery.snapshot(mock.Mock(), db)
        db.transaction.assert_called_once_with(isolation="REPEATABLE READ", read_only=True)
        self.assertEqual(result["personal"], [7])
        self.assertEqual([decision["id"] for decision in result["decisions"]], [0])
        self.assertEqual(result["lots"][0]["next"], "decision #0")

    def test_agent_roadmap_drops_mixed_project_plan(self):
        db = mock.Mock()
        db.query.return_value = [{"id": 1, "app": "nexlink"}, {"id": 2, "app": "other"}]
        plan = {"id": "mixed", "lots": [{"id": 1}, {"id": 2}]}
        with (mock.patch.object(gallery.roadmap_gantt, "read", return_value={"projects": [plan]}),
              mock.patch.object(gallery.storage, "of") as store):
            store.return_value.roadmap.commitments.return_value = []
            self.assertEqual(gallery._roadmap(db, ["nexlink"]), [])
