"""An unbound session cannot attribute a correction to an agent."""
import unittest
from unittest import mock

from ameesh import identity, work


class CorrectorBindingTest(unittest.TestCase):
    def test_unbound_agent_refused(self):
        binding = identity.Binding(name=None, source="none", ok=True)
        with mock.patch.object(identity, "resolve_binding", return_value=binding), \
             mock.patch("ameesh.agent_names.resolve", side_effect=lambda name, **kw: name):
            with self.assertRaisesRegex(work.WorkError, "unbound session.*mesh-design.*mail bind"):
                work.corrector(None, None, "mesh-design")
            self.assertEqual(work.corrector(None, None, "human:smichea"), "human:smichea")
            with mock.patch.object(work, "known_human", return_value="human:smichea"):
                with self.assertRaises(work.WorkError):
                    work.corrector(None, None, "smichea")

    def test_bound_agent_accepted_only_as_itself(self):
        binding = identity.Binding(name="mesh-design", source="session", ok=True)
        with mock.patch.object(identity, "resolve_binding", return_value=binding), \
             mock.patch("ameesh.agent_names.resolve", side_effect=lambda name, **kw: name), \
             mock.patch("ameesh.assignments.is_orchestrator", return_value=True):
            self.assertEqual(work.corrector(None, None), "mesh-design")
            with self.assertRaises(work.WorkError):
                work.corrector(None, None, "human:smichea")
