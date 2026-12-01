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

    def test_tool_names(self):
        self.assertEqual(action_schemas.tool_name('example-mail', 'send'), 'example_mail_send')
        self.assertEqual(action_schemas.tool_name('example-documents', 'doc:create'),
                         'example_documents_doc_create')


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

    def activate(self):
        raw = federation(projects={'demo': {'modules': {
            # `send` is raised to irreversible by the canon; `archive` is
            # declared by the module but has no canon class: not admitted.
            'typed-actions': {'action_classes': {'typed-mail': {'send': 'irreversible'}}},
            'bench-actions': {'action_classes': {'bench-journal': {'publish': 'reversible'}}},
        }}})
        ModuleStore(self.db).replace('', modules.declarations(raw, canon_with(federation_=raw)))

    def grant(self, connector, operations, action_class):
        value = {'connector': connector, 'operations': operations, 'class': action_class,
                 'max_amount': 0, 'currency': 'EUR', 'until': int(time.time()) + 3600}
        receipt = self.alice.receipt(make_request(ALICE, standing=value))
        verdict, grant = receipts.register_standing(
            self.db, receipt, POLICY, registered_by='porte',
            limits=standing_limits(connectors=(connector,)))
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
        self.assertEqual(sorted(by_tool), ['bench_journal_publish', 'typed_mail_send'])
        send = by_tool['typed_mail_send']
        self.assertEqual((send['class'], send['module_class'], send['typed'], send['target']),
                         ('irreversible', 'reversible', True, 'mailbox:{to}'))
        self.assertEqual(send['args_schema']['required'], ['to', 'subject'])
        self.assertFalse(by_tool['bench_journal_publish']['typed'])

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
        self.assertEqual(sorted(tools), ['bench_journal_publish', 'typed_mail_send'])
        self.assertEqual(tools['typed_mail_send']['inputSchema'],
                         typed_module().ACTION_SCHEMAS['typed-mail']['send']['args'])
        self.assertIn('UNTYPED', tools['bench_journal_publish']['description'])
        self.assertEqual(tools['bench_journal_publish']['inputSchema'],
                         action_schemas.UNTYPED_INPUT)

    def test_invalid_args_are_refused_before_any_proposal(self):
        for name, arguments in (('typed_mail_send', dict(SEND, to='nobody')),
                                ('typed_mail_send', {'subject': 'x'}),
                                ('typed_mail_send', ['not', 'an', 'object']),
                                ('bench_journal_publish', {'args': {}})):
            with self.subTest(arguments=arguments):
                answer = self.call(name, arguments)
                self.assertEqual((answer['status'], answer['code']), ('refused', actions.INVALID))
        self.assertEqual(actions.list_actions(self.db), [])

    def test_an_operation_without_canon_class_is_not_a_tool(self):
        answer = self.call('typed_mail_archive', {'message': 1})
        self.assertEqual((answer['status'], answer['code']), ('refused', 'unknown_tool'))
        self.assertEqual(actions.list_actions(self.db), [])

    def test_uncovered_call_needs_ok_and_stays_proposed(self):
        answer = self.call('typed_mail_send', dict(SEND))
        self.assertEqual(answer['status'], 'needs_ok')
        action = actions.get(self.db, answer['action_id'])
        self.assertEqual((action['state'], action['class'], action['target'], action['proposed_by']),
                         ('proposed', 'irreversible', 'mailbox:ops@example.org', AGENT))
        self.assertEqual(answer['summary'], actions.summary(action))
        self.assertFalse(os.path.exists(self.outbox))

    def test_covered_call_confirms_through_the_gate(self):
        grant = self.grant('typed-mail', ['send'], 'irreversible')
        answer = self.call('typed_mail_send', dict(SEND))
        self.assertEqual(answer['status'], 'confirmed', answer)
        action = actions.get(self.db, answer['action_id'])
        self.assertEqual((action['state'], action['auth_kind'], action['auth_grant_id']),
                         ('confirmed', 'standing', grant))
        written = json.loads((Path(self.outbox) / answer['action_id']).read_text())
        self.assertEqual(written['target'], 'mailbox:ops@example.org')

    def test_covered_call_reports_a_certain_failure(self):
        self.grant('typed-mail', ['send'], 'irreversible')
        answer = self.call('typed_mail_send', dict(SEND, subject='fail'))
        self.assertEqual(answer['status'], 'failed', answer)
        self.assertEqual(actions.get(self.db, answer['action_id'])['state'], 'failed')

    def test_untyped_operation_keeps_the_gate_and_reports_unknown(self):
        self.grant('bench-journal', ['publish'], 'reversible')
        answer = self.call('bench_journal_publish',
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
             'params': {'name': 'typed_mail_send', 'arguments': dict(SEND)}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'typed_mail_send', 'arguments': {'to': 'x'}}},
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
