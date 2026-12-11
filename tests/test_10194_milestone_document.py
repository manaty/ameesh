# SPDX-License-Identifier: AGPL-3.0-only
"""#10194: a project milestone names a card document by typed reference."""
from __future__ import annotations

import json
import types
import unittest
from unittest import mock

from ameesh import db as database
from ameesh import roadmap_gantt, roadmap_projects, roadmap_project_lifecycle as lifecycle

from .support import PgTestCase
from . import test_9802_roadmap_delegations as delegations
from .test_9802_roadmap_delegations import APPROVAL, SOURCE, _ProjectFixture

EPIC = {"type": "github-epic", "ref": "acme/app#12"}
SPEC = {"type": "spec", "ref": "docs/routing.md", "revision": "r2"}
DOCUMENTS = [EPIC, SPEC,
             {"type": "spec", "ref": "docs/multi.md", "revision": "r1"},
             {"type": "spec", "ref": "docs/multi.md", "revision": "r2"},
             {"type": "note", "ref": "docs/twice.md"}, {"type": "note", "ref": "docs/twice.md"}]


def _documents(test, documents):
    test.db.execute(
        "UPDATE roadmap_projects SET definition = definition || %s::jsonb WHERE id = %s",
        (json.dumps({"title": "Routing", "documents": documents}), test.project))


class _DocumentFixture(_ProjectFixture):
    def setUp(self):
        super().setUp()
        _documents(self, DOCUMENTS)

    def milestone(self, ident, document=None, **kwargs):
        data = {"id": ident, "title": ident.title(), "kind": "delivery"}
        if document is not None:
            data["document"] = document
        return self.apply("milestone", data, **kwargs)


class MilestoneDocumentTest(_DocumentFixture, PgTestCase):
    def test_reference_is_stored_and_rendered_by_get_and_gantt(self):
        event = self.milestone("epic-12", EPIC, approval=None, binding=False,
                               actor=self.owner)
        self.assertEqual(event["after"]["milestone"]["document"], EPIC)
        self.assertEqual(event["data"]["document"], EPIC)
        milestone = self.view()["milestones"][0]
        self.assertEqual(milestone["document"], EPIC)
        self.assertNotIn("document_missing", milestone)
        self.assertIsNone(milestone["scope"])
        gantt = roadmap_gantt.read(self.db, [self.project])
        self.assertEqual(gantt["projects"][0]["milestones"][0]["document"], EPIC)

    def test_delegated_milestone_with_document_keeps_it_through_dates(self):
        event = self.milestone("spec", SPEC)
        self.assertTrue(event["delegated"])
        self.apply("accept-target", {"milestone": "spec",
                                     "date": {"precision": "month", "value": "2027-02"}})
        self.assertEqual(self.view()["milestones"][0]["document"], SPEC)

    def test_unknown_type_ref_or_revision_is_refused(self):
        for label, document in (
                ("unknown type", dict(EPIC, type="epic")),
                ("typo in ref", dict(EPIC, ref="acme/app#21")),
                ("other revision", dict(SPEC, revision="r1")),
                ("revision the card does not pin", dict(EPIC, revision="r1")),
                ("extra key", dict(EPIC, url="https://x")),
                ("missing ref", {"type": "github-epic"}),
                ("blank type", dict(EPIC, type=" ")),
                ("not an object", "github-epic:acme/app#12")):
            with self.subTest(label=label), self.assertRaises(lifecycle.LifecycleError):
                self.milestone("m", document)
        self.assertEqual(self.view()["version"], 0)

    def test_pinned_card_revision_and_ambiguity(self):
        # The card pins r2; a reference omitting the revision names that entry.
        unpinned = {"type": "spec", "ref": "docs/routing.md"}
        self.assertEqual(self.milestone("routing", unpinned)["after"]["milestone"]["document"],
                         unpinned)
        # Two revisions of one document: the reference must name its revision.
        with self.assertRaisesRegex(lifecycle.LifecycleError, "several revisions"):
            self.milestone("multi", {"type": "spec", "ref": "docs/multi.md"})
        self.milestone("multi", {"type": "spec", "ref": "docs/multi.md", "revision": "r1"})
        # Identical duplicate entries are one document.
        self.milestone("twice", {"type": "note", "ref": "docs/twice.md"})
        self.assertEqual(self.view()["version"], 3)

    def test_stale_card_revision_is_refused(self):
        with self.assertRaisesRegex(lifecycle.LifecycleError, "canonical revision"):
            lifecycle.apply(self.db, self.project, actor="p9802", revision="canonical-11",
                            expected_version=0, decision_id="old", operation="milestone",
                            data={"id": "m", "title": "M", "kind": "delivery",
                                  "document": EPIC},
                            source=SOURCE, approval=APPROVAL, binding_id=self.binding)

    def test_removed_card_entry_marks_the_milestone_and_finds_it_at_sync(self):
        self.milestone("epic-12", EPIC)
        self.milestone("plain")
        _documents(self, [SPEC])
        milestones = {item["id"]: item for item in self.view()["milestones"]}
        self.assertIs(milestones["epic-12"]["document_missing"], True)
        self.assertNotIn("document_missing", milestones["plain"])
        # The journal keeps the original projection.
        self.assertNotIn("document_missing",
                         self.view()["history"][0]["after"]["milestone"])
        card = types.SimpleNamespace(path="projects/routing.md", member="acme",
                                     untrusted=False)
        definition = {"id": self.project, "documents": [SPEC]}
        with mock.patch.object(roadmap_projects, "_compile",
                               return_value=([(card, definition)], [])):
            findings = roadmap_projects.document_findings(self.db, object())
        self.assertEqual([(f.code, f.severity, f.roadmap_project) for f in findings],
                         [("project-milestone-document-missing", "warning", self.project)])
        self.assertIn("epic-12", findings[0].message)
        definition["documents"] = DOCUMENTS
        with mock.patch.object(roadmap_projects, "_compile",
                               return_value=([(card, definition)], [])):
            self.assertEqual(roadmap_projects.document_findings(self.db, object()), [])

    def test_milestone_without_document_is_unchanged(self):
        event = self.milestone("plain", None, approval=None, binding=False, actor=self.owner)
        self.assertEqual(event["after"], {"milestone": {
            "id": "plain", "title": "Plain", "kind": "delivery", "scope": None,
            "initial_target": None, "forecast": None, "actual": None}})


class MilestoneDocumentSqlGuardTest(delegations.DelegatedAgentSqlGuardTest):
    """The 0659 guard: the delegated milestone with its exact document projection."""

    def setUp(self):
        super().setUp()
        _documents(self, DOCUMENTS)

    def _after(self, data):
        return {"milestone": dict(data, scope=None, initial_target=None, forecast=None,
                                  actual=None)}

    def test_limited_login_records_a_milestone_document(self):
        event = self.apply_as_limited("milestone", {"id": "epic-12", "title": "Epic 12",
                                                    "kind": "delivery", "document": EPIC})
        self.assertEqual(event["after"]["milestone"]["document"], EPIC)

    def test_guard_accepts_the_exact_projection_and_refuses_the_rest(self):
        data = {"id": "epic-12", "title": "Epic 12", "kind": "delivery", "document": EPIC}
        version = 0
        refused = (
            ("unknown document", dict(data, document=dict(EPIC, ref="acme/app#21")), None,
             "not a document of this card"),
            ("ambiguous revision", dict(data, document={"type": "spec",
                                                        "ref": "docs/multi.md"}), None,
             "several revisions"),
            ("other revision", dict(data, document=dict(SPEC, revision="r1")), None,
             "not a document of this card"),
            ("extra document key", dict(data, document=dict(EPIC, url="x")), None,
             "invalid delegated milestone"),
            ("projection differs", data,
             {"milestone": dict(self._after(data)["milestone"], document=SPEC)},
             "invalid delegated milestone"),
            ("projection drops it", data,
             {"milestone": {k: v for k, v in self._after(data)["milestone"].items()
                            if k != "document"}},
             "invalid delegated milestone"),
            ("projection invents it", {k: v for k, v in data.items() if k != "document"},
             self._after(data), "invalid delegated milestone"))
        for label, payload, after, message in refused:
            with self.subTest(label=label), \
                    self.assertRaisesRegex(database.DbError, message):
                self.raw(self.decision("milestone", payload, version=version),
                         {"milestone": None}, after or self._after(payload),
                         binding=self.binding)
        receipt = self.raw(self.decision("milestone", data, version=version),
                           {"milestone": None}, self._after(data), binding=self.binding)
        self.assertEqual(receipt["after"]["milestone"]["document"], EPIC)
        plain = {"id": "plain", "title": "Plain", "kind": "delivery"}
        self.raw(self.decision("milestone", plain, version=1), {"milestone": None},
                 self._after(plain), binding=self.binding)
        self.assertEqual(lifecycle.read(self.db, self.project)["version"], 2)


class MilestoneDocumentMigrationTest(PgTestCase):
    def test_migration_replays(self):
        from .support import REPO
        import os
        path = os.path.join(REPO, "src", "ameesh", "migrations",
                            "0659_roadmap_milestone_document.sql")
        with open(path, encoding="utf-8") as handle:
            sql = handle.read()
        self.db.execute(sql)
        self.db.execute(sql)


# Only the 0659 cases run here; the inherited #9802 cases run in their module.
for _name in dir(delegations.DelegatedAgentSqlGuardTest):
    if _name.startswith("test_"):
        setattr(MilestoneDocumentSqlGuardTest, _name, None)

if __name__ == "__main__":
    unittest.main()
