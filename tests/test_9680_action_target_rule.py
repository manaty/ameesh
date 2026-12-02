# SPDX-License-Identifier: AGPL-3.0-only
"""#9680 (manaty/ameesh#6908): a computed target rule in `ACTION_SCHEMAS`
(recipients from `to` and `cc`, as the target's owner checks them), and schema
patterns whose `$` never accepts a trailing newline."""
import copy
import os
import re
import unittest
from unittest import mock

from ameesh import action_schemas, actions
from ameesh.modules import registry
from tests import test_9650_action_schemas as base
from tests.test_l98_modules_activation import FakeEntryPoint, external_points

RECIPIENTS = {'pattern': 'email:{recipients}',
              'join': {'recipients': {'args': ['to', 'cc'], 'separator': ',',
                                      'lowercase': True, 'unique': True, 'sort': True}}}


TYPED_MODULE = base.typed_module


def computed_module():
    module = TYPED_MODULE()
    module.ACTION_SCHEMAS['typed-mail']['send']['target'] = copy.deepcopy(RECIPIENTS)
    return module


def send_entry():
    return computed_module().ACTION_SCHEMAS['typed-mail']['send']


class ComputedTargetTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, AMEESH_MODULES='bare'))

    def test_recipients_are_lowercased_deduplicated_sorted_and_joined(self):
        args = {'to': 'Zed@Example.org', 'subject': 'hi',
                'cc': ['ops@example.org', 'zed@example.org', 'Alice@Example.org']}
        self.assertEqual(action_schemas.validate(send_entry(), args)[1],
                         'email:alice@example.org,ops@example.org,zed@example.org')
        self.assertEqual(action_schemas.validate(send_entry(), dict(base.SEND))[1],
                         'email:ops@example.org')

    def test_without_the_steps_the_order_and_case_are_kept(self):
        entry = send_entry()
        entry['target']['join']['recipients'] = {'args': ['to', 'cc'], 'separator': ';'}
        args = dict(base.SEND, to='B@x.org', cc=['a@x.org', 'B@x.org'])
        self.assertEqual(action_schemas.validate(entry, args)[1], 'email:B@x.org;a@x.org;B@x.org')

    def test_an_item_carrying_the_separator_is_refused(self):
        for args in (dict(base.SEND, cc=['a@x.org,b@x.org']), dict(base.SEND, cc=[''])):
            with self.subTest(args=args), self.assertRaises(action_schemas.InvalidArgs) as ctx:
                action_schemas.validate(send_entry(), args)
            self.assertIn('args.cc[0]', ctx.exception.errors[0])

    def test_the_separator_is_checked_after_lowercasing(self):
        # review B ameesh-cx2: "BaC" and ["B", "C"] both joined as "bac"
        entry = send_entry()
        entry['target']['join']['recipients'].update(args=['cc'], separator='a')
        self.assertEqual(action_schemas.validate(entry, dict(base.SEND, cc=['B', 'C']))[1],
                         'email:bac')
        with self.assertRaises(action_schemas.InvalidArgs) as ctx:
            action_schemas.validate(entry, dict(base.SEND, cc=['BaC']))
        self.assertIn('args.cc[0]', ctx.exception.errors[0])
        with self.assertRaises(action_schemas.InvalidArgs):
            action_schemas.validate(entry, dict(base.SEND, cc=['BAC']))

    def test_operations_without_a_rule_keep_the_literal_pattern(self):
        entry = base.typed_module().ACTION_SCHEMAS['typed-mail']['send']
        self.assertEqual(action_schemas.validate(entry, dict(base.SEND, cc=['b@x.org']))[1],
                         'mailbox:ops@example.org')
        self.assertEqual(action_schemas.target_text('mailbox:{to}'), 'mailbox:{to}')

    def test_the_rule_is_described(self):
        self.assertEqual(action_schemas.target_text(RECIPIENTS),
                         "email:{recipients}, computed: {recipients} = to + cc "
                         "(lowercase, unique, sort), joined by ','")

    def refused_with(self, target, reason):
        module = base.typed_module()
        module.ACTION_SCHEMAS['typed-mail']['send']['target'] = target
        with external_points(FakeEntryPoint(module, 'typed-actions')):
            found = registry.discover()
            self.assertIsNone(found.get('typed-actions'))
            self.assertIn(reason, found.refused[0]['error'])

    def test_a_malformed_rule_refuses_the_module(self):
        rule = RECIPIENTS['join']['recipients']
        cases = (
            ({'pattern': 'email:{recipients}'}, '{pattern, join}'),
            ({'pattern': 'email:{x}', 'join': {'recipients': rule}}, 'placeholder of the pattern'),
            ({'pattern': 'email:{to}', 'join': {'to': rule}}, 'not an argument name'),
            (dict(RECIPIENTS, join={'recipients': dict(rule, args=['subject', 'body', 'x'])}),
             "argument 'x'"),
            (dict(RECIPIENTS, join={'recipients': dict(rule, args=['to'] * 2)}), 'unique'),
            (dict(RECIPIENTS, join={'recipients': dict(rule, separator='')}), 'separator'),
            (dict(RECIPIENTS, join={'recipients': dict(rule, sort='yes')}), 'sort must be'),
            (dict(RECIPIENTS, join={'recipients': dict(rule, code='lambda')}), 'keys args'),
            (dict(RECIPIENTS, pattern='email:{recipients}/{body}'), 'placeholder {body}'),
        )
        for target, reason in cases:
            with self.subTest(reason=reason):
                self.refused_with(target, reason)

    def test_an_array_source_must_hold_strings(self):
        module = computed_module()
        module.ACTION_SCHEMAS['typed-mail']['send']['args']['properties']['cc']['items'] = {
            'type': 'integer'}
        with external_points(FakeEntryPoint(module, 'typed-actions')):
            self.assertIn("argument 'cc'", registry.discover().refused[0]['error'])


class PatternAnchorTest(unittest.TestCase):
    def test_a_trailing_newline_never_matches_the_end_anchor(self):
        send = base.typed_module().ACTION_SCHEMAS['typed-mail']['send']
        send['args']['properties']['to']['pattern'] = '^[a-z]+@[a-z.]+$'
        self.assertEqual(action_schemas.validate(send, dict(base.SEND))[1],
                         'mailbox:ops@example.org')
        with self.assertRaises(action_schemas.InvalidArgs) as ctx:
            action_schemas.validate(send, dict(base.SEND, to='ops@example.org\n'))
        self.assertIn('args.to: does not match', ctx.exception.errors[0])
        row = {'class': 'costly', 'schema': None}
        with self.assertRaises(action_schemas.InvalidArgs) as ctx:
            action_schemas.parse_input(row, {'target': 't', 'args': {}, 'amount': 1,
                                             'currency': 'EUR\n'})
        self.assertIn('input.currency: does not match', ctx.exception.errors[0])

    def test_only_an_unescaped_dollar_outside_a_class_is_rewritten(self):
        for pattern, value, matches in (
                ('^a$', 'a', True), ('^a$', 'a\n', False), ('a$|b', 'b\n', True),
                ('[$]', '$', True), ('[]$]x', '$x', True), ('[^]$]', '$', False),
                ('[\\]$]', '$', True), ('a\\$', 'a$', True), ('a\\\\$', 'a\\\n', False)):
            with self.subTest(pattern=pattern, value=value):
                self.assertIs(bool(action_schemas.compile_pattern(pattern).search(value)),
                              matches)

    def test_comments_and_verbose_mode_are_refused(self):
        # review B mty-amh-docs-01: a `[` in a comment hid the `$` from the scan
        for pattern in ('(?x) # [\n ^a$', '(?# [ )^a$', '(?ix)^a$', '(?x:a)$'):
            with self.subTest(pattern=pattern):
                with self.assertRaises(re.error):
                    action_schemas.compile_pattern(pattern)
                schema = {'type': 'object',
                          'properties': {'to': {'type': 'string', 'pattern': pattern}}}
                with self.assertRaisesRegex(action_schemas.SchemaError, 'invalid pattern'):
                    action_schemas.check_entry(
                        {'args': schema, 'target': 'x', 'class': 'reversible',
                         'description': 'd'}, 'm')
        self.assertTrue(action_schemas.compile_pattern('(?i)^A$').search('a'))
        self.assertTrue(action_schemas.compile_pattern('(?-x:a)$').search('a'))

    def test_a_dollar_the_scan_misses_refuses_the_pattern(self):
        with mock.patch.object(action_schemas, '_VERBOSE_FLAGS', re.compile('(?!)')):
            action_schemas.compile_pattern.cache_clear()
            try:
                with self.assertRaisesRegex(re.error, 'end-of-string rewrite'):
                    action_schemas.compile_pattern('(?x) # [\n ^a$')
            finally:
                action_schemas.compile_pattern.cache_clear()


class ComputedTargetGateTest(base.GateBase):
    def setUp(self):
        self.enterContext(mock.patch.object(base, 'typed_module', computed_module))
        super().setUp()

    def test_the_mcp_proposes_the_computed_target(self):
        answer = self.call('typed_mail__send', {'to': 'B@x.org', 'subject': 's',
                                                'cc': ['a@x.org', 'b@x.org']})
        self.assertEqual(answer['status'], 'needs_ok', answer)
        [action] = actions.list_actions(self.db)
        self.assertEqual(action['target'], 'email:a@x.org,b@x.org')
        tools = {tool['name']: tool for tool in self.gate.tools()}
        self.assertIn('{recipients} = to + cc', tools['typed_mail__send']['description'])


if __name__ == '__main__':
    unittest.main()
