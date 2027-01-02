# SPDX-License-Identifier: AGPL-3.0-only
"""Issue #6884 acceptance scenarios, using a Git canon and the public CLI."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from ameesh import decisions, resident_queue
from .support import PgTestCase
from .test_canon import EXAMPLE, commit_all, fiche, publish, write


class ProjectClient(PgTestCase):
    @classmethod
    def setUpClass(cls):
        # Les terminaux humains de ces scénarios sont des sous-processus de la
        # CLI : sous une session d'agent (composeur de paquet, runner), leur
        # ascendance porte AGENT_MAIL_NAME ou un bail d'exécuteur et la CLI
        # refuse à raison (`decisions.agent_in_ancestry`). Ce n'est pas un
        # défaut du lot : le scénario est non concluant ici (§3), complet en CI.
        found = decisions.agent_in_ancestry()
        if found:
            raise unittest.SkipTest("recette lancée depuis une session d'agent (%s) : "
                                    "terminaux humains impossibles, non concluant" % found)
        super().setUpClass()

    def setUp(self):
        super().setUp()
        _, self.clone = publish(self.tmp, "acme", EXAMPLE)
        write(self.clone, "federation.yaml",
              "federation: '0.1'\nid: acme\nroot: acme\nmembers:\n"
              "  - id: acme\n    ref: main\n    bundle: .\n    workspace_path: acme\n")
        account, _ = resident_queue.local_account(self.cfg)
        for member in ("alice", "bruno", "amaury", "celia", "reader", "outsider"):
            filename = f"membres/{member}.md"
            path = Path(self.clone, filename)
            card = path.read_text(encoding="utf-8") if path.exists() else fiche(type="Member", title=member, authenticators=[])
            accounts = "local_accounts: " + json.dumps([f"{account}@terminal-{member}"])
            write(self.clone, filename, card.replace("type: Member\n", f"type: Member\n{accounts}\n"))
        self.seq = 0

    def command(self, *argv, principal=None):
        # Bind/agent calls share Alice's fixture host. Human terminals have
        # distinct accepted user@host declarations, including the nonmember.
        if principal is None and "--actor" in argv:
            principal = argv[argv.index("--actor") + 1]
        terminal = principal[6:] if principal and principal.startswith("human:") else "alice"
        env = self.env(AMEESH_CANON=self.clone, AMEESH_CANON_REF="origin/main",
                       AMEESH_HOST="terminal-" + terminal)
        return self.mesh(*argv, env=env)

    def call(self, *argv):
        result = self.command(*argv)
        self.assertEqual(result.returncode, 0, (argv, result.stderr, result.stdout))
        return json.loads(result.stdout)

    def card(self, name, title):
        write(self.clone, f"projects/{name}.md", fiche(
            type="Project", id=name, title=title, beneficiaries=["Field team"],
            outcome="Field team completes the change", acceptance_criterion="Field trial passes",
            responsible="human:alice"))
        return "acme/" + name

    def sync(self):
        self.call("canon", "check", "--canon", self.clone, "--host", "atelier", "--json")
        self.call("canon", "sync", "--canon", self.clone, "--host", "atelier",
                  "--bootstrap-ref", "main", "--json")

    def publish_cards(self):
        commit_all(self.clone)
        self.sync()

    def get(self, project):
        return self.call("portfolio", "get", project)

    def request(self, project, operation, data=None, reason=None):
        self.seq += 1
        detail = self.get(project)
        link = operation in ("attach", "detach")
        version = detail["work"]["link_version"] if link else detail["lifecycle"]["version"]
        doc = dict(schema="ameesh-project-decision/1", revision=detail["definition"]["revision"],
                   operation=operation, decision_id=f"decision-{self.seq}", expected_version=version,
                   data={} if data is None else data)
        if not link:
            doc["source"] = {"kind": "decision", "ref": "field-meeting"}
        if reason is not None:
            doc["reason"] = reason
        return doc

    def send(self, project, doc, actor="human:alice", *, ok=True):
        path = Path(self.tmp, "decision.json")
        path.write_text(json.dumps(doc), encoding="utf-8")
        result = self.command("portfolio", "apply", project, str(path), "--actor", actor)
        if not ok:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            return
        self.assertEqual(result.returncode, 0, (doc, result.stderr))
        return json.loads(result.stdout)["event"]

    def change(self, project, operation, data=None, reason=None):
        return self.send(project, self.request(project, operation, data, reason))

    def lot(self, title, team, package=None):
        args = ["work", "backlog", "add", "--title", title, "--value", title, "--score", "80",
                "--team", team, "--app", "acme-web", "--new-project", "--actor", "human:alice",
                "--estimate", "1h", "--json"]
        if package:
            args += ["--package", package]
        return self.call(*args)["id"]

    def attach(self, project, kind, ident, relation="contribution"):
        self.change(project, "attach", {"target_kind": kind, "target_id": ident, "relation": relation})

    def milestone(self, project, name, kind):
        self.change(project, "milestone", {"id": name, "title": name, "kind": kind})


class MobileCollection(ProjectClient):
    def test_distribution_failed_field_trial_acceptance_and_reopening(self):
        project = self.card("collect", "Offline field collection")
        self.publish_cards()
        self.change(project, "engage")
        self.milestone(project, "field-trial", "acceptance")
        self.change(project, "designate", {"delivery_milestone": "field-trial",
                                          "next_milestone": "field-trial"})
        target = {"precision": "month", "value": "2027-02"}
        self.change(project, "accept-target", {"milestone": "field-trial", "date": target})
        mobile = {"product": "collector", "version": "1.0.9", "platform": "android"}
        self.change(project, "target-version", mobile)
        self.change(project, "distribute", dict(mobile, date="2027-02-02",
                                                proof={"kind": "evidence", "ref": "distribution-109"}))
        self.change(project, "observe", {"milestone": "field-trial", "date": "2027-02-03", "outcome": "failed",
                                         "proof": {"kind": "evidence", "ref": "trial-109"}})
        status = self.get(project)["lifecycle"]
        self.assertEqual(status["state"], "engaged")
        self.assertEqual(status["versions"]["distributed"][0]["version"], "1.0.9")
        passed = {"kind": "evidence", "ref": "trial-110"}
        updated = dict(mobile, version="1.0.10")
        self.change(project, "target-version", updated, reason="Correct field failure")
        self.change(project, "observe", {"milestone": "field-trial", "date": "2027-02-09",
                                         "proof": passed, "outcome": "passed"})
        self.change(project, "deliver", dict(updated, date="2027-02-09", proof=passed))
        delivered = self.get(project)["lifecycle"]
        self.assertEqual(delivered["state"], "delivered")
        self.assertEqual(delivered["versions"]["accepted"][-1]["version"], "1.0.10")
        self.change(project, "reopen", reason="A regression lost an offline record")
        current = self.get(project)["lifecycle"]
        self.assertEqual(current["state"], "engaged")
        self.assertEqual(current["milestones"][0]["initial_target"], target)
        self.assertEqual([e["operation"] for e in current["history"]][-2:], ["deliver", "reopen"])


class RouteAutomation(ProjectClient):
    def test_epic_cross_team_lot_shared_prerequisite(self):
        route = self.card("routes", "Route automation")
        reports = self.card("reports", "Route reports")
        self.publish_cards()
        child = self.lot("Export route", "web", "cat-export")
        other = self.lot("Schedule drivers", "dispatch")
        shared = self.lot("Validate address list", "maps")
        original = self.call("work", "show", str(shared), "--json")
        self.attach(route, "package", "catalogue")
        self.attach(route, "lot", child)
        self.attach(route, "lot", other)
        for project in (route, reports):
            self.attach(project, "lot", shared, "prerequisite")
        rows = {r["id"]: r for r in self.get(route)["work"]["lots"]}
        self.assertEqual(set(rows), {child, other})
        self.assertEqual(len(rows[child]["paths"]), 2)
        self.assertEqual([r["id"] for r in self.get(route)["work"]["prerequisites"]], [shared])
        inverse = self.call("portfolio", "affected", str(shared))
        self.assertEqual({r["project_id"] for r in inverse["projects"]}, {route, reports})
        self.assertTrue(all(r["relations"] == ["prerequisite"] for r in inverse["projects"]))
        selection = self.call("portfolio", "list", "--id", route, "--id", reports)
        self.assertEqual(selection["counts"], {"lots": 2, "prerequisites": 1})
        shown = self.call("work", "show", str(shared), "--json")
        self.assertEqual({r["project_id"] for r in shown["roadmap_projects"]},
                         {route, reports})
        shown.pop("roadmap_projects")
        original.pop("roadmap_projects")
        self.assertEqual(shown, original)


class AccountingMigration(ProjectClient):
    def test_separate_cutovers_contract_and_precision(self):
        project = self.card("ledger", "Accounting migration")
        self.publish_cards()
        dates = {"north": {"precision": "month", "value": "2027-03"}, "south": {"precision": "unknown"},
                 "contract": {"precision": "day", "value": "2027-03-31"}}
        for name, date in dates.items():
            self.milestone(project, name, "contractual" if name == "contract" else "cutover")
            self.change(project, "accept-target", {"milestone": name, "date": date})
        self.assertIsNone(self.call("portfolio", "list")["projects"][0]["initial_delivery_target"])
        self.change(project, "designate", {"delivery_milestone": "north", "next_milestone": "south"})
        forecast = {"precision": "window", "start": "2027-04-02", "end": "2027-04-08"}
        self.change(project, "revise-forecast", {"milestone": "north", "date": forecast}, "Rehearsal moved")
        summary = self.call("portfolio", "list", "--id", project)["projects"][0]
        self.assertEqual(summary["initial_delivery_target"], dates["north"])
        self.assertEqual(summary["delivery_forecast"], forecast)
        self.assertEqual(summary["next_milestone"]["initial_target"], dates["south"])
        detail = self.get(project)["lifecycle"]
        self.assertEqual(detail["versions"], {"targeted": [], "distributed": [], "accepted": []})
        contract = next(m for m in detail["milestones"] if m["id"] == "contract")
        self.assertEqual((contract["kind"], contract["initial_target"]), ("contractual", dates["contract"]))


class AuthorityRecovery(ProjectClient):
    def test_proposal_refusal_replay_and_sync(self):
        project = self.card("authority", "Approval and recovery")
        self.publish_cards()
        self.change(project, "engage")
        self.milestone(project, "trial", "acceptance")
        proposal = self.request(project, "propose-target",
                                {"milestone": "trial", "date": {"precision": "month", "value": "2027-01"}})
        session = ("--session", "roadmap-proposal", "--harness", "codex")
        bind = self.command("mail", "bind", "field-planner", *session, "--pid", str(os.getpid()))
        self.assertEqual(bind.returncode, 0, bind.stderr)
        try:
            proposed = self.send(project, proposal, "field-planner")
            self.assertEqual(proposed["actor"], "field-planner")
            self.assertEqual(proposed["source"], proposal["source"])
            self.send(project, self.request(project, "deliver", {
                "date": "2027-01-10", "proof": {"kind": "evidence", "ref": "trial-passed"}}),
                actor="human:alice", ok=False)
        finally:
            unbind = self.command("mail", "unbind", *session)
            self.assertEqual(unbind.returncode, 0, unbind.stderr)
        before = self.get(project)
        self.assertIsNone(before["lifecycle"]["milestones"][0]["forecast"])
        doc = self.request(project, "deliver", {"date": "2027-01-10"})
        self.send(project, doc, ok=False)
        doc["data"]["proof"] = {"kind": "evidence", "ref": "trial-passed"}
        self.send(project, doc, "human:bruno", ok=False)
        self.assertEqual(self.get(project), before)
        event = self.send(project, doc)
        self.assertEqual(self.send(project, doc), event)
        delivered = self.get(project)
        self.sync()
        self.assertEqual(self.get(project), delivered)
        self.assertEqual(len(delivered["lifecycle"]["history"]), len(before["lifecycle"]["history"]) + 1)


class ClientSelection(ProjectClient):
    def test_legacy_views_and_rename_with_undated_selection(self):
        self.assertEqual(self.call("portfolio", "list")["projects"], [])
        execution = self.call("projects", "--project", "acme-web", "--json")
        self.assertEqual(execution["schema"], "ameesh-projects/1")
        self.assertEqual(self.call("plan", "show", "--project", "acme-web", "--json")["schema"], "ameesh-roadmap/1")
        self.assertEqual(self.call("plan", "export", "--project", "acme-web")["schema"], "ameesh-plan/1")
        project = self.card("rename", "Initial title")
        other = self.card("undated", "No date")
        self.publish_cards()
        lot = self.lot("Unscheduled work", "qa")
        self.attach(project, "lot", lot)
        self.card("rename", "New title")
        self.publish_cards()
        view = self.call("portfolio", "list", "--id", other, "--id", project, "--id", project)
        by_id = {r["id"]: r for r in view["projects"]}
        self.assertEqual(len(view["projects"]), 2)
        self.assertEqual(by_id[project]["title"], "New title")
        self.assertIsNone(by_id[other]["delivery_forecast"])
        self.assertEqual([r["id"] for r in self.get(project)["work"]["lots"]], [lot])


class SharedPortfolioOrder(ProjectClient):
    def test_two_editors_reader_and_replay_keep_delivery_dates(self):
        sql_dir = Path(__file__).resolve().parents[1] / "deploy" / "sql"
        installed = subprocess.run(
            [sys.executable, "-m", "ameesh.droits_roles", "--sql-dir", str(sql_dir),
             "--only", "role-roadmap-portfolio.sql"],
            cwd=self.tmp, env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        north = self.card("north", "Northern launch")
        expo = self.card("expo", "Exhibition launch")
        self.publish_cards()
        initial = [north, expo]
        dates = {north: "2027-03-01", expo: "2027-06-01"}
        for project in initial:
            self.milestone(project, "launch", "distribution")
            self.change(project, "designate", {"delivery_milestone": "launch"})
            self.change(project, "accept-target", {"milestone": "launch",
                                                   "date": {"precision": "day", "value": dates[project]}})
        before_projects = self.call("portfolio", "list", "--id", north, "--id", expo)
        self.assertEqual({row["id"]: row["initial_delivery_target"]["value"]
                          for row in before_projects["projects"]}, dates)
        name = "release-board"
        first_editor, second_editor, reader = "human:amaury", "human:celia", "human:reader"
        created = self.call("portfolio", "create", name, "--id", north, "--id", expo,
                            "--editor", first_editor, "--editor", second_editor,
                            "--reader", reader, "--actor", first_editor)
        self.assertEqual(created["schema"], "ameesh-portfolio/1")
        self.assertEqual(created["portfolio"]["projects"], initial)

        def order(actor):
            return self.call("portfolio", "order", name, "--actor", actor)["portfolio"]

        editor_snapshot = order(first_editor)
        other_snapshot = order(second_editor)
        self.assertEqual(editor_snapshot["version"], other_snapshot["version"])
        reader_snapshot = order(reader)
        self.assertEqual(reader_snapshot["projects"], initial)
        self.assertFalse(reader_snapshot["can_edit"])
        self.assertTrue(editor_snapshot["can_edit"])
        outsider = self.command("portfolio", "order", name, "--actor", "human:outsider")
        self.assertNotEqual(outsider.returncode, 0)
        self.assertNotIn(north, outsider.stdout + outsider.stderr)

        version = str(editor_snapshot["version"])
        move = ["portfolio", "move-before", name, expo, north, "--if-version", version]
        refused = self.command(*move, "--decision-id", "reader-move", "--actor", reader)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(order(reader)["version"], editor_snapshot["version"])
        impersonated = self.command(*move, "--decision-id", "editor-claim", "--actor", first_editor,
                                    principal=reader)
        self.assertNotEqual(impersonated.returncode, 0)
        self.assertEqual(order(reader)["projects"], initial)

        accepted = [*move, "--decision-id", "move-expo", "--actor", first_editor]
        receipt = self.call(*accepted)["event"]
        self.assertEqual(receipt["actor"], first_editor)
        self.assertEqual(self.call(*accepted)["event"], receipt)
        updated = order(reader)
        self.assertEqual(updated["projects"], [expo, north])
        self.assertEqual(updated["version"], editor_snapshot["version"] + 1)
        self.assertEqual(len(updated["history"]), len(reader_snapshot["history"]) + 1)
        self.assertEqual(updated["history"][-1]["actor"], first_editor)
        concurrent = self.command("portfolio", "move-before", name, north, expo,
                               "--if-version", str(other_snapshot["version"]),
                               "--decision-id", "move-north", "--actor", second_editor)
        self.assertEqual(concurrent.returncode, 3, concurrent.stderr)
        self.assertEqual(json.loads(concurrent.stderr)["error"], "conflict")
        self.assertEqual(order(second_editor)["projects"], updated["projects"])
        self.assertEqual(order(reader)["version"], updated["version"])
        self.assertEqual(self.call("portfolio", "list", "--id", north, "--id", expo), before_projects)
