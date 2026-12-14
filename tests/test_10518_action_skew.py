# SPDX-License-Identifier: AGPL-3.0-only
"""A canon may be ahead of the installed module (a mixed fleet, #7634)."""
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_canon
from tests.test_l98_modules_activation import FakeEntryPoint, external_points, federation
from tests.test_9650_action_schemas import typed_module
from tests.test_10479_couverture_composants import FakeEvents, HOSTS, NOW, REAL
from ameesh import (action_schemas, actions, canon, canon_cli, component_probes,
                    component_report as cr, connectors, module_actions, modules)


def policy(classes=None):
    if classes is None:
        classes = {"typed-mail": {"send": "irreversible", "archive": "reversible"},
                   "acme-workspace": {"publish": "irreversible"}}
    raw = federation(projects={"demo": {"modules": {
        "typed-actions": {"action_classes": classes}}}})
    return canon.Canon(root=".", readable=True, federation=raw)


def host(new=False):
    module = typed_module()
    if new:
        class Workspace(module.MailConnector):
            name = "acme-workspace"
        module.ACTION_CONNECTORS[Workspace.name] = Workspace
    else:
        del module.ACTION_SCHEMAS["typed-mail"]["archive"]
    point = FakeEntryPoint(module, "typed-actions")
    point.dist.version = "0.7.0" if new else "0.6.0"
    return external_points(point)


class SkewTest(unittest.TestCase):
    def test_old_host_serves_its_subset_without_refusing_placement(self):
        c = policy()
        with host():
            resolution = modules.resolve(c.federation, c)
            self.assertEqual(resolution.rows[0]["rules"][-1]["connectors"],
                             {"typed-mail": {"send": "irreversible"}})
            self.assertFalse(modules.agent_needs(resolution.warnings, ["demo"]))
            self.assertEqual({(w["connector"], w["operation"]) for w in resolution.warnings},
                             {("acme-workspace", "publish"), ("typed-mail", "archive")})
            for w in resolution.warnings:
                self.assertEqual(w["code"], "project-action-unsupported")
                self.assertEqual(w["distribution"], "ameesh-sample-module")
                self.assertEqual(w["version"], "0.6.0")
            self.assertFalse(canon.blocking(canon.validate(c)).global_errors)
        with host(new=True):
            self.assertFalse(modules.resolve(c.federation, c).warnings)

    def test_bad_entries_are_errors_even_on_missing_connector(self):
        with host():
            for value in ([], {"bad name": {}}, {"other": []}, {"other": {"bad op": "costly"}},
                          {"other": {"op": "invented"}}, {"other": {"op": []}}):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    modules.resolve(policy(value).federation)

    def test_strict_check_only_promotes_the_action_diagnostic(self):
        with host(), mock.patch.object(canon_cli, "_recorded", return_value=None), \
                mock.patch.object(canon_cli, "_process_block_json", return_value=None), \
                mock.patch("ameesh.persona_memory.canon_findings", return_value=[]), \
                mock.patch("ameesh.canon_review_coverage.findings", return_value=[]):
            for strict in (False, True):
                sink = []
                code = canon_cli._check_one(SimpleNamespace(host="local"),
                                            SimpleNamespace(json=True, strict=strict),
                                            policy(), sink=sink)
                self.assertEqual(bool(code), strict)
                rows = [f for f in sink[0]["findings"] if f["code"] == module_actions.UNSUPPORTED]
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["severity"], canon.ERROR if strict else canon.WARNING)
                self.assertEqual(rows[0]["version"], "0.6.0")

    def test_host_publication_clears_on_upgrade_and_expires(self):
        with host():
            warnings = component_probes.action_warnings([policy()])
        self.assertEqual(len(warnings), 2)
        events = FakeEvents()
        events.now = NOW
        def read(now):
            by_host = {}
            cr.shared_observations(events.recent_type(cr.PROBE_EVENT, 1, 10),
                                   REAL, {h.name: h for h in HOSTS},
                                   now=now, warnings_by_host=by_host)
            return by_host.get("vm-2", [])
        before = cr.probe_payload("vm-2", "agents", REAL, {}, action_warnings=warnings)
        self.assertTrue(cr.publish_probe(events, before, now=NOW))
        self.assertEqual(read(NOW), warnings)
        report = cr.Report(None, (), action_warnings=tuple(
            dict(w, host="vm-2") for w in read(NOW)))
        self.assertEqual(report.to_dict()["action_warnings"][0]["host"], "vm-2")
        self.assertIn("acme-workspace/publish", " ".join(cr.format_report(report)))
        self.assertEqual(read(NOW + cr.PROBE_FRESH_S + 1), [])
        after = cr.probe_payload("vm-2", "agents", REAL, {})
        self.assertTrue(cr.publish_probe(events, after, now=NOW + 1))
        self.assertEqual(read(NOW + 1), [])


class SharedPolicyTest(test_canon._CanonDbCase):
    def test_sync_in_either_order_never_grants_or_removes_another_hosts_actions(self):
        c = policy()
        for new in (False, True, False, True):
            with host(new):
                modules.sync(self.db, c)
                mail = connectors.get("typed-mail")
                self.assertEqual(module_actions.policy_class(self.db, mail, "demo", "send"),
                                 "irreversible")
                offered = {r["operation"] for r in action_schemas.admitted(self.db, "demo")}
                if new:
                    self.assertEqual(offered, {"send", "publish", "archive"})
                    self.assertEqual(module_actions.policy_class(
                        self.db, connectors.get("acme-workspace"), "demo", "publish"),
                        "irreversible")
                else:
                    self.assertEqual(offered, {"send"})
                    with self.assertRaisesRegex(connectors.ConnectorError, "not installed"):
                        connectors.get("acme-workspace")
                    with self.assertRaisesRegex(actions.ActionError, "not supported"):
                        module_actions.policy_class(self.db, mail, "demo", "archive")
                    with self.assertRaisesRegex(actions.ActionError, "not installed"):
                        module_actions.check_action(self.db, dict(
                            project="demo", connector="acme-workspace", operation="publish"))
                    ok, lines = modules.doctor_lines(self.db, [c])
                    self.assertTrue(ok, lines)
                    self.assertIn("project-action-unsupported", " ".join(lines))
