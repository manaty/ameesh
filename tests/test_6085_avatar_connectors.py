# SPDX-License-Identifier: AGPL-3.0-only
"""#6085/#7859: read-only account connectors and MCP tools of an avatar."""
import json
import os
import re
import tempfile
import types
import unittest
from unittest import mock

from ameesh import avatar_connectors, avatar_tools as policy, canon, harnesses, spawn
from . import support  # noqa: F401  (isolated environment, L142)
from .test_7630_avatar_tools import avatar, mesh

MEMORIA_READ = ['mcp__memoria__inbox', 'mcp__memoria__search', 'mcp__memoria__ask',
                'mcp__memoria__read']
SLACK_READ = ['mcp__claude_ai_Slack__slack_read_thread',
              'mcp__claude_ai_Slack__slack_search_public_and_private']
GMAIL_READ = ['mcp__claude_ai_Gmail__search_threads', 'mcp__claude_ai_Gmail__get_thread']


class ConnectorPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = dict(name='avatar', canon_governed=True, harness='claude')
        self.card = avatar(dict(tools=['Read', 'mcp:memoria', *MEMORIA_READ,
                                       'connector:claude_ai_Slack', *SLACK_READ,
                                       'connector:claude_ai_Gmail', *GMAIL_READ]))
        self.mesh = mesh(self.card, mode='enforce')
        self.write_mcp({'memoria': {'type': 'http', 'url': 'https://memoria.example/mcp',
                                    'headers': {'Authorization': 'Bearer ${MEMORIA_TOKEN}'}}})
        patch = mock.patch.object(canon, 'load_configured', side_effect=lambda cfg: [self.mesh])
        patch.start()
        self.addCleanup(patch.stop)

    def write_mcp(self, servers):
        with open(os.path.join(self.tmp.name, '.mcp.json'), 'w') as handle:
            json.dump({'mcpServers': servers}, handle)

    def prepare(self, **kwargs):
        return policy.prepare(None, self.agent, self.tmp.name, self.tmp.name, **kwargs)

    def settings(self):
        with open(os.path.join(self.tmp.name, avatar_connectors.SETTINGS_FILE)) as handle:
            return json.load(handle)

    def refused(self, code):
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, code)

    def test_connectors_replace_strict_flag_with_private_settings(self):
        applied = self.prepare()
        path = os.path.join(self.tmp.name, avatar_connectors.SETTINGS_FILE)
        self.assertEqual(applied.args[:2], ('--tools', 'Read'))
        self.assertNotIn('--strict-mcp-config', applied.args)
        self.assertEqual(applied.args[-2:], ('--settings', path))
        self.assertIn('--mcp-config', applied.args)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(self.settings()['allowedMcpServers'], [
            # #9732: a remote `mcp:` server is admitted by URL as soon as a
            # connector adds a `serverUrl` entry (name matching stops then).
            {'serverUrl': 'https://memoria.example/mcp'},
            {'serverUrl': 'https://mcp.slack.com/*'},
            {'serverUrl': 'https://gmailmcp.googleapis.com/*'}])
        self.assertIs(self.settings()['disableAllHooks'], False)
        self.assertIn('PostToolUse', self.settings()['hooks'])

    def test_exact_mcp_read_tools_keep_strict_and_add_private_settings(self):
        self.card.fiche.data['tools'] = ['Read', 'mcp:memoria', *MEMORIA_READ]
        applied = self.prepare()
        path = os.path.join(self.tmp.name, avatar_connectors.SETTINGS_FILE)
        self.assertIn('--strict-mcp-config', applied.args)
        self.assertEqual(applied.args[-2:], ('--settings', path))
        self.assertEqual(self.settings()['allowedMcpServers'],
                         [{'serverUrl': 'https://memoria.example/mcp'}])
        self.assertEqual(applied.proof['mcp_tools'], {'memoria': MEMORIA_READ})
        self.assertNotIn('connectors', applied.proof)

    def test_hook_refuses_every_mcp_tool_not_named_in_the_card(self):
        self.prepare()
        (rule,) = self.settings()['hooks']['PreToolUse']
        self.assertIn('exit 2', rule['hooks'][0]['command'])
        refused = re.compile(rule['matcher'])  # same lookahead syntax in JavaScript
        for allowed in [*MEMORIA_READ, *SLACK_READ, *GMAIL_READ, 'Read', 'Bash']:
            self.assertIsNone(refused.search(allowed), allowed)
        for tool in ('mcp__memoria__delete', 'mcp__memoria__write',
                     'mcp__claude_ai_Slack__slack_send_message',
                     'mcp__claude_ai_Slack__slack_read_thread_and_reply',  # an upgrade's new tool
                     'mcp__claude_ai_Gmail__send_message', 'mcp__claude_ai_Gmail__create_draft',
                     'mcp__claude_ai_Gmail__get_attachment',  # not named by this card
                     'mcp__claude_ai_Notion__search', 'mcp__memoria2__search', 'mcp__other__x'):
            self.assertIsNotNone(refused.search(tool), tool)

    def test_journal_hook_is_limited_to_the_exact_read_tools(self):
        self.prepare()
        (rule,) = self.settings()['hooks']['PostToolUse']
        journaled = re.compile(rule['matcher'])
        for tool in [*MEMORIA_READ, *SLACK_READ, *GMAIL_READ]:
            self.assertIsNotNone(journaled.search(tool), tool)
        for tool in ('mcp__memoria__delete', 'mcp__claude_ai_Gmail__send_message', 'Read'):
            self.assertIsNone(journaled.search(tool), tool)
        self.assertEqual(rule['hooks'][0]['command'], avatar_connectors.JOURNAL)

    def test_proof_journals_connector_and_mcp_tool_names_and_digest(self):
        applied = self.prepare()
        self.assertEqual(applied.proof['connectors'], {'claude_ai_Slack': SLACK_READ,
                                                       'claude_ai_Gmail': GMAIL_READ})
        self.assertEqual(applied.proof['mcp_tools'], {'memoria': MEMORIA_READ})
        self.assertEqual(applied.proof['tools'], ['Read'])
        self.assertEqual(applied.proof['mcp'], ['memoria'])
        self.card.fiche.data['tools'] = [t for t in self.card.fiche.data['tools']
                                         if t != GMAIL_READ[1]]
        self.assertNotEqual(applied.proof['digest'], self.prepare().proof['digest'])

    def test_attach_wake_hooks_merge_into_the_same_settings_and_rehash(self):
        applied = self.prepare()
        settings = policy.settings_path(applied)
        self.assertTrue(settings)
        avatar_connectors.merge(settings, {'hooks': {'SessionStart': [
            {'hooks': [{'type': 'command', 'command': 'agent-mail wait',
                        'asyncRewake': True}]}]}})
        rehashed = policy.rehash(applied, self.tmp.name)
        self.assertNotEqual(applied.proof['digest'], rehashed.proof['digest'])
        self.assertEqual(rehashed.args, applied.args)
        document = self.settings()
        self.assertIn('PreToolUse', document['hooks'])
        self.assertIn('PostToolUse', document['hooks'])
        self.assertIn('SessionStart', document['hooks'])

    def test_card_without_read_policy_is_unchanged_and_clears_stale_settings(self):
        self.prepare()
        self.card.fiche.data['tools'] = ['Read']
        applied = self.prepare()
        self.assertIn('--strict-mcp-config', applied.args)
        self.assertNotIn('--settings', applied.args)
        self.assertNotIn('connectors', applied.proof)
        self.assertNotIn('mcp_tools', applied.proof)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, avatar_connectors.SETTINGS_FILE)))

    def test_enforce_requires_an_exact_list_for_each_mcp_server(self):
        self.card.fiche.data['tools'] = ['Read', 'mcp:memoria']
        self.refused('avatar-mcp-without-tools')

    def test_journal_mode_keeps_the_whole_server_prefix(self):
        self.mesh.federation['extensions']['ameesh']['action_gate']['mode'] = 'journal'
        self.card.fiche.data['tools'] = ['Read', 'mcp:memoria']
        applied = self.prepare()
        # A journal-mode server without an exact list keeps the historical
        # strict MCP configuration (all its tools); no private settings needed.
        self.assertIn('--strict-mcp-config', applied.args)
        self.assertNotIn('--settings', applied.args)
        self.assertNotIn('mcp_tools', applied.proof)
        block = spawn.support('claude')
        document = avatar_connectors.settings(block, {}, ['memoria'], {})
        refused = re.compile(document['hooks']['PreToolUse'][0]['matcher'])
        self.assertIsNone(refused.search('mcp__memoria__delete'))
        self.assertNotIn('PostToolUse', document['hooks'])

    def test_journal_mode_applies_the_same_card(self):
        self.mesh.federation['extensions']['ameesh']['action_gate']['mode'] = 'journal'
        self.assertIn('--settings', self.prepare().args)

    def test_connector_without_named_tools_is_refused(self):
        self.card.fiche.data['tools'] = ['Read', 'connector:claude_ai_Slack']
        self.refused('avatar-connector-without-tools')

    def test_tool_of_an_undeclared_server_is_refused(self):
        self.card.fiche.data['tools'] = ['Read', *SLACK_READ]
        self.refused('avatar-connector-tool-orphan')
        self.card.fiche.data['tools'] = ['mcp:memoria', 'mcp__other__search']
        self.refused('avatar-connector-tool-orphan')

    def test_server_declared_twice_is_refused(self):
        self.card.fiche.data['tools'] = ['mcp:claude_ai_Slack',
                                         'connector:claude_ai_Slack', *SLACK_READ]
        self.refused('avatar-connector-conflict')

    def test_unknown_or_malformed_connector_is_refused(self):
        self.card.fiche.data['tools'] = ['connector:claude_ai_Unknown',
                                         'mcp__claude_ai_Unknown__search']
        self.refused('avatar-connector-unknown')
        for value in ('connector:', 'connector:claude.ai Slack'):
            self.card.fiche.data['tools'] = [value]
            with self.subTest(value=value), self.assertRaises(spawn.SpawnToolsError):
                self.prepare()
        self.card.fiche.data['tools'] = ['connector:claude_ai_Slack', 'mcp__claude_ai_Slack__']
        self.refused('avatar-connector-tool-invalid')

    def test_harness_without_connector_support_is_refused(self):
        block = spawn.support('claude')
        stripped = spawn.Support(block.harness, block.tools_flag, block.mcp_flag, block.mcp_source,
                                 block.deny_flag)
        with mock.patch.object(spawn, 'support', return_value=stripped):
            self.refused('avatar-tools-unsupported')

    def test_canon_validation_reports_connector_errors(self):
        self.card.fiche.data['tools'] = ['connector:claude_ai_Slack']
        with self.assertRaises(spawn.SpawnToolsError) as error:
            policy.lists(self.card, self.mesh)
        self.assertEqual(error.exception.code, 'avatar-connector-without-tools')

    def test_shipped_claude_ai_connectors_are_known(self):
        for name, url in (('claude_ai_Notion', 'https://mcp.notion.com/*'),
                          ('claude_ai_Figma', 'https://mcp.figma.com/*'),
                          ('claude_ai_Claude_Docs', 'https://api.anthropic.com/v1/pages/mcp'),
                          ('claude_ai_Microsoft_365', 'https://microsoft365.mcp.claude.com/*')):
            self.card.fiche.data['tools'] = [
                'connector:' + name,
                'mcp__%s__search' % name,
                'mcp__%s__read' % name,
            ]
            with self.subTest(name=name):
                applied = self.prepare()
                self.assertIn(name, applied.proof['connectors'])
                self.assertIn({'serverUrl': url}, self.settings()['allowedMcpServers'])

    def test_builtin_chrome_is_declarable_and_loads_with_its_flag(self):
        tools = ['mcp__claude-in-chrome__navigate',
                 'mcp__claude-in-chrome__read_page']
        self.card.fiche.data['tools'] = ['Read', 'connector:claude-in-chrome', *tools]
        applied = self.prepare()
        self.assertIn('--chrome', applied.args)
        document = self.settings()
        # A built-in server skips allowedMcpServers; it is admitted by the hook.
        self.assertNotIn('claude-in-chrome', json.dumps(document['allowedMcpServers']))
        refused = re.compile(document['hooks']['PreToolUse'][0]['matcher'])
        for tool in tools:
            self.assertIsNone(refused.search(tool), tool)
        self.assertIsNotNone(refused.search('mcp__claude-in-chrome__upload'))
        journaled = re.compile(document['hooks']['PostToolUse'][0]['matcher'])
        for tool in tools:
            self.assertIsNotNone(journaled.search(tool), tool)
        self.assertIsNone(journaled.search('mcp__claude-in-chrome__upload'))

    def test_builtin_chrome_still_requires_a_tool_or_full_harness(self):
        self.card.fiche.data['tools'] = ['Read', 'connector:claude-in-chrome']
        self.refused('avatar-connector-without-tools')

    def test_host_connector_map_adds_a_url_without_a_release(self):
        cfg = types.SimpleNamespace(
            host='ameesh-agents-2',
            connectors={'claude': {'claude_ai_Custom': 'https://mcp.example.com/*'}})
        self.card.fiche.data['tools'] = ['connector:claude_ai_Custom',
                                         'mcp__claude_ai_Custom__read']
        applied = policy.prepare(cfg, self.agent, self.tmp.name, self.tmp.name)
        self.assertEqual(self.settings()['allowedMcpServers'],
                         [{'serverUrl': 'https://mcp.example.com/*'}])
        self.assertEqual(applied.proof['connectors'], {'claude_ai_Custom':
                                                      ['mcp__claude_ai_Custom__read']})

    def test_host_connector_map_is_validated(self):
        with self.assertRaises(spawn.SpawnToolsError) as error:
            spawn.support('claude', {'bad name': 'https://x/*'})
        self.assertEqual(error.exception.code, 'spawn-connectors-invalid')
        with self.assertRaises(spawn.SpawnToolsError) as error:
            spawn.support('claude', {'ok': 'http://not-https/*'})
        self.assertEqual(error.exception.code, 'spawn-connectors-invalid')


class FullHarnessTest(unittest.TestCase):
    """#9732: the owner's full harness, authorized by the account holder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = dict(name='avatar', canon_governed=True, harness='claude')
        self.card = types.SimpleNamespace(
            title='avatar', responsible='human:smichea',
            fiche=types.SimpleNamespace(
                data={'avatar': {'full_harness': True},
                      'tools': ['default', 'mcp:memoria',
                                'connector:claude_ai_Slack',
                                'connector:claude-in-chrome']},
                ref='home:agents/avatar.md@' + 'a' * 40))
        self.mesh = types.SimpleNamespace(
            readable=True,
            federation={'extensions': {'ameesh': {'action_gate': {'mode': 'enforce'}}}},
            owns=lambda value: value in (None, ''),
            agent=lambda name: self.card,
            resolve_human=lambda value: value if value == 'human:smichea' else None)
        with open(os.path.join(self.tmp.name, '.mcp.json'), 'w') as handle:
            json.dump({'mcpServers': {'memoria': {'command': 'true'}}}, handle)
        patch = mock.patch.object(canon, 'load_configured', side_effect=lambda cfg: [self.mesh])
        patch.start()
        self.addCleanup(patch.stop)
        self.account = types.SimpleNamespace(name='primaire',
                                             holder='human:smichea', harness='claude')

    def prepare(self, account=None, card=None):
        return policy.prepare(None, self.agent, self.tmp.name, self.tmp.name,
                              account=self.account if account is None else account)

    def settings(self):
        with open(os.path.join(self.tmp.name, avatar_connectors.SETTINGS_FILE)) as handle:
            return json.load(handle)

    def test_declared_servers_are_granted_whole_and_journaled(self):
        applied = self.prepare()
        self.assertTrue(applied.proof['full_harness']['verified'])
        self.assertEqual(applied.proof['full_harness']['responsible'], 'human:smichea')
        self.assertEqual(applied.proof['full_harness']['holder'], 'human:smichea')
        self.assertIn('--chrome', applied.args)
        self.assertEqual(applied.proof['read_servers'],
                         ['memoria', 'claude_ai_Slack', 'claude-in-chrome'])
        document = self.settings()
        self.assertEqual(document['allowedMcpServers'],
                         [{'serverName': 'memoria'},
                          {'serverUrl': 'https://mcp.slack.com/*'}])
        refused = re.compile(document['hooks']['PreToolUse'][0]['matcher'])
        for tool in ('mcp__memoria__delete', 'mcp__claude_ai_Slack__slack_send_message',
                     'mcp__claude-in-chrome__upload'):
            self.assertIsNone(refused.search(tool), tool)
        self.assertIsNotNone(refused.search('mcp__other__x'))
        journaled = re.compile(document['hooks']['PostToolUse'][0]['matcher'])
        for tool in ('mcp__memoria__delete', 'mcp__claude_ai_Slack__slack_send_message',
                     'mcp__claude-in-chrome__upload'):
            self.assertIsNotNone(journaled.search(tool), tool)
        self.assertIsNone(journaled.search('mcp__other__x'))

    def test_a_different_or_missing_holder_is_refused(self):
        for holder in ('human:other', '', 'smichea'):
            account = types.SimpleNamespace(name='primaire', holder=holder, harness='claude')
            with self.subTest(holder=holder), self.assertRaises(spawn.SpawnToolsError) as error:
                self.prepare(account=account)
            self.assertEqual(error.exception.code, 'avatar-full-harness-unauthorized')

    def test_unverified_precheck_never_records_or_launches(self):
        applied = policy.prepare(None, self.agent, self.tmp.name, self.tmp.name,
                                 account=None)
        self.assertFalse(applied.proof['full_harness']['verified'])
        with self.assertRaises(spawn.SpawnToolsError) as error:
            policy.record(None, 'avatar', applied, 'turn')
        self.assertEqual(error.exception.code, 'avatar-full-harness-unverified')

    def test_full_harness_requires_an_explicit_tools_list(self):
        self.mesh.federation['extensions']['ameesh']['action_gate']['mode'] = 'journal'
        self.card.fiche.data.pop('tools')
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, 'avatar-tools-missing')

    def test_declaration_is_strict_and_requires_a_canon_member(self):
        self.card.fiche.data['avatar'] = {'full_harness': 'yes'}
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, 'avatar-full-harness-invalid')
        self.card.fiche.data['avatar'] = {'full_harness': True}
        self.card.responsible = 'human:unknown'
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, 'avatar-full-harness-responsible')


class McpCredentialTest(unittest.TestCase):
    def copy(self, server):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, '.mcp.json'), 'w') as handle:
                json.dump({'mcpServers': {'memoria': server}}, handle)
            return spawn.mcp_servers(root, '.mcp.json', ['memoria'])['memoria']

    def test_environment_placeholders_are_copied_verbatim(self):
        for server in ({'type': 'http', 'url': 'https://m.example/mcp',
                        'headers': {'Authorization': 'Bearer ${MEMORIA_TOKEN}', 'X-Org': 'acme'}},
                       {'command': 'memoria-mcp', 'env': {'MEMORIA_TOKEN': '${MEMORIA_TOKEN}'}}):
            with self.subTest(server=server):
                self.assertEqual(self.copy(server), server)

    def test_literal_credentials_are_refused(self):
        for server in ({'type': 'http', 'url': 'https://m.example/mcp',
                        'headers': {'Authorization': 'Bearer 3f9a1c0d2b7e'}},
                       {'type': 'http', 'url': 'https://m.example/mcp',
                        'headers': {'X-Api-Key': '${MEMORIA_TOKEN}x'}},
                       {'command': 'memoria-mcp', 'env': {'MEMORIA_TOKEN': 'opaque'}},
                       {'command': 'memoria-mcp', 'env': {'MEMORIA_TOKEN': '${UNSET:-opaque}'}},
                       {'type': 'http', 'url': 'https://m.example/mcp?access_token=opaque'},
                       {'type': 'http', 'url': 'https://user:opaque@m.example/mcp'}):
            with self.subTest(server=server), self.assertRaises(spawn.SpawnToolsError) as error:
                self.copy(server)
            self.assertEqual(error.exception.code, 'spawn-context-secret')
            self.assertNotIn('opaque', str(error.exception))


class DescriptorTest(unittest.TestCase):
    def test_claude_descriptor_declares_known_connectors(self):
        block = spawn.support('claude')
        self.assertEqual(block.connectors_replaces, ('--strict-mcp-config',))
        for name, url in (('claude_ai_Slack', 'https://mcp.slack.com/*'),
                          ('claude_ai_Gmail', 'https://gmailmcp.googleapis.com/*'),
                          ('claude_ai_Notion', 'https://mcp.notion.com/*'),
                          ('claude_ai_Figma', 'https://mcp.figma.com/*'),
                          ('claude_ai_Claude_Docs', 'https://api.anthropic.com/v1/pages/mcp'),
                          ('claude_ai_Microsoft_365', 'https://microsoft365.mcp.claude.com/*')):
            self.assertIn((name, url), block.connectors_known)
        self.assertEqual(dict(block.connectors_builtin),
                         {'claude-in-chrome': ('--chrome',)})
        raw = harnesses.get('claude').ameesh['spawn']
        self.assertEqual(harnesses._check_spawn(raw, 'claude.json'), [])

    def test_invalid_connector_block_is_reported(self):
        raw = dict(harnesses.get('claude').ameesh['spawn'])
        for block in ({'flag': ['--settings']},
                      {'flag': ['--settings', '{path}'], 'servers': {'x': 'http://x'}},
                      {'flag': ['--settings', '{path}'], 'builtin': {'chrome': {'flag': 'yes'}}},
                      'x'):
            raw['connectors'] = block
            with self.subTest(block=block):
                codes = {f.code for f in harnesses._check_spawn(raw, 'claude.json')}
                self.assertIn('harness-spawn-invalid', codes)


if __name__ == '__main__':
    unittest.main()
