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
            {'serverName': 'memoria'},
            {'serverUrl': 'https://memoria.example/*'},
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
        self.assertEqual(self.settings()['allowedMcpServers'], [
            {'serverName': 'memoria'}, {'serverUrl': 'https://memoria.example/*'}])
        self.assertEqual(applied.proof['mcp_tools'], {'memoria': MEMORIA_READ})
        self.assertNotIn('connectors', applied.proof)

    def test_http_mcp_server_is_admitted_by_url_next_to_connectors(self):
        # #9751 (manaty/ameesh#7046): with a serverUrl entry (connector), Claude
        # Code drops a remote server admitted by name only; stdio stays by name.
        self.card.fiche.data['tools'] = ['Read', 'mcp:memoria', *MEMORIA_READ,
                                         'mcp:rails', 'mcp__rails__query',
                                         'connector:claude_ai_Slack', *SLACK_READ]
        self.write_mcp({'memoria': {'type': 'http', 'url': 'http://127.0.0.1:4329/mcp'},
                        'rails': {'command': 'rails-mcp', 'args': []}})
        self.prepare()
        self.assertEqual(self.settings()['allowedMcpServers'], [
            {'serverName': 'memoria'},
            {'serverUrl': 'http://127.0.0.1:4329/*'},
            {'serverName': 'rails'},
            {'serverUrl': 'https://mcp.slack.com/*'}])
        applied = self.prepare()
        self.assertEqual(policy.dropped(applied, self.tmp.name), [])

    def test_attach_check_names_a_declared_server_the_policy_drops(self):
        # #9751: the pre-fix settings (memoria by name only, next to a
        # connector URL) drop memoria; the attach check says so.
        applied = self.prepare()
        path = policy.settings_path(applied)
        document = self.settings()
        document['allowedMcpServers'] = [
            entry for entry in document['allowedMcpServers']
            if entry != {'serverUrl': 'https://memoria.example/*'}]
        with open(path, 'w') as handle:
            json.dump(document, handle)
        (dropped,) = policy.dropped(applied, self.tmp.name)
        self.assertEqual(dropped[0], 'memoria')
        self.assertIn('https://memoria.example/mcp', dropped[1])
        self.assertEqual(avatar_connectors.dropped(
            {'allowedMcpServers': []}, {'rails': {'command': 'x'}}, ['rails']),
            [('rails', 'not in allowedMcpServers')])
        self.assertEqual(avatar_connectors.dropped(
            {'allowedMcpServers': [{'serverName': 'rails'}]}, {}, ['rails']),
            [('rails', 'absent from the MCP configuration')])
        self.assertEqual(avatar_connectors.dropped(
            None, {'memoria': {'url': 'http://x/mcp'}}, ['memoria', 'gone']),
            [('gone', 'absent from the MCP configuration')])
        self.assertIsNone(policy.settings_path(None))
        self.assertEqual(policy.dropped(None, self.tmp.name), [])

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

    def test_mcp_server_name_outside_claude_schema_is_refused(self):
        # #9748: Claude silently drops an allowedMcpServers entry whose
        # serverName is not [A-Za-z0-9_-]+; the declared server would never be
        # loaded. The card is refused instead, as soon as it is read, in both
        # modes and before any other policy error.
        for mode in ('journal', 'enforce'):
            self.mesh.federation['extensions']['ameesh']['action_gate']['mode'] = mode
            for name in ('memoria.local', 'memoria:local', 'memoria/local'):
                with self.subTest(mode=mode, name=name):
                    self.card.fiche.data['tools'] = ['Read', 'mcp:' + name]
                    self.refused('avatar-mcp-name-invalid')

    def test_canon_validation_reports_an_unadmittable_mcp_name(self):
        self.card.fiche.data['tools'] = ['Read', 'mcp:memoria.local']
        with self.assertRaises(spawn.SpawnToolsError) as error:
            policy.lists(self.card, self.mesh)
        self.assertEqual(error.exception.code, 'avatar-mcp-name-invalid')

    def test_settings_document_refuses_an_unadmittable_server_name(self):
        # A direct caller cannot write an entry Claude would silently ignore.
        block = spawn.support('claude')
        with self.assertRaises(spawn.SpawnToolsError) as error:
            avatar_connectors.settings(block, {}, ['memoria.local'], {})
        self.assertEqual(error.exception.code, 'avatar-mcp-name-invalid')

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
        self.card.fiche.data['tools'] = ['connector:claude_ai_Unknown', 'mcp__claude_ai_Unknown__search']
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
        self.assertIn(('claude_ai_Slack', 'https://mcp.slack.com/*'), block.connectors_known)
        self.assertIn(('claude_ai_Gmail', 'https://gmailmcp.googleapis.com/*'), block.connectors_known)
        raw = harnesses.get('claude').ameesh['spawn']
        self.assertEqual(harnesses._check_spawn(raw, 'claude.json'), [])

    def test_claude_descriptor_declares_owner_connectors_9732(self):
        block = spawn.support('claude')
        for name, url in (('claude_ai_Notion', 'https://mcp.notion.com/*'),
                          ('claude_ai_Figma', 'https://mcp.figma.com/*'),
                          ('claude_ai_Microsoft_365', 'https://microsoft365.mcp.claude.com/*'),
                          ('claude_ai_Claude_Docs', 'https://api.anthropic.com/v1/pages/mcp')):
            self.assertIn((name, url), block.connectors_known)
        self.assertEqual(block.connectors_named, (('claude-in-chrome', 'claude-in-chrome'),))
        self.assertEqual(block.connectors_args, (('claude-in-chrome', ('--chrome',)),))

    def test_named_connector_and_chrome_flag_9732(self):
        block = spawn.support('claude')
        chrome = ['mcp__claude-in-chrome__read_page']
        docs = ['mcp__claude_ai_Claude_Docs__search']
        document = avatar_connectors.settings(
            block, {'claude-in-chrome': chrome, 'claude_ai_Claude_Docs': docs,
                    'claude_ai_Notion': ['mcp__claude_ai_Notion__search']}, [], {})
        self.assertEqual(document['allowedMcpServers'], [
            {'serverName': 'claude-in-chrome'},
            {'serverUrl': 'https://api.anthropic.com/v1/pages/mcp'},
            {'serverUrl': 'https://mcp.notion.com/*'}])
        # #9743: every serverName must pass Claude's allowedMcpServers schema
        everything = avatar_connectors.settings(
            block, {name: ['mcp__%s__x' % name] for name, _ in
                    block.connectors_known + block.connectors_named}, [], {})
        for entry in everything['allowedMcpServers']:
            self.assertTrue(harnesses.SERVER_NAME.fullmatch(entry.get('serverName', 'url')), entry)
        matcher = re.compile(document['hooks']['PreToolUse'][0]['matcher'])
        self.assertIsNone(matcher.search('mcp__claude-in-chrome__read_page'))
        self.assertIsNotNone(matcher.search('mcp__claude-in-chrome__javascript_tool'))
        with tempfile.TemporaryDirectory() as tmp:
            _, args = avatar_connectors.apply(block, {'claude-in-chrome': chrome}, [], {}, tmp,
                                              ['--mcp-config', 'x', '--strict-mcp-config'])
            self.assertIn('--chrome', args)
            self.assertNotIn('--strict-mcp-config', args)
            _, args = avatar_connectors.apply(block, {'claude_ai_Notion': ['mcp__claude_ai_Notion__search']},
                                              [], {}, tmp, [])
            self.assertNotIn('--chrome', args)

    def test_invalid_connector_entry_is_reported_9732(self):
        raw = dict(harnesses.get('claude').ameesh['spawn'])
        for entry in ({'serverName': 'a', 'serverUrl': 'https://a'}, {}, {'serverUrl': 'http://a'},
                      {'serverName': ' a'}, {'serverName': 'claude.ai Claude Docs'},
                      {'serverName': 'a', 'flag': 'x'}, {'serverName': 'a', 'flag': ['']},
                      {'serverName': 'a', 'x': 1}):
            raw['connectors'] = {'flag': ['--settings', '{path}'], 'servers': {'x': entry}}
            with self.subTest(entry=entry):
                codes = {f.code for f in harnesses._check_spawn(raw, 'claude.json')}
                self.assertIn('harness-spawn-invalid', codes)
        self.assertEqual(spawn._connector_entries({'x': {'serverName': 'claude.ai Claude Docs'}}),
                         ((), (), ()))
        raw['connectors'] = {'flag': ['--settings', '{path}'], 'servers': {'x': {'serverName': 'a', 'flag': []}}}
        self.assertEqual(harnesses._check_spawn(raw, 'claude.json'), [])
        self.assertEqual(spawn._connector_entries({'x': {'serverName': 'a', 'flag': ['']}}), ((), (), ()))

    def test_invalid_connector_block_is_reported(self):
        raw = dict(harnesses.get('claude').ameesh['spawn'])
        for block in ({'flag': ['--settings']}, {'flag': ['--settings', '{path}'], 'servers': {'x': 'http://x'}},
                      'x'):
            raw['connectors'] = block
            with self.subTest(block=block):
                codes = {f.code for f in harnesses._check_spawn(raw, 'claude.json')}
                self.assertIn('harness-spawn-invalid', codes)


class FullHarnessTest(unittest.TestCase):
    """#9737: the owner's full harness, authorized by the account holder."""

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
        # #9737: the holder comes from the canon Host card of this host, a
        # source the agent cannot write; the host `accounts` holder is empty.
        self.holders = {'claude': {'primaire': 'human:smichea'}}
        self.host_card = types.SimpleNamespace(
            title='h1', fiche=types.SimpleNamespace(ref='home:hotes/h1.md@' + 'b' * 40),
            account_holder=lambda harness, name: self.holders.get(harness, {}).get(name))
        self.mesh.untrusted = False
        self.mesh.host = lambda name: self.host_card if name == 'h1' else None
        self.cfg = types.SimpleNamespace(host='h1')
        self.account = types.SimpleNamespace(name='primaire', holder='', harness='claude')

    def prepare(self, account=None, card=None):
        return policy.prepare(self.cfg, self.agent, self.tmp.name, self.tmp.name,
                              account=self.account if account is None else account)

    def settings(self):
        with open(os.path.join(self.tmp.name, avatar_connectors.SETTINGS_FILE)) as handle:
            return json.load(handle)

    def test_declared_servers_are_granted_whole_and_journaled(self):
        applied = self.prepare()
        self.assertTrue(applied.proof['full_harness']['verified'])
        self.assertEqual(applied.proof['full_harness']['responsible'], 'human:smichea')
        self.assertEqual(applied.proof['full_harness']['holder'], 'human:smichea')
        self.assertEqual(applied.proof['full_harness']['holder_source'],
                         'canon:home:hotes/h1.md@' + 'b' * 40)
        self.assertIn('--chrome', applied.args)
        self.assertEqual(applied.proof['read_servers'],
                         ['memoria', 'claude_ai_Slack', 'claude-in-chrome'])
        document = self.settings()
        self.assertEqual(document['allowedMcpServers'],
                         [{'serverName': 'memoria'},
                          {'serverUrl': 'https://mcp.slack.com/*'},
                          {'serverName': 'claude-in-chrome'}])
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
        # B #50396 (cx2): a failed call of a declared server is journaled too.
        self.assertEqual(document['hooks']['PostToolUseFailure'],
                         document['hooks']['PostToolUse'])

    def test_a_different_or_missing_canon_holder_is_refused(self):
        for holder in ('human:other', None, 'smichea'):
            self.holders = {'claude': {'primaire': holder}} if holder else {}
            with self.subTest(holder=holder), self.assertRaises(spawn.SpawnToolsError) as error:
                self.prepare()
            self.assertEqual(error.exception.code, 'avatar-full-harness-unauthorized')

    def test_the_holder_is_per_harness_and_per_host(self):
        """#9737: the same account name elsewhere proves nothing."""
        for change in ('harness', 'host'):
            self.holders = {'claude': {'primaire': 'human:smichea'}}
            self.cfg.host = 'h1'
            if change == 'harness':
                self.holders = {'codex': {'primaire': 'human:smichea'}}
            else:
                self.cfg.host = 'h2'
            with self.subTest(change=change), self.assertRaises(spawn.SpawnToolsError) as error:
                self.prepare()
            self.assertEqual(error.exception.code, 'avatar-full-harness-unauthorized')

    def test_host_and_canon_holders_must_agree(self):
        self.account.holder = 'human:other'
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, 'avatar-full-harness-unauthorized')
        self.account.holder = 'human:smichea'
        self.assertTrue(self.prepare().proof['full_harness']['verified'])

    def test_a_host_holder_alone_is_never_a_proof(self):
        """#9737: the agents' own user writes the host config (B 9737 impl-11)."""
        self.holders = {}
        self.account.holder = 'human:smichea'
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
        self.assertEqual(error.exception.code, 'avatar-full-harness-unauthorized')

    def test_an_untrusted_canon_proves_no_holder(self):
        self.mesh.untrusted = True
        with self.assertRaises(spawn.SpawnToolsError) as error:
            self.prepare()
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

    def test_empty_or_scalar_avatar_block_does_not_fail_the_harness(self):
        # #9749 (N of the 2/2 review of #9746): only a mapping can declare
        # `full_harness`; an empty or scalar `avatar:` block is not an avatar
        # (`avatars._section`) and must fall back to the normal read policy.
        self.mesh.federation['extensions']['ameesh']['action_gate']['mode'] = 'journal'
        self.card.fiche.data['tools'] = ['Read', 'mcp:memoria']
        for value in (None, False, 'yes', []):
            with self.subTest(value=value):
                self.card.fiche.data['avatar'] = value
                applied = self.prepare()
                self.assertIsNotNone(applied)
                self.assertNotIn('full_harness', applied.proof)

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


if __name__ == '__main__':
    unittest.main()
