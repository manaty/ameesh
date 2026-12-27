# SPDX-License-Identifier: AGPL-3.0-only
"""#10023: failure_cause keeps the fixed reason of a ci_transition_cycle refusal."""
import ast
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock
from pathlib import Path

from ameesh import ci_transition_cycle, db, vm_adapter


class FailureCauseCycleRefused(unittest.TestCase):
    def test_cycle_refusal_keeps_its_reason(self):
        error = ci_transition_cycle.Refused('CI busy after drain')
        self.assertEqual(vm_adapter.failure_cause(error), 'CI busy after drain')

    def test_other_runtime_error_keeps_type_name(self):
        self.assertEqual(vm_adapter.failure_cause(RuntimeError('token=secret')), 'RuntimeError')
        error = ci_transition_cycle.RecoveryPending('/path/secret')
        self.assertEqual(vm_adapter.failure_cause(error), 'RecoveryPending')

    def test_database_sqlstate_is_safe_and_diagnostic(self):
        error = db.DbError('secret in database error', sqlstate='57014')
        self.assertEqual(vm_adapter.failure_cause(error), 'DbError (SQLSTATE 57014)')
        for state in (None, 'secret', '42\n01', 'ABCDEsecret', 12345):
            with self.subTest(state=state):
                self.assertEqual(vm_adapter.failure_cause(
                    db.DbError('secret', sqlstate=state)), 'DbError')

    def test_permission_diagnostic_is_bounded_to_recognised_primary(self):
        for message, detail in (
                ('permission denied for table vm_adapter_requests', 'denied table vm_adapter_requests'),
                ('permission denied for schema "Mixed Name"', 'denied schema "Mixed Name"'),
                ('psql: ERROR:  42501: permission denied for sequence seq', 'denied sequence seq'),
                ('permission denied for table foo secret=123', 'message non reconnu'),
                ('application secret', 'message non reconnu')):
            with self.subTest(message=message):
                error = db.DbError(message, sqlstate='42501')
                self.assertEqual(vm_adapter.failure_cause(error, 'executor'),
                                 'DbError (SQLSTATE 42501) (' + detail + ') (role executor)')

    def test_hook_reports_role_from_failing_transaction(self):
        connection = mock.MagicMock()
        tx = connection.transaction.return_value.__enter__.return_value
        tx.query.return_value = [{'role': 'executor'}]
        output = StringIO()
        error = db.DbError('permission denied for table missing_grant', sqlstate='42501')
        with mock.patch.object(vm_adapter.config, 'load'), \
                mock.patch.object(vm_adapter.db_mod, 'connect', return_value=connection), \
                mock.patch.object(vm_adapter.Queue, 'lock', side_effect=error), \
                redirect_stdout(output):
            self.assertEqual(vm_adapter.main(['request', 'busy', 'host']), 1)
        tx.query.assert_called_once_with('SELECT current_user AS role')
        self.assertIn('(denied table missing_grant) (role executor)', output.getvalue())

    def test_cycle_refusals_are_fixed_literals(self):
        source = Path(ci_transition_cycle.__file__).read_text()
        raised = [node for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == 'Refused']
        self.assertTrue(raised)
        for call in raised:
            self.assertEqual(len(call.args), 1, ast.dump(call))
            self.assertFalse(call.keywords, ast.dump(call))
            self.assertIsInstance(call.args[0], ast.Constant, ast.dump(call))
            self.assertIsInstance(call.args[0].value, str, ast.dump(call))


if __name__ == '__main__':
    unittest.main()
