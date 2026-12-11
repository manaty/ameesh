# SPDX-License-Identifier: AGPL-3.0-only
"""Public portfolio protocol, input validation and caller-scoped reads."""
import argparse
import contextlib
import io
import json
import unittest
import uuid
from unittest import mock

from ameesh import db as db_mod, roadmap_portfolio as portfolio
from .support import PgTestCase


class DecisionContract(unittest.TestCase):
    def test_only_versioned_explicit_decisions_are_accepted(self):
        base = dict(schema=portfolio.DECISION_SCHEMA, decision_id="a", revision="r",
                    expected_version=0, operation="engage", source={"kind": "decision", "ref": "a"},
                    data={})
        self.assertEqual(portfolio.parse_decision(json.dumps(base)), base)
        for invalid in (dict(base, schema="ameesh-plan/1"), dict(base, expected_version=True),
                        dict(base, expected_version=-1), dict(base, actor="human:alice"),
                        dict(base, operation="attach"), dict(base, operation=None),
                        dict(base, data=[]), {k: v for k, v in base.items() if k != "source"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                portfolio.parse_decision(json.dumps(invalid))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            portfolio.parse_decision(json.dumps(base).replace('"data": {}', '"data": {}, "data": {}'))

    def test_summary_uses_only_designated_milestones(self):
        milestone = dict(id="due", title="Contract due", kind="contract", scope=None,
                         initial_target={"precision": "day", "value": "2027-03-11"}, forecast=None)
        project = dict(id="acme/move", title="Move", outcome="Migrated", responsible="human:alice",
                       revision="r1")
        status = dict(state="proposed", milestones=[milestone], next_milestone="due",
                      delivery_milestone=None, last_verified=None)
        row = portfolio._summary(project, status)
        self.assertIsNone(row["initial_delivery_target"])
        self.assertEqual(row["next_milestone"]["id"], "due")
        self.assertIsNone(row["last_verified"])
        self.assertIsNone(row["first_milestone"])
        self.assertIsNone(row["target"])
        noted = portfolio._summary(dict(project, first_milestone="Kickoff",
                                        target="2027-Q1"), status)
        self.assertEqual((noted["first_milestone"], noted["target"]),
                         ("Kickoff", "2027-Q1"))


class MoveCommandLine(unittest.TestCase):
    """#10190 : --to-end and a delegated move's approval on stdin."""

    def run_main(self, argv, stdin=""):
        calls = []
        def run(db, cfg, args, doc=None):
            calls.append((args, doc))
            return {}
        with mock.patch.object(portfolio, "run", run), \
                mock.patch.object(portfolio.config, "load"), \
                mock.patch.object(portfolio.database, "connect"), \
                mock.patch.object(portfolio.database, "require_schema"), \
                mock.patch("sys.stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = portfolio.main(argv)
        return code, calls

    def test_to_end_and_before_are_exclusive(self):
        base = ["move-before", "web", "acme/a", "--if-version", "0", "--decision-id", "d"]
        code, calls = self.run_main(base + ["--to-end"])
        self.assertEqual((code, calls[0][0].before, calls[0][1]), (0, None, None))
        self.assertEqual(self.run_main(base + ["acme/b"])[1][0][0].before, "acme/b")
        for argv in (base, base + ["acme/b", "--to-end"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.run_main(argv)

    def test_approval_is_read_from_stdin(self):
        approval = {"human": "human:editor", "at": "2026-12-10T04:10:00Z", "ref": "contoso:7"}
        base = ["move-before", "web", "acme/a", "--to-end", "--if-version", "0", "--decision-id", "d"]
        code, calls = self.run_main(base + ["--approval", "-"], json.dumps(approval))
        self.assertEqual((code, calls[0][1]), (0, approval))
        for text in (json.dumps(dict(approval, extra=1)), json.dumps([approval]),
                     json.dumps(approval).replace('"ref"', '"ref": "x", "ref"')):
            with self.subTest(text=text):
                self.assertEqual(self.run_main(base + ["--approval", "-"], text), (1, []))
        with self.assertRaises(SystemExit):
            self.run_main(base + ["--approval", "file.json"])


    def test_change_needs_an_addition_and_reads_its_approval(self):
        # #10191 : `change` adds delegates and appends projects.
        approval = {"human": "human:editor", "at": "2026-12-10T04:10:00Z", "ref": "contoso:8"}
        base = ["change", "web", "--if-version", "2", "--decision-id", "d"]
        code, calls = self.run_main(base + ["--add-delegate", "agent-a", "--add-project", "acme/x",
                                            "--add-project", "acme/y", "--approval", "-"],
                                    json.dumps(approval))
        args, doc = calls[0]
        self.assertEqual((code, args.add_delegate, args.add_project, args.if_version, doc),
                         (0, ["agent-a"], ["acme/x", "acme/y"], 2, approval))
        for argv in (base, base + ["--add-project", "acme/x", "--approval", "file.json"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.run_main(argv)


class PortfolioAccess(PgTestCase):
    def test_project_visibility_applies_to_selection_and_detail(self):
        # A transaction-scoped role with row-level access to precisely one card.
        # Even the source history of an invisible project must be unreachable.
        role = "t_portfolio_" + uuid.uuid4().hex
        schema = db_mod.quote_ident(self.schema)
        for name in ("visible", "private"):
            definition = dict(id="acme/" + name, title=name, outcome=name, responsible="human:alice")
            self.db.execute(
                "INSERT INTO roadmap_projects(id,canon,local_id,revision,definition,active) "
                "VALUES (%s,'acme',%s,'r1',%s::jsonb,true)",
                (definition["id"], name, json.dumps(definition)))
        # Roll back policy, membership and grants with the test transaction.
        with self.assertRaisesRegex(RuntimeError, "rollback fixture"):
            with self.db.transaction() as tx:
                tx.execute("CREATE ROLE " + role)
                tx.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
                tx.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}")
                tx.execute("ALTER TABLE roadmap_projects ENABLE ROW LEVEL SECURITY")
                tx.execute(f"CREATE POLICY visible_project ON roadmap_projects FOR SELECT TO {role} "
                           "USING (local_id = 'visible')")
                tx.execute("SET LOCAL ROLE " + role)
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    portfolio.read(tx, argparse.Namespace(command="get", project="acme/private"))
                args = argparse.Namespace(command="list", id=["acme/private", "acme/visible"])
                self.assertEqual([r["id"] for r in portfolio.read(tx, args)["projects"]], ["acme/visible"])
                raise RuntimeError("rollback fixture")
