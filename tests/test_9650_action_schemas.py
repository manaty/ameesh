# SPDX-License-Identifier: AGPL-3.0-only
"""#9650 (manaty/ameesh#6881): typed action operations, `action describe` and
the actions MCP server, with one fixture module that declares schemas
(`typed-actions`) and one that does not (`bench-actions`)."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import time
import unittest
from unittest import mock

from ameesh import action_schemas, actions, actions_cli, mcp_actions, modules, receipts
from ameesh.modules import registry
from ameesh.modules.storage import ModuleStore
from tests.support import standing_limits
from tests.test_actions import ActionsBase, AGENT, ALICE, POLICY
from tests.test_l98_modules_activation import (FakeEntryPoint, canon_with, external_points,
                                               federation)
from tests.webauthn_soft import make_request

FIXTURES = Path(__file__).parent / 'fixtures'


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def typed_module():
    return load(FIXTURES / 'module_action_schemas' / 'typed_actions.py', 'typed_actions_9650')


def bench_module():
    return load(FIXTURES / 'module_connector_bench' / 'bench_actions.py', 'bench_actions_9650')


def points(*extra):
    return external_points(FakeEntryPoint(typed_module(), 'typed-actions'),
                           FakeEntryPoint(bench_module(), 'bench-actions'), *extra)


SEND = {'to': 'ops@example.org', 'subject': 'hello'}


class SchemaContractTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, AMEESH_MODULES='bare'))

    def test_modules_json_reports_typed_operations(self):
        with points():
            found = registry.discover()
            self.assertFalse(found.refused, found.refused)
            typed = found.get('typed-actions').as_dict()
            self.assertEqual(typed['action_schemas'], {'typed-mail': ['archive', 'send']})
            self.assertEqual(found.get('bench-actions').as_dict()['action_schemas'], {})

    def refused_with(self, mutate, reason):
        module = typed_module()
        mutate(module.ACTION_SCHEMAS['typed-mail'])
        with external_points(FakeEntryPoint(module, 'typed-actions')):
            found = registry.discover()
            self.assertIsNone(found.get('typed-actions'))
            self.assertEqual(len(found.refused), 1, found.refused)
            self.assertIn(reason, found.refused[0]['error'])
            self.assertNotIn('typed-mail', registry.action_connectors())

    def test_malformed_declarations_refuse_the_module(self):
        cases = (
            (lambda s: s['send']['args'].update(oneOf=[]), "unsupported JSON Schema keyword 'oneOf'"),
            (lambda s: s['send'].update({'class': 'cheap'}), "class 'cheap'"),
            (lambda s: s['send'].update(target='mailbox:{body}'), 'placeholder {body}'),
            (lambda s: s['send'].update(target='mailbox:{to!r}'), 'placeholder'),
            (lambda s: s['send'].pop('description'), "missing ['description']"),
            (lambda s: s['send']['args'].update(type='array'), 'type object'),
            (lambda s: s['send']['args']['properties']['to'].update(pattern='('), 'invalid pattern'),
            (lambda s: s.update({'bad op': s['send']}), "invalid operation 'bad op'"),
        )
        for mutate, reason in cases:
            with self.subTest(reason=reason):
                self.refused_with(mutate, reason)

    def test_any_malformed_value_refuses_the_module_without_crashing_discovery(self):
        # review B ameesh-dev5: a TypeError or a non-JSON value escaped the refusal
        props = lambda s: s['send']['args']['properties']
        cases = (
            (lambda s: s['send']['args'].update(required=[['to']]), 'required must list'),
            (lambda s: props(s)['to'].update(default=object()), 'not a JSON value'),
            (lambda s: props(s)['to'].update(enum=[object()]), 'not a JSON value'),
            (lambda s: props(s)['to'].update(const=object()), 'not a JSON value'),
            (lambda s: props(s)['to'].update(description=object()), 'not a JSON value'),
            (lambda s: props(s)['to'].update(maxLength=float('nan')), 'not a JSON number'),
            (lambda s: props(s).update({1: {'type': 'string'}}), 'is not a string'),
            (lambda s: props(s)['to'].update(enum=('a', 'b')), 'not a JSON value'),
            (lambda s: s['send']['args'].update(type=[['object']]), 'invalid type'),
            (lambda s: props(s)['to'].update(pattern=3), 'invalid pattern'),
            # review B ameesh-dev5: OverflowError from re.compile
            (lambda s: props(s)['to'].update(pattern='a{4294967296}'), 'invalid pattern'),
            # review N ameesh-dev5 (#9658): an isolated surrogate is not UTF-8,
            # so it must refuse the module instead of killing the output
            (lambda s: s['send'].update(description='x\ud800'), 'not valid UTF-8'),
            (lambda s: props(s)['to'].update(enum=['ok', 'x\ud800']), 'not valid UTF-8'),
            (lambda s: props(s).update({'x\ud800': {'type': 'string'}}), 'not valid UTF-8'),
        )
        for mutate, reason in cases:
            with self.subTest(reason=reason):
                self.refused_with(mutate, reason)

    def test_valid_unicode_is_still_accepted(self):
        module = typed_module()
        module.ACTION_SCHEMAS['typed-mail']['send']['description'] = 'envoi — éàü 日本'
        with external_points(FakeEntryPoint(module, 'typed-actions')):
            found = registry.discover()
            self.assertFalse(found.refused, found.refused)
            self.assertEqual(found.get('typed-actions').as_dict()['action_schemas'],
                             {'typed-mail': ['archive', 'send']})

    def test_a_schema_must_name_a_connector_of_the_module(self):
        module = typed_module()
        module.ACTION_SCHEMAS = {'other-mail': module.ACTION_SCHEMAS['typed-mail']}
        with external_points(FakeEntryPoint(module, 'typed-actions')):
            self.assertIn('not one of its action connectors',
                          registry.discover().refused[0]['error'])

    def test_validation_follows_json_types(self):
        schema = typed_module().ACTION_SCHEMAS['typed-mail']
        send, archive = schema['send'], schema['archive']
        self.assertEqual(action_schemas.validate(send, dict(SEND))[1], 'mailbox:ops@example.org')
        self.assertEqual(action_schemas.validate(archive, {'message': 7})[1], 'message:7')
        for entry, args, fragment in (
                (archive, {'message': True}, 'args.message: integer expected'),
                (archive, {'message': 0}, 'must be >= 1'),
                (archive, {}, 'args.message: required'),
                (send, dict(SEND, to='nobody'), 'does not match'),
                (send, dict(SEND, extra=1), 'args.extra: not allowed'),
                (send, dict(SEND, cc=['a', 2]), 'args.cc[1]: string expected'),
                (send, dict(SEND, subject=''), 'at least 1 characters')):
            with self.subTest(args=args), self.assertRaises(action_schemas.InvalidArgs) as ctx:
                action_schemas.validate(entry, args)
            self.assertTrue(any(fragment in error for error in ctx.exception.errors),
                            ctx.exception.errors)

    def test_tool_names_are_readable_when_reversible(self):
        self.assertEqual(action_schemas.tool_name('example-mail', 'send'), 'example_mail__send')
        self.assertEqual(action_schemas.tool_name('example-documents', 'create-draft'),
                         'example_documents__create_draft')

    def test_tool_names_never_collide(self):
        # Single-underscore flattening merged these pairs (review B, ameesh-cx2).
        pairs = [('foo-bar', 'baz'), ('foo', 'bar-baz'), ('foo_bar', 'baz'),
                 ('foo', 'bar_baz'), ('foo.bar', 'baz'), ('foo', 'bar.baz'),
                 ('foo', 'bar:baz'), ('foo', 'bar/baz'), ('foo', 'h' + '0' * 16),
                 ('example-documents', 'doc:create'), ('c' * 64, 'send'),
                 ('c' * 64, 'sent'), ('a' * 30, 'b' * 40), ('a' * 30, 'b' * 41)]
        names = [action_schemas.tool_name(c, o) for c, o in pairs]
        self.assertEqual(len(set(names)), len(names), names)
        for name in names:
            self.assertRegex(name, r'^[A-Za-z0-9_-]{1,64}$')
            # one MCP tool for the avatar allow-list: server, then this name
            self.assertEqual(spawn_tool_re().fullmatch('mcp__ameesh-actions__' + name).group(2),
                             name)
        self.assertEqual(action_schemas.tool_name('foo', 'bar:baz'),
                         action_schemas.tool_name('foo', 'bar:baz'))


def spawn_tool_re():
    from ameesh import avatar_connectors
    return avatar_connectors._TOOL_RE


class BuiltinServerTest(unittest.TestCase):
    """`mcp:ameesh-actions` on a card launches without a project entry."""

    def setUp(self):
        from tests.test_7630_avatar_tools import avatar, mesh
        from ameesh import canon
        tmp = self.enterContext(__import__('tempfile').TemporaryDirectory())
        self.root, self.out = os.path.join(tmp, 'avatar'), os.path.join(tmp, 'out')
        os.makedirs(self.root)
        os.makedirs(self.out)
        self.card = avatar(dict(tools=['Read', 'mcp:ameesh-actions',
                                       'mcp__ameesh-actions__typed_mail__send']))
        self.enterContext(mock.patch.object(canon, 'load_configured',
                                            side_effect=lambda cfg: [mesh(self.card, 'enforce')]))

    def prepare(self):
        from ameesh import avatar_tools
        return avatar_tools.prepare(None, dict(name='avatar', canon_governed=True,
                                               harness='claude', cwd=self.root),
                                    self.out, self.root)

    def written(self, name):
        with open(os.path.join(self.out, name), encoding='utf-8') as handle:
            return json.load(handle)

    def test_a_card_resolves_the_builtin_server_and_its_exact_tool(self):
        from ameesh import avatar_connectors, spawn
        applied = self.prepare()
        servers = self.written(spawn.MCP_FILE)['mcpServers']
        self.assertEqual(servers, {'ameesh-actions': {'type': 'stdio', 'command': 'ameesh',
                                                      'args': ['mcp', 'actions']}})
        self.assertEqual(applied.proof['mcp_tools'],
                         {'ameesh-actions': ['mcp__ameesh-actions__typed_mail__send']})
        settings = self.written(avatar_connectors.SETTINGS_FILE)
        self.assertIn({'serverName': 'ameesh-actions'}, settings['allowedMcpServers'])
        refuse = settings['hooks']['PreToolUse'][0]['matcher']
        import re
        self.assertIsNone(re.match(refuse, 'mcp__ameesh-actions__typed_mail__send'))
        self.assertIsNotNone(re.match(refuse, 'mcp__ameesh-actions__typed_mail__archive'))

    def test_a_project_definition_keeps_precedence(self):
        from ameesh import spawn
        with open(os.path.join(self.root, '.mcp.json'), 'w', encoding='utf-8') as handle:
            json.dump({'mcpServers': {'ameesh-actions': {'command': '/opt/ameesh/bin/ameesh',
                                                         'args': ['mcp', 'actions']}}}, handle)
        self.prepare()
        self.assertEqual(self.written(spawn.MCP_FILE)['mcpServers']['ameesh-actions']['command'],
                         '/opt/ameesh/bin/ameesh')


class GateBase(ActionsBase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, AMEESH_MODULES='bare'))
        self.outbox = os.path.join(self.tmp, 'outbox')
        self.journal = os.path.join(self.tmp, 'journal')
        self.enterContext(mock.patch.dict(os.environ, TYPED_ACTIONS_OUTBOX=self.outbox))
        self.enterContext(points())
        self.activate()
        self.gate = mcp_actions.Gate(self.db, 'demo', AGENT, policy=POLICY)

    def activate(self, **extra):
        raw = federation(projects={'demo': {'modules': {
            # `send` is raised to irreversible by the canon; `archive` is
            # declared by the module but has no canon class: not admitted.
            'typed-actions': {'action_classes': {'typed-mail': {'send': 'irreversible',
                                                                **extra}}},
            'bench-actions': {'action_classes': {'bench-journal': {'publish': 'reversible'}}},
        }}})
        ModuleStore(self.db).replace('', modules.declarations(raw, canon_with(federation_=raw)))

    def grant(self, connector, operations, action_class, max_amount=0):
        value = {'connector': connector, 'operations': operations, 'class': action_class,
                 'max_amount': max_amount, 'currency': 'EUR',
                 'until': int(time.time()) + 3600}
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict, grant = receipts.register_standing(
            self.db, receipt, POLICY, registered_by='porte',
            limits=standing_limits(connectors=(connector,), operations=tuple(operations)))
        self.assertTrue(verdict.ok, verdict.reason)
        return grant

    def call(self, name, arguments):
        return self.gate.call(name, arguments)


class DescribeTest(GateBase):
    def describe(self, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env()), contextlib.redirect_stdout(out):
            code = actions_cli.main(['action', 'describe', *argv])
        return code, out.getvalue()

    def test_only_operations_with_a_canon_class_are_described(self):
        rows = action_schemas.admitted(self.db, 'demo')
        self.assertEqual([(r['connector'], r['operation'], r['class'], r['schema'] is not None)
                          for r in rows],
                         [('bench-journal', 'publish', 'reversible', False),
                          ('typed-mail', 'send', 'irreversible', True)])
        self.assertEqual(action_schemas.admitted(self.db, 'other'), [])

    def test_describe_json_shows_canon_and_module_classes(self):
        code, out = self.describe('--project', 'demo', '--json')
        self.assertEqual(code, 0)
        document = json.loads(out)
        by_tool = {row['tool']: row for row in document['operations']}
        self.assertEqual(sorted(by_tool), ['bench_journal__publish', 'typed_mail__send'])
        send = by_tool['typed_mail__send']
        self.assertEqual((send['class'], send['module_class'], send['typed'], send['target']),
                         ('irreversible', 'reversible', True, 'mailbox:{to}'))
        self.assertEqual(send['args_schema']['required'], ['to', 'subject'])
        self.assertFalse(by_tool['bench_journal__publish']['typed'])

    def test_describe_filters_by_connector_and_operation(self):
        code, out = self.describe('typed-mail', 'send', '--project', 'demo')
        self.assertEqual(code, 0)
        self.assertIn('module class reversible, canon class irreversible applies', out)
        self.assertIn('target: mailbox:{to}', out)
        self.assertNotIn('bench-journal', out)
        code, _ = self.describe('typed-mail', 'archive', '--project', 'demo')
        self.assertEqual(code, 1)


class McpGateTest(GateBase):
    def test_tool_list_matches_admitted_operations(self):
        tools = {tool['name']: tool for tool in self.gate.tools()}
        self.assertEqual(sorted(tools), ['bench_journal__publish', 'typed_mail__send'])
        self.assertEqual(tools['typed_mail__send']['inputSchema'],
                         typed_module().ACTION_SCHEMAS['typed-mail']['send']['args'])
        self.assertIn('UNTYPED', tools['bench_journal__publish']['description'])
        self.assertEqual(tools['bench_journal__publish']['inputSchema'],
                         action_schemas.UNTYPED_INPUT)

    def test_invalid_args_are_refused_before_any_proposal(self):
        for name, arguments in (('typed_mail__send', dict(SEND, to='nobody')),
                                ('typed_mail__send', {'subject': 'x'}),
                                ('typed_mail__send', ['not', 'an', 'object']),
                                ('bench_journal__publish', {'args': {}})):
            with self.subTest(arguments=arguments):
                answer = self.call(name, arguments)
                self.assertEqual((answer['status'], answer['code']), ('refused', actions.INVALID))
        self.assertEqual(actions.list_actions(self.db), [])

    def test_operations_whose_flat_names_met_are_both_exposed(self):
        rows = [{'connector': c, 'operation': o, 'provider': 'p', 'class': 'reversible',
                 'schema': None, 'tool': action_schemas.tool_name(c, o)}
                for c, o in (('foo-bar', 'baz'), ('foo', 'bar-baz'), ('c' * 64, 'send'))]
        with mock.patch.object(action_schemas, 'admitted', return_value=rows):
            listed = [tool['name'] for tool in self.gate.tools()]
        self.assertEqual(len(listed), 3, listed)
        self.assertIn('foo_bar__baz', listed)
        self.assertIn('foo__bar_baz', listed)

    def test_a_costly_operation_carries_its_spend_through_the_gate(self):
        # review B ameesh-dev5 then ameesh-cx2: a costly tool exists and the
        # amount and currency reach the gate, which consumes the grant's cap
        self.activate(archive='costly')
        grant = self.grant('typed-mail', ['archive'], 'costly', max_amount=100)
        tool = {t['name']: t for t in self.gate.tools()}['typed_mail__archive']
        self.assertEqual(tool['inputSchema']['required'], ['args', 'amount', 'currency'])
        self.assertEqual(tool['inputSchema']['properties']['args'],
                         typed_module().ACTION_SCHEMAS['typed-mail']['archive']['args'])
        archive = [row for row in action_schemas.admitted(self.db, 'demo')
                   if row['operation'] == 'archive'][0]
        self.assertEqual(action_schemas.describe_row(archive)['tool'], 'typed_mail__archive')

        covered = self.call('typed_mail__archive',
                            {'args': {'message': 1}, 'amount': 60, 'currency': 'EUR'})
        self.assertEqual(covered['status'], 'confirmed', covered)
        action = actions.get(self.db, covered['action_id'])
        self.assertEqual((action['amount'], action['currency'], action['target'],
                          action['auth_grant_id']), (60, 'EUR', 'message:1', grant))
        self.assertEqual(self.grant_consumed(grant), 60)

        over = self.call('typed_mail__archive',
                         {'args': {'message': 2}, 'amount': 50, 'currency': 'EUR'})
        self.assertEqual(over['status'], 'needs_ok', over)
        self.assertEqual(actions.get(self.db, over['action_id'])['state'], 'proposed')
        other = self.call('typed_mail__archive',
                          {'args': {'message': 3}, 'amount': 10, 'currency': 'USD'})
        self.assertEqual(other['status'], 'needs_ok', other)
        self.assertEqual(self.grant_consumed(grant), 60)

    def test_a_costly_call_without_a_valid_spend_is_refused_before_recording(self):
        self.activate(archive='costly')
        self.grant('typed-mail', ['archive'], 'costly', max_amount=100)
        for arguments in ({'message': 1},
                          {'args': {'message': 1}},
                          {'args': {'message': 1}, 'amount': 0, 'currency': 'EUR'},
                          {'args': {'message': 1}, 'amount': 5, 'currency': 'eur'},
                          {'args': {'message': 1}, 'amount': True, 'currency': 'EUR'},
                          {'args': {'message': 0}, 'amount': 5, 'currency': 'EUR'}):
            with self.subTest(arguments=arguments):
                answer = self.call('typed_mail__archive', arguments)
                self.assertEqual((answer['status'], answer['code']),
                                 ('refused', actions.INVALID), answer)
        self.assertEqual(actions.list_actions(self.db), [])

    def test_a_spend_description_needs_the_canon_caps(self):
        self.activate()
        raw = federation(projects={'demo': {'modules': {
            'bench-actions': {'action_classes': {'bench-journal': {'publish': 'costly'}}}}}})
        ModuleStore(self.db).replace('', modules.declarations(raw, canon_with(federation_=raw)))
        answer = self.call('bench_journal__publish', {
            'target': 'journal', 'amount': 5, 'currency': 'EUR',
            'args': {'directory': self.journal,
                     'spend': {'recurrence': 'once', 'provider': 'x', 'purpose': 'y'}}})
        self.assertEqual((answer['status'], answer['code']), ('refused', receipts.CANON))
        self.assertEqual(actions.list_actions(self.db), [])

    def test_an_unserializable_answer_does_not_stop_the_server(self):
        broken = mock.Mock(tools=mock.Mock(return_value=[object()]))
        reader = io.StringIO(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
                             + '\n' + json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})
                             + '\n' + '[1]\n')
        writer = io.StringIO()
        mcp_actions.serve(broken, reader, writer)
        replies = [json.loads(line) for line in writer.getvalue().splitlines()]
        self.assertEqual(replies[0]['error']['code'], -32603)
        self.assertEqual(replies[1], {'jsonrpc': '2.0', 'id': 2, 'result': {}})
        self.assertEqual(replies[2]['error']['code'], -32600)

    def test_an_operation_without_canon_class_is_not_a_tool(self):
        answer = self.call('typed_mail__archive', {'message': 1})
        self.assertEqual((answer['status'], answer['code']), ('refused', 'unknown_tool'))
        self.assertEqual(actions.list_actions(self.db), [])

    def test_uncovered_call_needs_ok_and_stays_proposed(self):
        answer = self.call('typed_mail__send', dict(SEND))
        self.assertEqual(answer['status'], 'needs_ok')
        action = actions.get(self.db, answer['action_id'])
        self.assertEqual((action['state'], action['class'], action['target'], action['proposed_by']),
                         ('proposed', 'irreversible', 'mailbox:ops@example.org', AGENT))
        self.assertEqual(answer['summary'], actions.summary(action))
        self.assertFalse(os.path.exists(self.outbox))

    def test_covered_call_confirms_through_the_gate(self):
        grant = self.grant('typed-mail', ['send'], 'irreversible')
        answer = self.call('typed_mail__send', dict(SEND))
        self.assertEqual(answer['status'], 'confirmed', answer)
        action = actions.get(self.db, answer['action_id'])
        self.assertEqual((action['state'], action['auth_kind'], action['auth_grant_id']),
                         ('confirmed', 'standing', grant))
        written = json.loads((Path(self.outbox) / answer['action_id']).read_text())
        self.assertEqual(written['target'], 'mailbox:ops@example.org')

    def test_covered_call_reports_a_certain_failure(self):
        self.grant('typed-mail', ['send'], 'irreversible')
        answer = self.call('typed_mail__send', dict(SEND, subject='fail'))
        self.assertEqual(answer['status'], 'failed', answer)
        self.assertEqual(actions.get(self.db, answer['action_id'])['state'], 'failed')

    def test_untyped_operation_keeps_the_gate_and_reports_unknown(self):
        self.grant('bench-journal', ['publish'], 'reversible')
        answer = self.call('bench_journal__publish',
                           {'target': 'journal', 'args': {'directory': self.journal}})
        self.assertEqual(answer['status'], 'unknown', answer)
        self.assertEqual(actions.get(self.db, answer['action_id'])['state'], 'unknown')

    def test_stdio_round_trip(self):
        self.grant('typed-mail', ['send'], 'irreversible')
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
             'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                        'clientInfo': {'name': 'test', 'version': '0'}}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
             'params': {'name': 'typed_mail__send', 'arguments': dict(SEND)}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'typed_mail__send', 'arguments': {'to': 'x'}}},
            {'jsonrpc': '2.0', 'id': 5, 'method': 'resources/list'},
        ]
        reader = io.StringIO(''.join(json.dumps(r) + '\n' for r in requests) + 'not json\n')
        writer = io.StringIO()
        mcp_actions.serve(self.gate, reader, writer)
        replies = [json.loads(line) for line in writer.getvalue().splitlines()]
        self.assertEqual([reply.get('id') for reply in replies], [1, 2, 3, 4, 5, None])
        self.assertEqual(replies[0]['result']['serverInfo']['name'], 'ameesh-actions')
        self.assertEqual(len(replies[1]['result']['tools']), 2)
        self.assertFalse(replies[2]['result']['isError'])
        self.assertEqual(replies[2]['result']['structuredContent']['status'], 'confirmed')
        self.assertTrue(replies[3]['result']['isError'])
        self.assertEqual(replies[4]['error']['code'], -32601)
        self.assertEqual(replies[5]['error']['code'], -32700)


if __name__ == '__main__':
    unittest.main()
