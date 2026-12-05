# SPDX-License-Identifier: AGPL-3.0-only
"""Project identity, validation and application of accepted canon revisions."""
from __future__ import annotations

from pathlib import Path
import tempfile
import uuid

from ameesh import canon, canon_sync, db as db_mod, roadmap_projects as projects
from .support import PgTestCase
from . import test_canon as fixtures


def project(**overrides):
    fields = dict(type="Project", id="mobile", title="Collect offline",
                  beneficiaries=["Operators"], outcome="Save offline",
                  acceptance_criterion="One approved field test", responsible="human:alice")
    return fixtures.fiche(**(fields | overrides))


class ProjectCanonTest(PgTestCase):
    def setUp(self):
        super().setUp()
        schema = db_mod.quote_ident(self.schema)
        self.db.execute("TRUNCATE %s.roadmap_projects, %s.authenticator_syncs,"
                        " %s.canon_state CASCADE" % (schema, schema, schema))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _, self.root = fixtures.publish(tmp.name, "acme", fixtures.EXAMPLE)

    def sync(self, ref=""):
        snapshot = canon.load(self.root, ref=ref)
        return canon_sync.sync(self.db, snapshot, "atelier", trusted_ref="origin/main")

    def put(self, filename, content):
        fixtures.write(self.root, filename, content)
        return fixtures.commit_all(self.root)

    def test_unrelated_canon_commit_keeps_applicable_project_revision(self):
        self.put("projects/mobile.md", project())
        self.sync()
        key = "acme/mobile"
        original = projects.get_definition(self.db, key)
        history = projects.definition_history(self.db, key)
        unrelated = self.put("notes/member-news.md", "Field team news")
        self.assertFalse(original["revision"].endswith("@" + unrelated))
        self.assertEqual(self.sync().authenticators.status, "synced")
        self.assertEqual(projects.get_definition(self.db, key), original)
        self.assertEqual(projects.definition_history(self.db, key), history)

        changed = self.put("projects/mobile.md", project(outcome="Save and recover offline"))
        self.sync()
        revised = projects.get_definition(self.db, key)
        self.assertTrue(revised["revision"].endswith("@" + changed))
        self.assertEqual([h["revision"] for h in projects.definition_history(self.db, key)],
                         [original["revision"], revised["revision"]])

    def test_member_only_change_rechecks_project_and_reports_unresolved_owner(self):
        self.put("projects/mobile.md", project(responsible="human:casey"))
        report = self.sync().to_dict()
        errors = [f for f in report["findings"] if f.get("roadmap_project") == "mobile"]
        self.assertEqual([(f["code"], f["severity"], f["path"]) for f in errors],
                         [("project-invalid", "error", "projects/mobile.md")])
        self.assertIsNone(projects.get_definition(self.db, "acme/mobile"))

        accepted = self.put("membres/casey.md", fixtures.member_fiche("casey"))
        self.sync()
        definition = projects.get_definition(self.db, "acme/mobile")
        self.assertTrue(definition["revision"].endswith("@" + accepted))
        self.assertEqual(definition["responsible"], "human:casey")
        self.put("membres/casey.md", fixtures.fiche(type="Member", title="casey",
                                                    local_accounts=["operator@field"]))
        self.sync()
        self.assertEqual(projects.get_definition(self.db, "acme/mobile"), definition)
        self.assertEqual(len(projects.definition_history(self.db, "acme/mobile")), 1)

    def test_rename_retire_split_and_replay(self):
        first = self.put("projects/mobile.md", project())
        self.sync()
        definition = projects.get_definition(self.db, "acme/mobile")
        self.assertTrue(definition["active"])
        self.assertEqual(definition["responsible"], "human:alice")
        self.assertTrue(definition["revision"].endswith("@" + first))
        self.assertEqual(projects.list_definitions(self.db, []), [])
        self.put("projects/mobile.md", project(title="Field capture"))
        self.sync()
        self.sync()
        current = projects.get_definition(self.db, "acme/mobile")
        self.assertEqual(current["title"], "Field capture")
        self.assertEqual(len(projects.definition_history(self.db, "acme/mobile")), 2)
        fixtures.write(self.root, "projects/mobile.md", None)
        self.put("projects/north.md", project(id="north").replace(
            "---\n\n#", 'predecessors:\n  - {id: mobile, revision: "%s"}\n---\n\n#'
            % current["revision"]))
        self.sync()
        self.sync()
        selected = projects.list_definitions(self.db, ["acme/mobile", "acme/north", "acme/north"])
        self.assertEqual([r["id"] for r in selected], ["acme/north"])
        self.assertEqual(selected[0]["predecessors"][0]["id"], "acme/mobile")
        history = projects.definition_history(self.db, "acme/mobile")
        self.assertEqual([h["active"] for h in history], [True, True, False])
        self.assertFalse(projects.get_definition(self.db, "acme/mobile")["active"])

    def test_conflicts_bad_references_and_unaccepted_changes(self):
        self.put("projects/one.md", project())
        self.sync()
        original = projects.get_definition(self.db, "acme/mobile")
        self.put("projects/two.md", project())
        conflicts = [f for f in self.sync().findings if f.roadmap_project]
        self.assertEqual(len(conflicts), 2)
        self.assertTrue(all("duplicate" in f.message for f in conflicts))
        self.assertFalse(canon.blocking(conflicts).global_errors)
        fixtures.write(self.root, "projects/two.md", None)
        self.put("projects/one.md", project(related_projects=["unknown"]))
        self.assertTrue(any("unresolved local Project" in f.message for f in self.sync().findings))
        self.put("projects/one.md", project(responsible="human:missing"))
        self.assertTrue(any("unique human" in f.message for f in self.sync().findings))
        fixtures.write(self.root, "projects/one.md", project(title="Not reviewed"))
        unaccepted = fixtures.commit_all(self.root, push=False)
        self.assertEqual(self.sync(ref=unaccepted).authenticators.status, "refused")
        self.assertEqual(projects.get_definition(self.db, "acme/mobile"), original)
        self.assertEqual(len(projects.definition_history(self.db, "acme/mobile")), 1)

    def test_federated_scope_can_restore_same_member_revision(self):
        workspace = str(Path(self.root).parent)
        _, team = fixtures.publish(workspace, "team")
        fixtures.write(team, "projects/mobile.md", project())
        fixtures.write(team, "other/notes.md", "Notes")
        fixtures.commit_all(team)
        manifest = (
            "federation: '0.1'\nid: acme\nroot: acme\nmembers:\n"
            "  - id: acme\n    ref: main\n    bundle: .\n    workspace_path: acme\n"
            "  - id: team\n    ref: main\n    bundle: .\n    workspace_path: team\n"
            "extensions:\n  ameesh:\n    members:\n      team:\n        scope: ")
        for index, scope in enumerate(("projects", "other", "projects", "other", "projects")):
            if index == 3:
                fixtures.write(team, "other/notes.md", "Updated notes")
                fixtures.commit_all(team)
                self.sync()
            self.put("federation.yaml", manifest + scope + "\n")
            report = self.sync()
            self.assertEqual(report.authenticators.status, "synced", report.authenticators)
            self.sync()
        history = projects.definition_history(self.db, "acme/mobile")
        self.assertEqual([h["active"] for h in history], [True, False, True, False, True])
        self.assertEqual(history[0]["revision"], history[2]["revision"])
        self.assertIn("federation.yaml@", history[1]["revision"])
        self.assertIn("federation.yaml@", history[3]["revision"])
        self.assertTrue(history[4]["revision"].endswith("@" + fixtures.git(team, "rev-parse", "HEAD")))

    def test_execution_writer_cannot_replace_definition(self):
        self.put("projects/one.md", project())
        self.sync()
        role = "t_9653_" + uuid.uuid4().hex
        # All role grants are rolled back together with the refused mutation.
        with self.assertRaisesRegex(db_mod.DbError, "isolated canon sync role"):
            with self.db.transaction() as tx:
                tx.execute("CREATE ROLE " + role)
                tx.execute("GRANT USAGE ON SCHEMA %s TO %s" % (db_mod.quote_ident(self.schema), role))
                tx.execute("GRANT UPDATE, SELECT ON roadmap_projects TO " + role)
                tx.execute("SET LOCAL ROLE " + role)
                tx.execute("UPDATE roadmap_projects SET active=false")
        self.assertTrue(projects.get_definition(self.db, "acme/mobile")["active"])

    def test_planning_notes_are_optional_and_bounded(self):
        self.put("projects/mobile.md", project(first_milestone="Field kickoff",
                                               target="2027-Q1"))
        self.sync()
        definition = projects.get_definition(self.db, "acme/mobile")
        self.assertEqual((definition["first_milestone"], definition["target"]),
                         ("Field kickoff", "2027-Q1"))
        for field, value in (("first_milestone", "''"), ("target", "x" * 201),
                             ("first_milestone", '"two\\nlines"'), ("target", 12)):
            with self.subTest(field=field):
                self.put("projects/mobile.md", project(**{field: value}))
                report = self.sync().to_dict()
                errors = [f for f in report["findings"] if f.get("roadmap_project") == "mobile"]
                self.assertEqual([f["code"] for f in errors], ["project-invalid"])

    def test_agent_date_delegate_resolves_in_the_canon(self):
        card = project().replace(
            "responsible: human:alice",
            "responsible: human:alice\ndelegates:\n  dates: [agent:ouvrier]")
        self.put("projects/mobile.md", card)
        self.sync()
        definition = projects.get_definition(self.db, "acme/mobile")
        self.assertEqual(definition["delegates"]["dates"], ["agent:ouvrier"])
        self.put("projects/mobile.md", card.replace("agent:ouvrier", "agent:missing"))
        report = self.sync().to_dict()
        errors = [f for f in report["findings"] if f.get("roadmap_project") == "mobile"]
        self.assertEqual([f["code"] for f in errors], ["project-invalid"])

    def test_invalid_fields_and_independent_origins(self):
        self.put("projects/one.md", project())
        snapshot = canon.load(self.root)
        for field, value in (("id", ""), ("title", ""), ("beneficiaries", []),
                             ("outcome", None), ("acceptance_criterion", 123),
                             ("documents", [{}]), ("products", "product-id"),
                             ("predecessors", ["mobile"]), ("related_projects", [{}])):
            with self.subTest(field=field):
                card = snapshot.roadmap_projects[0]
                old = dict(card.data)
                card.data[field] = value
                self.assertTrue(projects.validate(snapshot))
                card.data = old
        self.sync()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        _, other = fixtures.publish(tmp.name, "factory", fixtures.EXAMPLE)
        fixtures.write(other, "projects/one.md", project(title="Another outcome"))
        fixtures.commit_all(other)
        canon_sync.sync(self.db, canon.load(other, default=False), "atelier", trusted_ref="origin/main")
        self.assertEqual([r["id"] for r in projects.list_definitions(self.db)],
                         ["acme/mobile", "factory/mobile"])
