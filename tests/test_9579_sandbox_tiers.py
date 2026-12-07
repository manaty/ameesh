# SPDX-License-Identifier: AGPL-3.0-only
import unittest
from types import SimpleNamespace

from ameesh.canon import sandbox_relay_tiers_problem
from ameesh.mediated_relay_policy import sandbox_policy, sandbox_tiers


class SandboxTiersTest(unittest.TestCase):
    def resolve(self, agent, host):
        return sandbox_tiers(SimpleNamespace(relay_tiers=agent),
                             SimpleNamespace(relay_tiers=host))

    def test_absence_keeps_legacy_and_host_cannot_expand(self):
        self.assertIsNone(self.resolve(None, ['plan']))
        self.assertEqual(self.resolve(['plan', 'deepseek', 'api'], ['api', 'plan']),
                         ('plan', 'api'))
        self.assertEqual(self.resolve(['plan'], []), ())
        self.assertEqual(self.resolve([], None), ())

    def test_bad_lists_are_rejected(self):
        for value in ('plan', ['plan', 'plan'], ['api_key'], [['plan']], [1]):
            with self.subTest(value=value):
                self.assertIsNotNone(sandbox_relay_tiers_problem(value, 'tiers'))
                with self.assertRaises(ValueError):
                    self.resolve(value, None)

    def test_compiles_canon_api_tier_without_enlarging_permissions(self):
        profile = SimpleNamespace(relay_tiers=['plan', 'deepseek', 'api'])
        host = SimpleNamespace(relay_tiers=['api', 'plan'])
        policy = sandbox_policy(profile, host, ref='pinned')
        self.assertEqual(policy.order, ('plan', 'api_key'))
        self.assertTrue(policy.allow_paid_fallback)
        self.assertIsNone(sandbox_policy(SimpleNamespace(relay_tiers=None), host, ref='pinned'))
        self.assertEqual(sandbox_policy(profile, SimpleNamespace(relay_tiers=[]), ref='pinned'), ())

from tests import test_sandbox_canon as fixture


class SandboxTiersCanonTest(fixture.SandboxCase):
    def test_cards_parse_and_validate_restriction(self):
        self.write('agents/contoso-reviewer.md', fixture.agent_card().replace(
            '  limits:\n', '  relay_tiers: [plan, deepseek, api]\n  limits:\n'))
        self.write('hotes/contoso-stg-reviewers.md', fixture.host_card().replace(
            '    job:\n', '    relay_tiers: [plan, api]\n    job:\n'))
        loaded, findings = self.load()
        self.assertNoError(findings)
        self.assertEqual(sandbox_tiers(loaded.agent('contoso-reviewer').sandbox,
                         loaded.host('contoso-stg-reviewers').policy.sandbox), ('plan', 'api'))

    def test_invalid_card_is_canon_error(self):
        self.write('agents/contoso-reviewer.md', fixture.agent_card().replace(
            '  limits:\n', '  relay_tiers: [plan, plan]\n  limits:\n'))
        _, findings = self.load()
        self.assertError(findings, 'agent-sandbox-invalid')
