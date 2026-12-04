# SPDX-License-Identifier: AGPL-3.0-only
"""Explicit project membership across teams, concurrency and reader permissions."""
from concurrent.futures import ThreadPoolExecutor
import dataclasses
import secrets
import uuid
from threading import Barrier
from unittest import mock

from ameesh import agent_rename, registry, work
from ameesh import roadmap_project_links as links
from ameesh import storage
from .support import PgTestCase


class ProjectLinksTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE roadmap_projects CASCADE")
        self.db.execute("""
            INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)
            SELECT 'acme/' || id, 'acme', id, 'main@abc', '{"responsible":"human:alex","delegates":{"links":["agent:p9654-alpha"]}}'::jsonb, true
              FROM (VALUES ('routing'), ('inspection')) AS v(id)
        """)

    def lot(self, title, package_id=None):
        return self.db.query(
            "INSERT INTO work_items (title, team, app, package_id)"
            " VALUES (%s, 'field', 'acme/routing', %s) RETURNING id",
            (title, package_id))[0]["id"]

    def package(self, ident, kind, parent=None, canon="acme"):
        storage.of(self.db).packages.upsert(dict(id=ident, kind=kind, title=ident,
            parent=parent, canon=canon, canon_ref="acme:work.md@abc"))

    def change(self, kind, target, version, request, *, db=None, **overrides):
        params = dict(target_kind=kind, target_id=target, expected_version=version,
                      expected_revision="main@abc", request_id=request,
                      actor="human:alex", action="attach", relation="contribution")
        return links.change_link(db or self.db, overrides.pop("project_id", "acme/routing"),
                                 **(params | overrides))

    def test_epic_direct_cross_team_and_shared_prerequisite(self):
        self.package("routes", "epic")
        self.package("solver", "lot", "routes")
        child = self.lot("Compute tours", "solver")
        direct = self.lot("Field acceptance")
        shared = self.lot("Access")
        self.lot("Same project label and repository")
        self.change("package", "routes", 0, "epic")
        self.change("lot", child, 1, "also-direct")
        self.change("lot", direct, 2, "field")
        self.change("lot", shared, 3, "access", relation="prerequisite")
        self.change("lot", shared, 0, "access", relation="prerequisite", project_id="acme/inspection")
        self.change("lot", direct, 1, "field", project_id="acme/inspection")
        view = links.project_work(self.db, "acme/routing")
        self.assertEqual([lot["id"] for lot in view["lots"]], [child, direct])
        self.assertEqual([p["packages"] for p in view["lots"][0]["paths"]], [[], ["routes", "solver"]])
        self.assertEqual([lot["id"] for lot in view["prerequisites"]], [shared])
        self.assertEqual(len(view["links"]), 4)
        self.assertEqual(links.portfolio_work(self.db, ["acme/inspection", "acme/routing", "acme/routing"]),
                         {"lots": [child, direct], "prerequisites": [shared]})
        reverse = links.affected_projects(self.db, shared)
        self.assertEqual([(r["project_id"], r["relations"]) for r in reverse],
                         [("acme/inspection", ["prerequisite"]), ("acme/routing", ["prerequisite"])])
        self.assertEqual(self.db.query("SELECT team, state, assignee FROM work_items WHERE id = %s", (child,)),
                         [{"team": "field", "state": "intake", "assignee": None}])

    def test_epic_and_child_package_preserve_paths_and_independent_roles(self):
        self.package("routes", "epic")
        self.package("solver", "lot", "routes")
        child = self.lot("Compute tours", "solver")
        self.change("package", "routes", 0, "epic")
        self.change("package", "solver", 1, "child")
        self.change("lot", child, 2, "access", relation="prerequisite")
        view = links.project_work(self.db, "acme/routing")
        self.assertEqual([lot["id"] for lot in view["lots"]], [child])
        self.assertCountEqual([path["packages"] for path in view["lots"][0]["paths"]],
                              [["routes", "solver"], ["solver"]])
        self.assertEqual([lot["id"] for lot in view["prerequisites"]], [child])
        self.change("lot", child, 3, "remove-access", action="detach", relation="prerequisite")
        after = links.project_work(self.db, "acme/routing")
        self.assertEqual(after["lots"], view["lots"])
        self.assertEqual(after["prerequisites"], [])

    def test_receipts_conflicts_and_rollback(self):
        lot = self.lot("First")
        first = self.change("lot", lot, 0, "attach-1")
        self.assertEqual(first["revision"], "main@abc")
        self.assertTrue(first["recorded_at"].endswith("Z"))
        self.assertEqual(links.link_history(self.db, "acme/routing"), [first])
        with self.assertRaises(links.LinkError):
            self.change("lot", lot, 0, "attach-1", actor="other")
        with self.assertRaises(links.LinkError):
            self.change("lot", lot, 1, "new", expected_revision="old", action="detach")
        with self.assertRaises(links.LinkError):
            self.change("package", "does-not-exist", 1, "new")
        second = self.change("lot", lot, 1, "detach-1", action="detach")
        self.assertEqual(self.change("lot", lot, 0, "attach-1"), first)
        self.assertEqual(links.project_work(self.db, "acme/routing")["links"], [])
        self.assertEqual(links.affected_projects(self.db, lot), [])
        self.assertEqual(links.link_history(self.db, "acme/routing"), [first, second])

    def test_empty_package_and_reassignment_to_another_canon(self):
        self.package("routes", "epic")
        receipt = self.change("package", "routes", 0, "a")
        before = links.project_work(self.db, "acme/routing")
        self.assertEqual(len(before["links"]), 1)
        self.assertEqual(before["lots"], [])
        storage.of(self.db).packages.retire(["routes"])
        self.package("routes", "epic", canon="other")
        lot = self.lot("Unrelated", "routes")
        self.assertEqual(links.project_work(self.db, "acme/routing")["lots"], [])
        self.assertEqual(links.affected_projects(self.db, lot), [])
        self.assertEqual(links.link_history(self.db, "acme/routing"), [receipt])
        self.assertEqual(self.change("package", "routes", 0, "a"), receipt)
        detached = self.change("package", "routes", 1, "d", action="detach")
        self.assertEqual(links.link_history(self.db, "acme/routing"), [receipt, detached])
        self.assertEqual(self.change("package", "routes", 1, "d", action="detach"), detached)
        storage.of(self.db).packages.retire(["routes"])
        self.package("routes", "epic")
        self.assertEqual(links.project_work(self.db, "acme/routing")["links"], [])

    def test_detach_distinguishes_open_attachments_after_reassignment(self):
        self.package("routes", "epic")
        self.change("package", "routes", 0, "attach-acme")
        storage.of(self.db).packages.retire(["routes"])
        self.package("routes", "epic", canon="other")
        self.change("package", "routes", 1, "attach-other")
        storage.of(self.db).packages.retire(["routes"])
        self.package("routes", "epic", canon="third")
        with self.assertRaisesRegex(links.LinkError, "ambiguous"):
            self.change("package", "routes", 2, "detach", action="detach")
        storage.of(self.db).packages.retire(["routes"])
        self.package("routes", "epic", canon="other")
        self.change("package", "routes", 2, "detach", action="detach")
        self.assertEqual(links.project_work(self.db, "acme/routing")["links"], [])
        storage.of(self.db).packages.retire(["routes"])
        self.package("routes", "epic")
        self.assertEqual(len(links.project_work(self.db, "acme/routing")["links"]), 1)

    def test_reordering_default_canon_preserves_the_attachment(self):
        self.db.execute("INSERT INTO canon_state (host, canon, canon_id, status)"
                        " VALUES (%s, '', 'acme', 'ok')", (self.cfg.host,))
        self.package("routes", "epic", canon=None)
        lot = self.lot("Tours", "routes")
        self.change("package", "routes", 0, "a")
        with self.db.transaction() as tx:
            st = storage.of(tx).canon
            st.rebase_default(self.cfg.host, "acme", "other")
            st.set_default_id(self.cfg.host, "other")
        self.assertEqual([entry["project_id"] for entry in links.affected_projects(self.db, lot)],
                         ["acme/routing"])
        self.assertEqual(len(links.link_history(self.db, "acme/routing")), 1)

    def test_attach_keeps_an_unidentified_default_canon(self):
        # A canon identified from its directory has no federation id:
        # canon_state.canon_id stays NULL, so NULL is the default every reader
        # resolves and the attachment must stay visible.
        self.db.execute("INSERT INTO canon_state (host, canon, canon_id, status) VALUES"
                        " ('canon-a', '', NULL, 'ok'), ('canon-b', '', NULL, 'ok')")
        self.addCleanup(self.db.execute, "DELETE FROM canon_state"
                        " WHERE host IN ('canon-a', 'canon-b')")
        self.package("routes", "epic", canon=None)
        self.change("package", "routes", 0, "a")
        self.assertIsNone(self.db.query(
            "SELECT package_canon FROM roadmap_project_link_events")[0]["package_canon"])
        self.assertEqual(len(links.project_work(self.db, "acme/routing")["links"]), 1)

    def test_attach_keeps_the_shared_default_when_hosts_agree(self):
        self.db.execute("INSERT INTO canon_state (host, canon, canon_id, status) VALUES"
                        " ('canon-a', '', 'acme', 'ok'), ('canon-b', '', 'acme', 'ok')")
        self.addCleanup(self.db.execute, "DELETE FROM canon_state"
                        " WHERE host IN ('canon-a', 'canon-b')")
        self.package("routes", "epic", canon=None)
        self.change("package", "routes", 0, "a")
        self.assertEqual(self.db.query(
            "SELECT package_canon FROM roadmap_project_link_events")[0]["package_canon"], "acme")
        self.assertEqual(len(links.project_work(self.db, "acme/routing")["links"]), 1)

    def test_attach_refuses_an_unresolved_default_canon(self):
        self.db.execute("INSERT INTO canon_state (host, canon, canon_id, status) VALUES"
                        " ('canon-a', '', 'acme', 'ok'), ('canon-b', '', 'other', 'ok')")
        self.addCleanup(self.db.execute, "DELETE FROM canon_state"
                        " WHERE host IN ('canon-a', 'canon-b')")
        self.package("routes", "epic", canon=None)
        with self.assertRaisesRegex(links.LinkError, "default canon unresolved"):
            self.change("package", "routes", 0, "a")
        self.assertEqual(links.link_history(self.db, "acme/routing"), [])
        self.assertEqual(links.project_work(self.db, "acme/routing")["links"], [])

    def test_two_clients_cannot_overwrite_the_same_revision(self):
        lots = [self.lot("One"), self.lot("Two")]
        start = Barrier(2, timeout=10)
        def attempt(ident):
            db = self.connect()
            try:
                start.wait()
                self.change("lot", ident, 0, str(ident), db=db)
                return True
            except links.LinkError:
                return False
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, lots), [True, False])
        self.assertEqual(links.project_work(self.db, "acme/routing")["link_version"], 1)

    def test_row_permissions_hide_project_lot_and_history(self):
        seen = self.lot("Visible")
        hidden = self.lot("Confidential")
        self.change("lot", seen, 0, "public")
        self.change("lot", hidden, 1, "private")
        self.change("lot", seen, 0, "other-project", project_id="acme/inspection")
        self.package("private-epic", "epic")
        self.change("package", "private-epic", 2, "hidden-package")
        storage.of(self.db).packages.retire(["private-epic"])
        self.package("private-epic", "epic", canon="other")
        # PostgreSQL roles are cluster-wide: create the disposable reader in
        # the same transaction as its policies and roll back the entire fixture.
        role = self.schema + "_reader"
        class EndFixture(Exception):
            pass
        with self.assertRaises(EndFixture), self.db.transaction() as tx:
            tx.execute(f'CREATE ROLE "{role}"')
            tx.execute(f'GRANT USAGE ON SCHEMA "{self.schema}" TO "{role}"')
            tx.execute(f'GRANT SELECT ON roadmap_projects, roadmap_project_link_events,'
                       f' work_packages, work_items, canon_state TO "{role}"')
            tx.execute("ALTER TABLE roadmap_projects ENABLE ROW LEVEL SECURITY")
            tx.execute("CREATE POLICY visible_projects ON roadmap_projects USING (local_id='routing')")
            tx.execute("ALTER TABLE work_items ENABLE ROW LEVEL SECURITY")
            tx.execute("CREATE POLICY visible_lots ON work_items USING (title='Visible')")
            tx.execute("ALTER TABLE work_packages ENABLE ROW LEVEL SECURITY")
            tx.execute("CREATE POLICY visible_packages ON work_packages USING (canon='acme')")
            tx.execute(f'SET LOCAL ROLE "{role}"')
            self.assertEqual([r["project_id"] for r in links.affected_projects(tx, seen)], ["acme/routing"])
            self.assertEqual(links.affected_projects(tx, hidden), [])
            view = links.project_work(tx, "acme/routing")
            self.assertEqual([r["id"] for r in view["lots"]], [seen])
            self.assertEqual([r["request_id"] for r in links.link_history(tx, "acme/routing")], ["public"])
            raise EndFixture()

    # -- #9655 : the replay follows `ameesh agent rename` -------------------

    def test_replay_after_agent_rename_returns_the_original_receipt(self):
        from ameesh import db as db_mod
        from .test_6881_bureau_role_limite import _dsn_for

        for name in ("p9654-alpha", "p9654-gamma"):
            registry.upsert(self.db, name, host=self.cfg.host, harness="codex")
        spellings = "{p9654-alpha,p9654-beta,p9654-gamma}"
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = ANY(%s::text[])"
                        " OR aliases && %s::text[]", (spellings, spellings))
        role = "t_links_" + uuid.uuid4().hex[:10]
        password = secrets.token_hex(16)
        quoted = db_mod.quote_ident(role)
        self.db.execute(f"CREATE ROLE {quoted} LOGIN PASSWORD '{password}'")
        self.addCleanup(self.db.execute, f"DROP ROLE IF EXISTS {quoted}")
        self.addCleanup(self.db.execute, f"DROP OWNED BY {quoted}")
        self.db.execute("INSERT INTO limited_logins(rolname, agent, host) VALUES (%s, %s, %s)",
                        (role, "p9654-alpha", self.cfg.host))
        self.addCleanup(self.db.execute, "DELETE FROM limited_logins WHERE rolname=%s", (role,))
        binding = self.db.query("INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
                                "VALUES (%s,'codex',%s,'p9654-alpha','test') RETURNING id",
                                (role, self.cfg.host))[0]["id"]
        self.addCleanup(self.db.execute, "DELETE FROM session_bindings WHERE id=%s", (binding,))
        self.db.execute(f'GRANT USAGE ON SCHEMA "{self.schema}" TO {quoted}')
        # #9768: the invoker guard reads its enrollment and its active binding,
        # and no longer executes a SECURITY DEFINER helper.
        self.db.execute(f"GRANT SELECT ON roadmap_projects, roadmap_project_link_events, work_items, "
                        f"work_packages, canon_state, agent_registry, limited_logins, session_bindings, "
                        f"schema_non_additive_migrations TO {quoted}")
        self.db.execute(f"GRANT INSERT ON roadmap_project_link_events TO {quoted}")
        limited = db_mod.connect(dataclasses.replace(self.cfg, dsn=_dsn_for(role, password)))
        self.addCleanup(limited.close)
        lot = self.lot("Renamed author")
        attached = self.change("lot", lot, 0, "attach", actor="p9654-alpha", db=limited, binding_id=binding)
        detached = self.change("lot", lot, 1, "detach", actor="p9654-alpha", action="detach", db=limited, binding_id=binding)
        with mock.patch.object(work, "corrector", return_value="human:owner"):
            agent_rename.rename(self.cfg, self.db, "p9654-alpha", "p9654-beta", reason="test #9655")
        for receipt, version, request, action in ((attached, 0, "attach", "attach"),
                                                  (detached, 1, "detach", "detach")):
            with self.subTest(action=action):
                self.assertEqual(receipt["actor"], "p9654-alpha")
                for actor in ("p9654-beta", "p9654-alpha"):
                    self.assertEqual(self.change("lot", lot, version, request, actor=actor,
                                                 action=action), receipt)
                with self.assertRaisesRegex(links.LinkError, "already used"):
                    self.change("lot", lot, version, request, actor="p9654-gamma", action=action)
        self.assertEqual([row["actor"] for row in links.link_history(self.db, "acme/routing")],
                         ["p9654-alpha", "p9654-alpha"])
