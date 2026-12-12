# SPDX-License-Identifier: AGPL-3.0-only
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from ameesh.public import people


def agent(name, human='human:alice'):
    return NS(title=name, responsible=human, fiche=NS(data={'avatar': {}}))


def sample(*agents, readable=True):
    return NS(readable=readable, agents=agents,
              resolve_human=lambda h: h if h == 'human:alice' else None)


class AvatarContractTest(unittest.TestCase):
    def resolve(self, canons, rows, human='human:alice'):
        with patch.object(people.config, 'load', return_value=object()), \
             patch.object(people.canon, 'from_config_all', return_value=canons), \
             patch.object(people.registry, 'overview', return_value=rows):
            return people.avatar_for(human, object())

    def test_admission(self):
        c = sample(agent('alice-agent'))
        self.assertEqual(self.resolve([c], [{'name': 'alice-agent'}])['reason'], 'ok')
        for rows in ([], [{'name': 'alice-agent', 'retired_ts': 'now'}]):
            result = self.resolve([c], rows)
            self.assertEqual((result['avatar'], result['admitted'], result['reason']),
                             ('alice-agent', False, 'avatar_not_admitted'))

    def test_canon_human_id_grammar(self):
        for human in ('human:alice@example.org', 'human:alice+tag',
                      'human:' + 'a' * 128):
            c = NS(readable=True,
                   agents=[NS(title='alice-agent', responsible=human,
                              fiche=NS(data={'avatar': {}}))],
                   resolve_human=lambda h, human=human: h if h == human else None)
            result = self.resolve([c], [{'name': 'alice-agent'}], human)
            self.assertEqual((result['human'], result['avatar'], result['reason']),
                             (human, 'alice-agent', 'ok'))

    def test_refusals(self):
        self.assertEqual(self.resolve([sample()], [])['reason'], 'no_avatar')
        self.assertEqual(self.resolve([sample(agent('a'), agent('b'))], [])['reason'], 'duplicate_avatar')
        self.assertEqual(self.resolve([sample(readable=False)], [])['reason'], 'canon_unreadable')
        self.assertEqual(self.resolve([sample()], [], 'human:unknown')['reason'], 'invalid_human')
        result = self.resolve([sample()], [], 'human:/secret/path')
        self.assertEqual(result['reason'], 'invalid_human')
        self.assertNotIn('/secret/path', json.dumps(result))

    def test_exceptions_are_redacted(self):
        with patch.object(people.config, 'load', side_effect=ValueError('/secret/password')):
            result = people.avatar_for('human:alice', object())
        self.assertEqual(result['reason'], 'canon_unreadable')
        self.assertNotIn('/secret/password', json.dumps(result))
        with patch.object(people.config, 'load', side_effect=SystemExit('/secret/path')):
            result = people.avatar_for('human:alice', object())
        self.assertEqual(result['reason'], 'canon_unreadable')
        self.assertNotIn('/secret/path', json.dumps(result))
        with patch.object(people.config, 'load'), \
             patch.object(people.canon, 'from_config_all', return_value=[sample(agent('a'))]), \
             patch.object(people.registry, 'overview', side_effect=ValueError('secret')):
            self.assertEqual(people.avatar_for('human:alice', object())['reason'], 'registry_unreadable')
