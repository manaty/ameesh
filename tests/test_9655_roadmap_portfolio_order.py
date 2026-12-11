# SPDX-License-Identifier: AGPL-3.0-only
"""Named order, actor scope, exact-decision replay and the storage trust boundary."""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from pathlib import Path
from unittest import mock

from ameesh import agent_rename, registry, work
from ameesh import db as database
from ameesh import droits_roles
from ameesh import roadmap_portfolio_order as order
from .support import PgTestCase, REPO


A, B, C = ["acme/" + name for name in ("north", "south", "west")]
OWNER, EDITOR, READER = "human:owner", "human:editor", "human:reader"


class _PortfolioFixture(PgTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.role_contract = next(r for r in droits_roles.REPLAYS if r.role_script == "role-roadmap-portfolio.sql")
        code, verdict = droits_roles.replay(cls.cfg, Path(REPO) / "deploy/sql", cls.role_contract)
        if code:
            raise AssertionError(verdict)

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE roadmap_projects, roadmap_portfolios CASCADE")
        self.db.execute("""
            INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)
            SELECT 'acme/' || id, 'acme', id, 'canon@1234', '{}'::jsonb, true
              FROM (VALUES ('north'), ('south'), ('west')) AS p(id)
        """)
        order.create(self.db, "Delivery", [A, B, C], [READER], [EDITOR], OWNER)

    def rename(self, old, new):
        with mock.patch.object(work, "corrector", return_value="human:owner"):
            return agent_rename.rename(self.cfg, self.db, old, new, reason="test #9655")


class NamedPortfolioTest(_PortfolioFixture):
    def test_acl_is_local_to_a_name_and_creator_is_an_editor(self):
        order.create(self.db, "Operations", [C, A], [EDITOR], [READER], OWNER)
        self.assertTrue(order.get(self.db, "Delivery", OWNER)["can_edit"])
        self.assertFalse(order.get(self.db, "Operations", EDITOR)["can_edit"])
        self.assertFalse(order.get(self.db, "Delivery", READER)["can_edit"])
        with self.assertRaises(order.Forbidden):
            order.move_before(self.db, "Delivery", C, A, 0, "reader", READER)
        with self.assertRaises(order.Unavailable):
            order.get(self.db, "Delivery", "stranger")
        with self.assertRaises(order.Unavailable):
            order.move_before(self.db, "Delivery", A, None, 0, "unknown", "stranger")
        with self.assertRaises(order.Unavailable):
            order.create(self.db, "Delivery", [], [], [], "stranger")
        with self.assertRaises(order.Unavailable):
            order.create(self.db, "Partial", [A, "acme/missing"], [], [], OWNER)
        with self.assertRaises(order.Unavailable):
            order.get(self.db, "Partial", OWNER)
        with self.assertRaises(ValueError):
            order.create(self.db, "Duplicates", [A, A], [], [], OWNER)
        self.assertEqual(order.get(self.db, "Delivery", READER)["version"], 0)

    def test_moves_replay_exactly_and_do_not_change_other_orders(self):
        order.create(self.db, "Season", [A, C], [READER], [], OWNER)
        first = order.move_before(self.db, "Delivery", C, A, 0, "move-1", EDITOR)
        view = order.get(self.db, "Delivery", READER)
        self.assertEqual((view["project_ids"], view["version"], view["history"]), ([C, A, B], 1, [first]))
        self.assertEqual((first["project"], first["before"], first["actor"]), (C, A, EDITOR))
        second = order.move_before(self.db, "Delivery", C, None, 1, "move-2", OWNER)
        self.assertEqual(order.move_before(self.db, "Delivery", C, A, 0, "move-1", EDITOR), first)
        for args in [(A, B, 0, "move-1", EDITOR), (C, A, 0, "move-1", OWNER),
                     (A, B, 0, "new-stale", OWNER)]:
            with self.assertRaises(order.Conflict):
                order.move_before(self.db, "Delivery", *args)
        with self.assertRaises(order.Unavailable):
            order.move_before(self.db, "Delivery", "acme/missing", A, 2, "absent", OWNER)
        view = order.get(self.db, "Delivery", READER)
        self.assertEqual(view["project_ids"], [A, B, C])
        self.assertEqual(view["history"], [first, second])
        self.assertEqual(order.get(self.db, "Season", OWNER)["version"], 0)

    def test_concurrent_moves_have_one_winner(self):
        start = Barrier(2, timeout=15)
        def attempt(project):
            db = self.connect()
            try:
                start.wait()
                return order.move_before(db, "Delivery", project, None, 0, project, EDITOR)["version"]
            except order.Conflict:
                return "conflict"
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(workers.map(attempt, [A, B]), [1, "conflict"])
        self.assertEqual(len(order.get(self.db, "Delivery", READER)["history"]), 1)

    def test_missing_project_rights_filter_order_history_and_edits(self):
        # Real service login with restricted SELECT on the Project table.
        order.move_before(self.db, "Delivery", C, B, 0, "before-hidden", OWNER)
        role = self.schema + "_portfolio_service"
        class RollbackFixture(Exception):
            pass
        with self.assertRaises(RollbackFixture), self.db.transaction() as tx:
            tx.execute("SELECT pg_advisory_xact_lock(hashtext('ameesh-test-portfolio-service-role'))")
            if not tx.query("SELECT oid FROM pg_roles WHERE rolname='ameesh_roadmap_portfolio'"):
                tx.execute("CREATE ROLE ameesh_roadmap_portfolio NOLOGIN")
            tx.execute(f'CREATE ROLE "{role}" IN ROLE ameesh_roadmap_portfolio')
            tx.execute(f'GRANT USAGE ON SCHEMA "{self.schema}" TO "{role}"')
            tx.execute(f'GRANT SELECT, INSERT ON roadmap_portfolios, roadmap_portfolio_moves TO "{role}"')
            tx.execute(f'GRANT UPDATE (project_ids, version) ON roadmap_portfolios TO "{role}"')
            tx.execute(f'GRANT SELECT ON roadmap_projects TO "{role}"')
            # #9655 : its identity read, for the alias resolution of the ACL.
            tx.execute(f'GRANT SELECT ON agent_registry TO "{role}"')
            tx.execute("ALTER TABLE roadmap_projects ENABLE ROW LEVEL SECURITY")
            tx.execute("CREATE POLICY visible_projects ON roadmap_projects USING (local_id <> 'south')")
            tx.execute(f'SET LOCAL ROLE "{role}"')
            view = order.get(tx, "Delivery", EDITOR)
            self.assertEqual((view["project_ids"], view["history"]), ([A, C], []))
            with self.assertRaises(order.Unavailable):
                order.move_before(tx, "Delivery", B, A, 1, "hidden-move", OWNER)
            with self.assertRaises(order.Unavailable):
                order.create(tx, "Hidden", [B], [], [], OWNER)
            order.move_before(tx, "Delivery", C, A, 1, "visible-move", OWNER)
            self.assertEqual(order.get(tx, "Delivery", EDITOR)["project_ids"], [C, A])
            raise RollbackFixture()

    # -- #9655 : the ACL follows `ameesh agent rename` ----------------------

    def register(self, *names):
        for name in names:
            registry.upsert(self.db, name, host=self.cfg.host, harness="codex")
        spellings = "{%s}" % ",".join(names + ("p9655-beta",))
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = ANY(%s::text[])"
                        " OR aliases && %s::text[]", (spellings, spellings))

    def test_renamed_editor_reads_and_moves_under_the_new_primary(self):
        self.register("p9655-alpha", "p9655-gamma")
        order.create(self.db, "Renamed", [A, B, C], [], ["p9655-alpha"], OWNER)
        self.rename("p9655-alpha", "p9655-beta")
        view = order.get(self.db, "Renamed", "p9655-beta")
        self.assertTrue(view["can_edit"])
        moved = order.move_before(self.db, "Renamed", C, A, 0, "after-rename", "p9655-beta")
        self.assertEqual((moved["version"], moved["actor"]), (1, "p9655-beta"))
        self.assertEqual(order.get(self.db, "Renamed", "p9655-beta")["project_ids"], [C, A, B])

    def test_renaming_the_creator_keeps_the_check_and_its_rights(self):
        self.register("p9655-alpha")
        order.create(self.db, "Created", [A, B], [], [], "p9655-alpha")
        result = self.rename("p9655-alpha", "p9655-beta")
        self.assertEqual(result["new"], "p9655-beta")
        row = self.db.query("SELECT created_by, editors FROM roadmap_portfolios"
                            " WHERE name = 'Created'")[0]
        self.assertEqual((row["created_by"], row["editors"]), ("p9655-alpha", ["p9655-alpha"]))
        self.assertTrue(order.get(self.db, "Created", "p9655-beta")["can_edit"])
        order.move_before(self.db, "Created", B, A, 0, "creator-move", "p9655-beta")

    def test_identical_replay_after_rename_returns_the_original_receipt(self):
        self.register("p9655-alpha", "p9655-gamma")
        order.create(self.db, "Replayed", [A, B, C], [], ["p9655-alpha"], OWNER)
        first = order.move_before(self.db, "Replayed", C, A, 0, "move-1", "p9655-alpha")
        self.rename("p9655-alpha", "p9655-beta")
        self.assertEqual(order.move_before(self.db, "Replayed", C, A, 0, "move-1", "p9655-beta"),
                         first)
        self.assertEqual(order.move_before(self.db, "Replayed", C, A, 0, "move-1", "p9655-alpha"),
                         first)
        with self.assertRaises(order.Conflict):
            order.move_before(self.db, "Replayed", C, A, 0, "move-1", OWNER)
        self.assertEqual(order.get(self.db, "Replayed", "p9655-beta")["history"], [first])

    def test_another_agent_never_gains_access_through_an_alias(self):
        self.register("p9655-alpha", "p9655-gamma")
        order.create(self.db, "Private", [A, B, C], ["p9655-alpha"], ["p9655-alpha"], OWNER)
        order.create(self.db, "Shared", [A, B], ["p9655-gamma"], ["p9655-alpha"], OWNER)
        first = order.move_before(self.db, "Private", C, A, 0, "move-1", "p9655-alpha")
        for phase in ("before", "after"):
            with self.subTest(phase=phase):
                with self.assertRaises(order.Unavailable):
                    order.get(self.db, "Private", "p9655-gamma")
                with self.assertRaises(order.Unavailable):
                    order.move_before(self.db, "Private", A, None, 1, "gamma", "p9655-gamma")
                with self.assertRaises(order.Unavailable):
                    order.move_before(self.db, "Private", C, A, 0, "move-1", "p9655-gamma")
                self.assertFalse(order.get(self.db, "Shared", "p9655-gamma")["can_edit"])
                with self.assertRaises(order.Forbidden):
                    order.move_before(self.db, "Shared", B, A, 0, "gamma", "p9655-gamma")
            if phase == "before":
                self.rename("p9655-alpha", "p9655-beta")
        self.assertEqual(order.get(self.db, "Private", "p9655-beta")["history"], [first])

    def test_default_crud_grants_do_not_let_an_executor_impersonate_the_service(self):
        order.move_before(self.db, "Delivery", A, None, 0, "private-move", OWNER)
        role = self.schema + "_ordinary"
        # Creating the role and grants in this transaction leaves no cluster
        # object once the refused INSERT aborts and the context rolls it back.
        with self.assertRaises(database.DbError), self.db.transaction() as tx:
            tx.execute(f'CREATE ROLE "{role}"')
            tx.execute(f'GRANT USAGE ON SCHEMA "{self.schema}" TO "{role}"')
            tx.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON roadmap_portfolios,'
                       f' roadmap_portfolio_moves TO "{role}"')
            tx.execute(f'GRANT SELECT ON roadmap_projects TO "{role}"')
            tx.execute(f'SET LOCAL ROLE "{role}"')
            self.assertEqual(tx.query("SELECT * FROM roadmap_portfolios"), [])
            self.assertEqual(tx.query("SELECT * FROM roadmap_portfolio_moves"), [])
            self.assertEqual(tx.query("UPDATE roadmap_portfolios SET editors=ARRAY['stranger']"
                                      " RETURNING name"), [])
            with self.assertRaises(order.Unavailable):
                order.get(tx, "Delivery", OWNER)
            tx.execute("INSERT INTO roadmap_portfolios (name, project_ids, readers, editors, created_by)"
                       " VALUES ('injected', '{}', '{}', '{stranger}', 'stranger')")

    def test_first_write_requires_both_policies_even_as_owner(self):
        for table in ("roadmap_portfolios", "roadmap_portfolio_moves"):
            with self.subTest(table=table), self.assertRaisesRegex(database.DbError, "role-roadmap-portfolio.sql"):
                with self.db.transaction() as tx:
                    tx.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
                    order.create(tx, "Unprotected", [A], [], [], OWNER)
        with self.assertRaises(order.Unavailable):
            order.get(self.db, "Unprotected", OWNER)

    def test_replay_skips_older_schema_and_rejects_partial_installation(self):
        old = self.schema + "_old"
        self.create_schema(old)
        cfg = replace(self.cfg, schema=old)
        def replay():
            return droits_roles.replay(cfg, Path(REPO) / "deploy/sql", self.role_contract)
        code, message = replay()
        self.assertEqual(code, 0, message)
        self.assertIn("rejeu saute", message)
        self.db.execute(f'CREATE TABLE "{old}".roadmap_portfolios (id integer)')
        code, message = replay()
        self.assertEqual(code, 1, message)
        self.assertIn("roadmap_portfolio_moves", message)
        self.assertFalse(self.db.query("SELECT relrowsecurity AS active FROM pg_class"
                                      " WHERE oid = to_regclass(%s)",
                                      (old + ".roadmap_portfolios",))[0]["active"])


# -- #10190 : a bound agent moves with a human editor's approval -----------

DELEGATE = "p10190-agent"
APPROVAL = {"human": EDITOR, "at": "2026-12-10T04:10:00Z", "ref": "contoso:approval:7"}


class _DelegateFixture(_PortfolioFixture):
    def setUp(self):
        super().setUp()
        self.register(DELEGATE, "p10190-other")
        self.binding = self.bind(DELEGATE)
        order.create(self.db, "Web", [A, B, C], [], [EDITOR], OWNER, delegates=[DELEGATE])

    def register(self, *names):
        for name in names:
            registry.upsert(self.db, name, host=self.cfg.host, harness="claude")
        spellings = "{%s}" % ",".join(names + ("p10190-renamed",))
        self.addCleanup(self.db.execute,
                        "DELETE FROM agent_registry WHERE name = ANY(%s::text[])"
                        " OR aliases && %s::text[]", (spellings, spellings))

    def bind(self, agent):
        binding = self.db.query(
            "INSERT INTO session_bindings(session_id,harness,host,agent,created_by) "
            "VALUES (%s,'claude',%s,%s,'test') RETURNING id",
            ("s-" + agent, self.cfg.host, agent))[0]["id"]
        self.addCleanup(self.db.execute, "DELETE FROM session_bindings WHERE id = %s", (binding,))
        return binding


class DelegatedMoveTest(_DelegateFixture):
    def move(self, *args, actor=DELEGATE, approval=APPROVAL, binding=True):
        return order.move_before(self.db, "Web", *args, actor,
                                 approval=approval, binding_id=self.binding if binding else None)

    def test_delegate_moves_with_an_editor_approval(self):
        view = order.get(self.db, "Web", DELEGATE)
        self.assertEqual((view["can_edit"], view["can_delegate"]), (False, True))
        receipt = self.move(C, A, 0, "web-1")
        self.assertEqual((receipt["actor"], receipt["delegated"], receipt["approval"]),
                         (DELEGATE, True, APPROVAL))
        view = order.get(self.db, "Web", EDITOR)
        self.assertEqual((view["project_ids"], view["history"]), ([C, A, B], [receipt]))
        row = self.db.query("SELECT binding_id FROM roadmap_portfolio_moves WHERE decision_id='web-1'")
        self.assertEqual(row[0]["binding_id"], self.binding)

    def test_refusals(self):
        stranger = dict(APPROVAL, human="human:stranger")
        with self.assertRaisesRegex(order.Forbidden, "human editor"):
            self.move(C, A, 0, "non-editor", approval=stranger)
        with self.assertRaisesRegex(order.Forbidden, "human editor"):
            self.move(C, A, 0, "reader", approval=dict(APPROVAL, human=READER))
        with self.assertRaisesRegex(order.Forbidden, "editor required"):
            self.move(C, A, 0, "no-approval", approval=None, binding=False)
        with self.assertRaisesRegex(order.Forbidden, "L41"):
            self.move(C, A, 0, "unbound", binding=False)
        self.db.execute("UPDATE session_bindings SET revoked_at = now() WHERE id = %s", (self.binding,))
        with self.assertRaisesRegex(order.Forbidden, "L41"):
            self.move(C, A, 0, "revoked")
        self.binding = self.bind("p10190-other")
        with self.assertRaises(order.Unavailable):
            self.move(C, A, 0, "not-delegate", actor="p10190-other")
        order.create(self.db, "Shared", [A, B], ["p10190-other"], [EDITOR], OWNER)
        with self.assertRaisesRegex(order.Forbidden, "delegate required"):
            order.move_before(self.db, "Shared", B, A, 0, "reader-agent", "p10190-other",
                              approval=APPROVAL, binding_id=self.binding)
        with self.assertRaisesRegex(order.Forbidden, "agent"):
            order.move_before(self.db, "Web", C, A, 0, "human", EDITOR, approval=APPROVAL)
        with self.assertRaisesRegex(ValueError, "binding"):
            order.move_before(self.db, "Web", C, A, 0, "editor-binding", EDITOR, binding_id=1)
        with self.assertRaisesRegex(ValueError, "timezone"):
            self.move(C, A, 0, "bad", approval=dict(APPROVAL, at="2026-12-10T04:10:00"))
        with self.assertRaisesRegex(ValueError, "agent"):
            order.create(self.db, "Human", [A], [], [], OWNER, delegates=[EDITOR])
        self.assertEqual(order.get(self.db, "Web", EDITOR)["version"], 0)

    def test_replay_returns_the_receipt_and_another_approval_conflicts(self):
        first = self.move(C, A, 0, "web-1")
        self.assertEqual(self.move(C, A, 0, "web-1"), first)
        for approval in (dict(APPROVAL, human=OWNER), dict(APPROVAL, at="2026-12-10T05:00:00Z"),
                         dict(APPROVAL, ref="contoso:approval:8")):
            with self.subTest(approval=approval), self.assertRaises(order.Conflict):
                self.move(C, A, 0, "web-1", approval=approval)
        with self.assertRaises(order.Conflict):
            order.move_before(self.db, "Web", C, A, 0, "web-1", EDITOR)
        self.assertEqual(order.get(self.db, "Web", EDITOR)["history"], [first])

    def test_editor_receipt_is_unchanged_and_to_end(self):
        receipt = order.move_before(self.db, "Web", A, None, 0, "end", EDITOR)
        self.assertEqual(set(receipt), {"name", "version", "decision_id", "actor", "project",
                                        "before", "recorded_at"})
        self.assertEqual(order.get(self.db, "Web", EDITOR)["history"], [receipt])
        delegated = self.move(B, None, 1, "web-end")
        self.assertEqual(delegated["before"], None)
        self.assertEqual(order.get(self.db, "Web", EDITOR)["project_ids"], [C, A, B])

    def test_renamed_delegate_keeps_its_delegation(self):
        self.rename(DELEGATE, "p10190-renamed")
        receipt = self.move(C, A, 0, "after-rename", actor="p10190-renamed")
        self.assertEqual((receipt["actor"], receipt["delegated"]), ("p10190-renamed", True))

    def test_previous_writer_rows_read_as_editor_moves(self):
        # #5690 : N-1 SQL of `create` and `record`, without the 0654 columns.
        self.previous_write(
            "INSERT INTO roadmap_portfolios (name, project_ids, readers, editors, created_by)"
            " VALUES (%s, %s, %s, %s, %s)", ("Legacy", [A, B], [], [EDITOR], EDITOR),
            added=("delegates",))
        self.db.execute("UPDATE roadmap_portfolios SET project_ids = %s, version = 1"
                        " WHERE name = 'Legacy'", ([B, A],))
        self.previous_write(
            "INSERT INTO roadmap_portfolio_moves AS m (name, version, decision_id, actor, project,"
            " before_project) VALUES (%s, %s, %s, %s, %s, %s)",
            ("Legacy", 1, "old-move", EDITOR, B, A), added=("delegated", "approval", "binding_id"))
        view = order.get(self.db, "Legacy", EDITOR)
        self.assertEqual((view["project_ids"], view["can_edit"], view["can_delegate"]),
                         ([B, A], True, False))
        self.assertEqual(len(view["history"]), 1)
        self.assertNotIn("delegated", view["history"][0])
        self.assertNotIn("approval", view["history"][0])
        replayed = order.move_before(self.db, "Legacy", B, A, 0, "old-move", EDITOR)
        self.assertEqual(replayed, view["history"][0])
        with self.assertRaises(order.Unavailable):
            order.get(self.db, "Legacy", DELEGATE)

    def test_storage_refuses_delegated_without_approval_or_delegation(self):
        insert = ("INSERT INTO roadmap_portfolio_moves (name, version, decision_id, actor, project,"
                  " delegated, approval, binding_id) VALUES ('Web', 1, %s, %s, %s, %s, %s::jsonb, %s)")
        approval = json.dumps(APPROVAL)
        for case, values in {
                "no approval": ("a", DELEGATE, A, True, None, self.binding),
                "no binding": ("b", DELEGATE, A, True, approval, None),
                "approval without delegated": ("c", EDITOR, A, False, approval, None),
                "extra field": ("d", DELEGATE, A, True, json.dumps(dict(APPROVAL, x=1)), self.binding),
                "non-editor": ("e", DELEGATE, A, True, json.dumps(dict(APPROVAL, human=READER)),
                               self.binding),
                "not a delegate": ("f", "p10190-other", A, True, approval, self.binding)}.items():
            with self.subTest(case=case), self.assertRaises(database.DbError):
                with self.db.transaction() as tx:
                    tx.execute(insert, values)
        # The CHECK alone refuses a null approval or binding, before the guard.
        for values in (("g", DELEGATE, A, True, None, self.binding),
                       ("h", DELEGATE, A, True, approval, None)):
            with self.subTest(values=values), \
                    self.assertRaisesRegex(database.DbError, "roadmap_portfolio_moves_delegation"):
                with self.db.transaction() as tx:
                    tx.execute("ALTER TABLE roadmap_portfolio_moves"
                               " DISABLE TRIGGER roadmap_portfolio_delegated_move")
                    tx.execute(insert, values)
        self.assertEqual(order.get(self.db, "Web", EDITOR)["history"], [])


# -- #10191 : delegates and members added to an existing order -------------

D = "acme/east"


class ChangeTest(_DelegateFixture):
    def setUp(self):
        super().setUp()
        self.db.execute("""
            INSERT INTO roadmap_projects (id, canon, local_id, revision, definition, active)
            VALUES (%s, 'acme', 'east', 'canon@1234', '{}'::jsonb, true),
                   ('acme/old', 'acme', 'old', 'canon@1234', '{}'::jsonb, false)
        """, (D,))

    def change(self, version, key, actor=DELEGATE, approval=APPROVAL, binding=True, name="Web",
               delegates=(), projects=()):
        return order.change(self.db, name, version, key, actor, add_delegates=delegates,
                            add_projects=projects, approval=approval,
                            binding_id=self.binding if binding else None)

    def test_editor_adds_a_delegate_then_a_project_and_keeps_the_order(self):
        moved = order.move_before(self.db, "Delivery", C, A, 0, "move-1", EDITOR)
        added = self.change(1, "acl-1", actor=EDITOR, approval=None, binding=False,
                            name="Delivery", delegates=[DELEGATE])
        self.assertEqual(added, {"name": "Delivery", "version": 2, "decision_id": "acl-1",
                                 "actor": EDITOR, "kind": "change", "add_delegates": [DELEGATE],
                                 "add_projects": [], "recorded_at": added["recorded_at"]})
        self.assertTrue(order.get(self.db, "Delivery", DELEGATE)["can_delegate"])
        appended = self.change(2, "acl-2", actor=OWNER, approval=None, binding=False,
                               name="Delivery", projects=[D])
        view = order.get(self.db, "Delivery", READER)
        self.assertEqual((view["project_ids"], view["version"]), ([C, A, B, D], 3))
        self.assertEqual(view["history"], [moved, added, appended])
        # The new delegate now moves with an editor's approval.
        order.move_before(self.db, "Delivery", D, C, 3, "web-1", DELEGATE,
                          approval=APPROVAL, binding_id=self.binding)
        self.assertEqual(order.get(self.db, "Delivery", EDITOR)["project_ids"], [D, C, A, B])

    def test_delegate_changes_with_an_editor_approval(self):
        receipt = self.change(0, "web-acl", delegates=["p10190-other"], projects=[D])
        self.assertEqual((receipt["actor"], receipt["delegated"], receipt["approval"],
                          receipt["add_delegates"], receipt["add_projects"]),
                         (DELEGATE, True, APPROVAL, ["p10190-other"], [D]))
        view = order.get(self.db, "Web", EDITOR)
        self.assertEqual((view["project_ids"], view["history"]), ([A, B, C, D], [receipt]))
        row = self.db.query("SELECT binding_id FROM roadmap_portfolio_changes"
                            " WHERE decision_id = 'web-acl'")[0]
        self.assertEqual(row["binding_id"], self.binding)

    def test_refusals_write_nothing(self):
        with self.assertRaisesRegex(order.Forbidden, "human editor"):
            self.change(0, "non-editor", projects=[D], approval=dict(APPROVAL, human="human:x"))
        with self.assertRaisesRegex(order.Forbidden, "human editor"):
            self.change(0, "reader", projects=[D], approval=dict(APPROVAL, human=READER))
        # An agent never names itself, or anything, without an editor.
        with self.assertRaisesRegex(order.Forbidden, "bound delegate"):
            self.change(0, "self", delegates=["p10190-other"], approval=None, binding=False)
        with self.assertRaisesRegex(order.Forbidden, "L41"):
            self.change(0, "unbound", projects=[D], binding=False)
        self.binding = self.bind("p10190-other")
        with self.assertRaises(order.Unavailable):
            self.change(0, "outsider", actor="p10190-other", delegates=["p10190-other"])
        with self.assertRaises(order.Forbidden):
            self.change(0, "reader", actor=READER, approval=None, binding=False,
                        name="Delivery", projects=[D])
        with self.assertRaisesRegex(order.Forbidden, "agent"):
            self.change(0, "human-approval", actor=EDITOR, projects=[D], binding=False)
        # cx1 : an agent creator is an editor, yet changes nothing unapproved.
        order.create(self.db, "AgentMade", [A], [], [], "p10190-other")
        self.assertTrue(order.get(self.db, "AgentMade", "p10190-other")["can_edit"])
        with self.assertRaisesRegex(order.Forbidden, "bound delegate"):
            self.change(0, "agent-editor", actor="p10190-other", approval=None,
                        binding=False, name="AgentMade", delegates=["p10190-other"])
        with self.assertRaisesRegex(order.Forbidden, "bound delegate"):
            self.change(0, "agent-editor", actor="p10190-other", approval=None,
                        binding=False, name="AgentMade", projects=[D])
        self.assertEqual(order.get(self.db, "AgentMade", "p10190-other")["version"], 0)
        for case, kwargs in {"missing": {"projects": ["acme/missing"]},
                             "inactive": {"projects": ["acme/old"]},
                             "partial": {"projects": [D, "acme/missing"]},
                             "member": {"projects": [A]},
                             "delegate": {"delegates": [DELEGATE]},
                             "human delegate": {"delegates": [READER]},
                             "duplicates": {"projects": [D, D]},
                             "nothing": {}}.items():
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.change(0, case, actor=EDITOR, approval=None, binding=False, **kwargs)
        with self.assertRaises(order.Conflict):
            self.change(5, "stale", actor=EDITOR, approval=None, binding=False, projects=[D])
        view = order.get(self.db, "Web", EDITOR)
        self.assertEqual((view["version"], view["project_ids"], view["history"]), (0, [A, B, C], []))
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM roadmap_portfolio_changes")[0]["n"], 0)

    def test_replay_returns_the_receipt_and_another_content_conflicts(self):
        first = self.change(0, "web-acl", projects=[D])
        self.assertEqual(self.change(0, "web-acl", projects=[D]), first)
        for kwargs in ({"projects": [D], "approval": dict(APPROVAL, ref="contoso:approval:8")},
                       {"projects": [D], "delegates": ["p10190-other"]},
                       {"projects": [D], "actor": EDITOR, "approval": None, "binding": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(order.Conflict):
                self.change(0, "web-acl", **kwargs)
        moved = order.move_before(self.db, "Web", D, A, 1, "web-move", EDITOR)
        # One decision ID names a move or a change, never both.
        with self.assertRaises(order.Conflict):
            self.change(2, "web-move", actor=EDITOR, approval=None, binding=False,
                        delegates=["p10190-other"])
        with self.assertRaises(order.Conflict):
            order.move_before(self.db, "Web", A, None, 2, "web-acl", EDITOR)
        self.assertEqual(order.get(self.db, "Web", EDITOR)["history"], [first, moved])

    def test_aliases_compare_as_identities(self):
        self.rename(DELEGATE, "p10190-renamed")
        with self.assertRaisesRegex(ValueError, "already a delegate"):
            self.change(0, "alias-dup", actor=EDITOR, approval=None, binding=False,
                        delegates=["p10190-renamed"])
        receipt = self.change(0, "after-rename", actor="p10190-renamed", projects=[D])
        self.assertEqual((receipt["actor"], receipt["delegated"]), ("p10190-renamed", True))

    def test_hidden_project_refused_and_filtered_for_the_service(self):
        self.change(0, "visible", actor=EDITOR, approval=None, binding=False, projects=[D])
        role = self.schema + "_portfolio_service"
        class RollbackFixture(Exception):
            pass
        with self.assertRaises(RollbackFixture), self.db.transaction() as tx:
            tx.execute("SELECT pg_advisory_xact_lock(hashtext('ameesh-test-portfolio-service-role'))")
            if not tx.query("SELECT oid FROM pg_roles WHERE rolname='ameesh_roadmap_portfolio'"):
                tx.execute("CREATE ROLE ameesh_roadmap_portfolio NOLOGIN")
            tx.execute(f'CREATE ROLE "{role}" IN ROLE ameesh_roadmap_portfolio')
            tx.execute(f'GRANT USAGE ON SCHEMA "{self.schema}" TO "{role}"')
            tx.execute(f'GRANT SELECT, INSERT ON roadmap_portfolios, roadmap_portfolio_moves,'
                       f' roadmap_portfolio_changes TO "{role}"')
            tx.execute(f'GRANT UPDATE (project_ids, version, delegates) ON roadmap_portfolios TO "{role}"')
            tx.execute(f'GRANT SELECT ON roadmap_projects, agent_registry TO "{role}"')
            tx.execute("ALTER TABLE roadmap_projects ENABLE ROW LEVEL SECURITY")
            tx.execute("CREATE POLICY visible_projects ON roadmap_projects"
                       " USING (local_id NOT IN ('south', 'east'))")
            tx.execute(f'SET LOCAL ROLE "{role}"')
            view = order.get(tx, "Web", EDITOR)
            self.assertEqual(view["history"][0]["add_projects"], [])
            with self.assertRaises(order.Unavailable):
                order.change(tx, "Web", 1, "hidden", EDITOR, add_projects=[B])
            receipt = order.change(tx, "Web", 1, "acl", EDITOR, add_delegates=["p10190-other"])
            self.assertEqual(receipt["version"], 2)
            raise RollbackFixture()

    def test_storage_refuses_delegated_without_approval_or_delegation(self):
        insert = ("INSERT INTO roadmap_portfolio_changes (name, version, decision_id, actor,"
                  " add_projects, delegated, approval, binding_id)"
                  " VALUES ('Web', 1, %s, %s, %s, %s, %s::jsonb, %s)")
        approval = json.dumps(APPROVAL)
        for case, values in {
                "no approval": ("a", DELEGATE, [D], True, None, self.binding),
                "approval without delegated": ("c", EDITOR, [D], False, approval, None),
                "non-editor": ("e", DELEGATE, [D], True, json.dumps(dict(APPROVAL, human=READER)),
                               self.binding),
                "not a delegate": ("f", "p10190-other", [D], True, approval, self.binding),
                "empty": ("g", EDITOR, [], False, None, None),
                "undelegated agent": ("h", DELEGATE, [D], False, None, None)}.items():
            with self.subTest(case=case), self.assertRaises(database.DbError):
                with self.db.transaction() as tx:
                    tx.execute(insert, values)
        self.db.execute(insert, ("ok", DELEGATE, [D], True, approval, self.binding))
        for statement in ("UPDATE roadmap_portfolio_changes SET actor = 'x'",
                          "DELETE FROM roadmap_portfolio_changes"):
            with self.subTest(statement=statement), \
                    self.assertRaisesRegex(database.DbError, "append-only"):
                self.db.execute(statement)

    def test_one_decision_id_across_journals_even_for_a_previous_writer(self):
        # cx2 #252221 : the N-1 move writer looks up moves only; SQL refuses
        # its insert under a change's key, and a change under a move's key.
        change = self.change(0, "shared", actor=EDITOR, approval=None, binding=False,
                             projects=[D])
        with self.assertRaisesRegex(database.DbError, "already used"):
            with self.db.transaction() as tx:
                tx.execute("UPDATE roadmap_portfolios SET version = 2 WHERE name = 'Web'")
                tx.execute(
                    "INSERT INTO roadmap_portfolio_moves AS m (name, version, decision_id, actor,"
                    " project, before_project) VALUES (%s, %s, %s, %s, %s, %s)",
                    ("Web", 2, "shared", EDITOR, C, A))
        moved = order.move_before(self.db, "Web", C, A, 1, "moved", EDITOR)
        with self.assertRaisesRegex(database.DbError, "already used"):
            with self.db.transaction() as tx:
                tx.execute("INSERT INTO roadmap_portfolio_changes (name, version, decision_id,"
                           " actor, add_projects) VALUES ('Web', 3, 'moved', %s, %s)",
                           (EDITOR, [B]))
        self.assertEqual(order.get(self.db, "Web", EDITOR)["history"], [change, moved])

    def test_previous_service_without_the_change_journal_hits_the_guard(self):
        # dev5 : a service provisioned before 0658 (no grant on the change
        # journal) still moves with a fresh key, and is refused a change's key.
        self.change(0, "shared", actor=EDITOR, approval=None, binding=False, projects=[D])
        role = self.schema + "_portfolio_n1"
        move = ("INSERT INTO roadmap_portfolio_moves AS m (name, version, decision_id, actor,"
                " project, before_project) VALUES ('Web', %s, %s, %s, %s, %s)")
        class RollbackFixture(Exception):
            pass
        with self.assertRaises(RollbackFixture), self.db.transaction() as tx:
            tx.execute("SELECT pg_advisory_xact_lock(hashtext('ameesh-test-portfolio-service-role'))")
            if not tx.query("SELECT oid FROM pg_roles WHERE rolname='ameesh_roadmap_portfolio'"):
                tx.execute("CREATE ROLE ameesh_roadmap_portfolio NOLOGIN")
            tx.execute(f'CREATE ROLE "{role}" IN ROLE ameesh_roadmap_portfolio')
            tx.execute(f'GRANT USAGE ON SCHEMA "{self.schema}" TO "{role}"')
            tx.execute(f'GRANT SELECT, INSERT ON roadmap_portfolios, roadmap_portfolio_moves TO "{role}"')
            tx.execute(f'GRANT UPDATE (project_ids, version) ON roadmap_portfolios TO "{role}"')
            tx.execute(f'SET LOCAL ROLE "{role}"')
            self.assertFalse(tx.query("SELECT has_table_privilege('roadmap_portfolio_changes',"
                                      " 'SELECT') AS ok")[0]["ok"])
            # Role contracts refuse an executable SECURITY DEFINER function.
            self.assertFalse(tx.query("SELECT has_function_privilege("
                                      "'ameesh_roadmap_portfolio_decision_unique()', 'EXECUTE')"
                                      " AS ok")[0]["ok"])
            tx.execute("UPDATE roadmap_portfolios SET version = 2 WHERE name = 'Web'")
            tx.execute(move, (2, "fresh", EDITOR, C, A))
            tx.execute("UPDATE roadmap_portfolios SET version = 3 WHERE name = 'Web'")
            with self.assertRaisesRegex(database.DbError, "already used"):
                tx.execute(move, (3, "shared", EDITOR, A, C))
            raise RollbackFixture()

    def test_first_change_requires_the_policy_even_as_owner(self):
        with self.assertRaisesRegex(database.DbError, "role-roadmap-portfolio.sql"):
            with self.db.transaction() as tx:
                tx.execute("ALTER TABLE roadmap_portfolio_changes DISABLE ROW LEVEL SECURITY")
                order.change(tx, "Web", 0, "unprotected", EDITOR, add_projects=[D])
        self.assertEqual(order.get(self.db, "Web", EDITOR)["version"], 0)
