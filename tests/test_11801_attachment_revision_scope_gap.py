# SPDX-License-Identifier: AGPL-3.0-only
"""#11801: attachment revision, scope gap and explicit re-attachment reason."""
from __future__ import annotations

import argparse
import json

from ameesh import mesh_cli
from ameesh import roadmap_portfolio as portfolio
from ameesh import roadmap_project_lifecycle as lifecycle
from ameesh import roadmap_project_links as links
from .support import PgTestCase


class AttachmentRevisionTest(PgTestCase):
    project_id = "test/11801"
    r1 = "main@r1"
    r2 = "main@r2"
    owner = "human:jo"
    source = {"kind": "decision", "ref": "plan-11801"}

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE roadmap_projects CASCADE")
        self.definition = {
            "title": "Collect offline",
            "outcome": "Operators survive a network outage",
            "acceptance_criterion": "Field trial passes",
            "beneficiaries": ["Field team"],
            "responsible": self.owner,
            "first_milestone": "Kickoff",
            "target": "2027-Q1",
            "products": [],
            "documents": [],
            "related_projects": [],
            "predecessors": [],
        }
        self.db.execute(
            "INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)"
            " VALUES (%s, 'test', '11801', %s, %s::jsonb, true)",
            (self.project_id, self.r1, json.dumps(self.definition)))
        self.db.execute(
            "INSERT INTO roadmap_project_revisions (project_id, revision, definition, active)"
            " VALUES (%s, %s, %s::jsonb, true)",
            (self.project_id, self.r1, json.dumps(self.definition)))
        self.lot_id = self.db.query(
            "INSERT INTO work_items (title) VALUES ('Field trial lot') RETURNING id"
        )[0]["id"]

    def make_milestone(self, *, expected_version=0, revision=None):
        return lifecycle.apply(
            self.db, self.project_id, actor=self.owner,
            revision=revision or self.r1, expected_version=expected_version,
            decision_id="milestone-1", operation="milestone",
            data={"id": "trial", "title": "Field trial", "kind": "acceptance"},
            source=self.source)

    def attach(self, *, version=0, revision=None, request="attach-1", **kwargs):
        return links.change_link(
            self.db, self.project_id, target_kind="lot", target_id=self.lot_id,
            relation="contribution", action="attach", actor=self.owner,
            expected_revision=revision or self.r1, expected_version=version,
            request_id=request, **kwargs)

    def rewrite(self, **changes):
        definition = dict(self.definition, **changes)
        self.db.execute(
            "INSERT INTO roadmap_project_revisions (project_id, revision, definition, active)"
            " VALUES (%s, %s, %s::jsonb, true)",
            (self.project_id, self.r2, json.dumps(definition)))
        self.db.execute(
            "UPDATE roadmap_projects SET revision=%s, definition=%s::jsonb WHERE id=%s",
            (self.r2, json.dumps(definition), self.project_id))
        return definition

    def observe(self, *, expected_version=1, revision=None):
        return lifecycle.apply(
            self.db, self.project_id, actor=self.owner,
            revision=revision or self.r2, expected_version=expected_version,
            decision_id="observe-1", operation="observe",
            data={"milestone": "trial", "date": "2027-02-09",
                  "proof": {"kind": "evidence", "ref": "trial-report"}},
            source=self.source)

    def read(self, command, **kwargs):
        with self.db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            return portfolio.read(tx, argparse.Namespace(command=command, **kwargs))

    def test_rewritten_contract_lists_gap_blocks_milestone_and_reattach_clears_it(self):
        self.make_milestone()
        receipt = self.attach()
        self.assertEqual(receipt["revision"], self.r1)
        self.rewrite(acceptance_criterion="Field trial passes without data loss")

        view = links.project_work(self.db, self.project_id)
        lot = view["lots"][0]
        self.assertEqual(lot["attached_revision"], self.r1)
        self.assertEqual(lot["attached_revisions"], [self.r1])
        self.assertEqual(lot["scope_gap"], ["acceptance_criterion"])
        path = lot["paths"][0]
        self.assertEqual(path["attached_revision"], self.r1)
        self.assertEqual(path["scope_gap"], ["acceptance_criterion"])
        self.assertEqual(view["links"][0]["attached_revision"], self.r1)
        self.assertEqual(view["links"][0]["scope_gap"], ["acceptance_criterion"])

        affected = links.affected_projects(self.db, self.lot_id)
        self.assertEqual(affected[0]["scope_gap"], ["acceptance_criterion"])
        self.assertEqual(affected[0]["attached_revisions"], [self.r1])
        self.assertEqual(affected[0]["paths"][0]["attached_revision"], self.r1)
        self.assertEqual(affected[0]["paths"][0]["scope_gap"], ["acceptance_criterion"])

        detail = self.read("get", project=self.project_id)
        self.assertEqual(detail["work"]["lots"][0]["scope_gap"], ["acceptance_criterion"])
        self.assertEqual(detail["work"]["lots"][0]["attached_revision"], self.r1)
        inverse = self.read("affected", lot=self.lot_id)
        self.assertEqual(inverse["projects"][0]["paths"][0]["scope_gap"],
                         ["acceptance_criterion"])
        gantt = self.read("gantt", id=[self.project_id])
        gantt_lot = gantt["projects"][0]["lots"][0]
        self.assertEqual(gantt_lot["attached_revision"], self.r1)
        self.assertEqual(gantt_lot["scope_gap"], ["acceptance_criterion"])

        shown = mesh_cli.work_detail(self.cfg, self.db, self.lot_id)
        self.assertEqual(shown["roadmap_projects"][0]["project_id"], self.project_id)
        shown_path = shown["roadmap_projects"][0]["paths"][0]
        self.assertEqual(shown_path["attached_revision"], self.r1)
        self.assertEqual(shown_path["scope_gap"], ["acceptance_criterion"])

        with self.assertRaisesRegex(lifecycle.LifecycleError,
                                    "scope changed.*re-attach.*reason"):
            self.observe()
        self.assertEqual(lifecycle.read(self.db, self.project_id)["version"], 1)

        reattached = self.attach(version=1, revision=self.r2, request="reattach-1",
                                 reason="Accept revised acceptance criterion")
        self.assertEqual((reattached["revision"], reattached["action"],
                          reattached["reason"]), (self.r2, "attach",
                                                  "Accept revised acceptance criterion"))
        cleared = links.project_work(self.db, self.project_id)
        self.assertEqual(cleared["lots"][0]["attached_revision"], self.r2)
        self.assertEqual(cleared["lots"][0]["scope_gap"], [])
        self.assertEqual(links.link_history(self.db, self.project_id)[-1]["reason"],
                         "Accept revised acceptance criterion")

        # Idempotent replay returns the original receipt; a different reason
        # under the same request ID is refused.
        self.assertEqual(
            self.attach(version=1, revision=self.r2, request="reattach-1",
                        reason="Accept revised acceptance criterion"),
            reattached)
        with self.assertRaisesRegex(links.LinkError, "different change"):
            self.attach(version=1, revision=self.r2, request="reattach-1",
                        reason="Another reason")
        observed = self.observe(expected_version=1, revision=self.r2)
        self.assertEqual(observed["data"]["milestone"], "trial")

    def test_revision_without_contract_change_has_no_gap(self):
        self.make_milestone()
        self.attach()
        self.rewrite(title="Collect offline — renamed", beneficiaries=["Field team", "Support"])

        lot = links.project_work(self.db, self.project_id)["lots"][0]
        self.assertEqual(lot["attached_revision"], self.r1)
        self.assertEqual(lot["scope_gap"], [])
        self.assertEqual(lot["paths"][0]["scope_gap"], [])
        self.assertEqual(links.affected_projects(self.db, self.lot_id)[0]["scope_gap"], [])
        observed = self.observe(expected_version=1, revision=self.r2)
        self.assertEqual(observed["data"]["milestone"], "trial")

    def test_reattach_requires_a_reason_and_initial_attach_forbids_one(self):
        self.make_milestone()
        self.attach()
        self.rewrite(acceptance_criterion="Revised criterion")
        with self.assertRaisesRegex(links.LinkError, "requires a reason"):
            self.attach(version=1, revision=self.r2, request="no-reason")
        with self.assertRaisesRegex(links.LinkError, "nonempty"):
            self.attach(version=1, revision=self.r2, request="blank", reason="  ")
        other = self.db.query(
            "INSERT INTO work_items (title) VALUES ('Second lot') RETURNING id")[0]["id"]
        with self.assertRaisesRegex(links.LinkError, "only accompanies a reattachment"):
            links.change_link(
                self.db, self.project_id, target_kind="lot", target_id=other,
                relation="contribution", action="attach", actor=self.owner,
                expected_revision=self.r2, expected_version=1,
                request_id="fresh-with-reason", reason="not a reattachment")
        self.attach(version=1, revision=self.r2, request="reattach-1", reason="Adopt r2")
        with self.assertRaisesRegex(links.LinkError, "already attached"):
            self.attach(version=2, revision=self.r2, request="same-revision",
                        reason="Nothing changed")

    def test_sql_guard_refuses_reattach_without_reason(self):
        from ameesh import db as database
        from ameesh.storage.postgres import roadmap_project_links as link_store
        self.make_milestone()
        self.attach()
        self.rewrite(acceptance_criterion="Revised criterion")
        with self.assertRaisesRegex(database.DbError, "reattachment requires a reason"):
            with self.db.transaction() as tx:
                link_store.append(
                    tx, self.project_id, 2, "raw-no-reason", self.r2, "attach",
                    "contribution", self.lot_id, None, None, self.owner,
                    "verified", None, reason=None)
        with self.db.transaction() as tx:
            receipt = link_store.append(
                tx, self.project_id, 2, "raw-with-reason", self.r2, "attach",
                "contribution", self.lot_id, None, None, self.owner,
                "verified", None, reason="Acknowledge revised criterion")
        self.assertEqual((receipt["revision"], receipt["reason"]),
                         (self.r2, "Acknowledge revised criterion"))
        self.assertEqual(links.project_work(self.db, self.project_id)["lots"][0]["scope_gap"], [])

    def test_decision_contract_carries_reason_only_on_attach(self):
        base = {
            "schema": portfolio.DECISION_SCHEMA, "operation": "attach",
            "decision_id": "attach-1", "revision": self.r2, "expected_version": 1,
            "reason": "Accept revised criterion",
            "data": {"relation": "contribution", "target_kind": "lot",
                     "target_id": self.lot_id},
        }
        self.assertEqual(portfolio.parse_decision(json.dumps(base)), base)
        for operation in ("detach", "verify"):
            doc = dict(base, operation=operation)
            if operation == "verify":
                doc["approval"] = {"human": self.owner, "at": "2026-12-04T18:30:00Z",
                                   "ref": "approval-1"}
            with self.subTest(operation=operation), self.assertRaisesRegex(
                    ValueError, "unknown fields"):
                portfolio.parse_decision(json.dumps(doc))
