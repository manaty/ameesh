"""Owner decision #272525: bureau signs only declared routine decisions."""
import unittest
from unittest import mock

from ameesh import decisions, identity, programme


class BureauDelegationTest(unittest.TestCase):
    def setUp(self):
        self.signer = {"by": "bureau", "agent": "bureau", "delegation": "§10", "decision": 272525}
        self.text = "a — saisi par le bureau, délégation §10"
        self.view = {"id": 1, "category": "courante", "question": "Choix courant", "options": [], "created_ts": 1}

    def test_explicit_category_and_reserved_categories(self):
        decisions.check_bureau_delegation(self.view, self.signer, self.text, "key")
        for category in (None, "prod", "depense", "publication", "donnees", "securite", "vie-privee", "unknown"):
            with self.subTest(category=category), self.assertRaises(decisions.DecisionError):
                decisions.check_bureau_delegation(dict(self.view, category=category), self.signer, self.text, "key")
        for declaration in ("prod-go/1", "prod-op/1", "programme/1"):
            with self.subTest(declaration=declaration), self.assertRaises(decisions.DecisionError):
                decisions.check_bureau_delegation(dict(self.view, question=declaration), self.signer, self.text, "key")
        with self.assertRaises(decisions.DecisionError):
            decisions.check_bureau_delegation(self.view, self.signer, "a", "key")

    def test_only_bound_bureau(self):
        for name in ("other-agent", ""):
            with self.subTest(name=name), mock.patch.object(identity, "require_bound", return_value=identity.Binding(name=name, source="runner", ok=True)):
                with self.assertRaises(decisions.DecisionError):
                    decisions.bureau_answerer(None, None)
        with mock.patch.object(identity, "require_bound", return_value=identity.Binding(name="bureau", source="runner", ok=True)), mock.patch.object(decisions, "avatar_human", return_value="human:owner"):
            who, signer = decisions.bureau_answerer(None, None)
            self.assertEqual(who.human, "human:owner")
            self.assertEqual(signer, self.signer)

    def test_self_declared_bureau_is_not_bound(self):
        binding = identity.Binding(name="bureau", source="explicit", ok=True)
        with mock.patch.object(identity, "resolve_binding", return_value=binding):
            with self.assertRaises(decisions.DecisionError):
                decisions.bureau_answerer(None, None)

    def test_category_and_signer_are_in_signed_document(self):
        a = decisions.answer_digest(self.view, self.text, "a", "human:owner", self.signer)
        self.assertNotEqual(a, decisions.answer_digest(dict(self.view, category="prod"), self.text, "a", "human:owner", self.signer))
        self.assertNotEqual(a, decisions.answer_digest(self.view, self.text, "a", "human:owner", None))
        self.assertEqual(programme.check_category("courante"), "courante")

from .test_l124_decisions import ALICE, _Base
from ameesh import authority, signing
import os


class BureauSignedIntegrationTest(_Base):
    def setUp(self):
        super().setUp()
        self.private, public, _ = signing.write_keypair(os.path.join(self.tmp, "keys"), "alice")
        authority.register_human_key(self.db, ALICE, signing.read_public(public), role="owner")

    def test_routine_decision_is_signed_and_tamper_evident(self):
        view = self.ask(category="courante", needs_signature=True)
        signer = {"by": "bureau", "agent": "bureau", "delegation": "§10", "decision": 272525}
        who = decisions.Answerer("human:alice", "cli")
        with mock.patch.object(decisions, "bureau_answerer", return_value=(who, signer)):
            result = self.answer(view["id"], "a — saisi par le bureau, délégation §10", key_path=self.private, signer=signer)
        signed = result["decision"]
        self.assertEqual(signed["answer"]["signer"], signer)
        self.assertTrue(decisions.verify_proof(self.db, signed)[0])
        self.assertFalse(decisions.verify_proof(self.db, dict(signed, category="prod"))[0])
