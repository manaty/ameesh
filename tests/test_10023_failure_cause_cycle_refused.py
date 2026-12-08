# SPDX-License-Identifier: AGPL-3.0-only
"""#10023: failure_cause keeps the fixed reason of a ci_transition_cycle refusal."""
import ast
import unittest
from pathlib import Path

from ameesh import ci_transition_cycle, vm_adapter


class FailureCauseCycleRefused(unittest.TestCase):
    def test_cycle_refusal_keeps_its_reason(self):
        error = ci_transition_cycle.Refused('CI busy after drain')
        self.assertEqual(vm_adapter.failure_cause(error), 'CI busy after drain')

    def test_other_runtime_error_keeps_type_name(self):
        self.assertEqual(vm_adapter.failure_cause(RuntimeError('token=secret')), 'RuntimeError')
        error = ci_transition_cycle.RecoveryPending('/path/secret')
        self.assertEqual(vm_adapter.failure_cause(error), 'RecoveryPending')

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
