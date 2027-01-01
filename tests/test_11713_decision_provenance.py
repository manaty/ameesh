# SPDX-License-Identifier: AGPL-3.0-only
"""Owner decision provenance is scoped to the signed commit and family."""
import copy
import unittest
from unittest.mock import patch

from ameesh import review_provenance as prov

SHA = "39fadf84bf5654a775fb1948e8163865dc454d37"
VIEW = {
    "id": 275305, "state": "answered", "owner": "human:smichea", "lot": 11679,
    "question": "Provenance du commit " + SHA,
    "options": [
        {"key": "a", "label": "Oui : le commit 39fadf84bf56 vient de ma session Codex sur pc-smichea, je le publie pour #11679 (provenance historique, harnais codex)"},
        {"key": "b", "label": "Non, ou je ne le reconnais pas"},
    ],
    "answer": {"by": "human:smichea", "option": None,
               "text": "a — réponse de l'owner, saisie par claude-apps-nexlink à sa demande, session 550168df",
               "signer": {"by": "owner"}, "proof": {"approval_id": 1761}},
}

class Ops:
    def __init__(self):
        self.approvals = self
        self.provenance = self
        self.rows = {}
    def get(self, key):
        if isinstance(key, int):
            return {"consumed_by": "decision:275305"}
        return self.rows.get(key)
    def revocation(self, subject):
        return None
    def add(self, subject, sha, actor, session, turn, harness, *, work_item_id):
        row = dict(subject=subject, sha=sha, actor=actor, session=session,
                   turn=turn, harness=harness, work_item_id=work_item_id, recorded=True)
        return self.rows.setdefault(subject, row)

class DecisionProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.ops = Ops()
        self.view = copy.deepcopy(VIEW)
        self.patches = [patch("ameesh.review_provenance.storage.of", return_value=self.ops),
                        patch("ameesh.decisions.get", side_effect=lambda *a: self.view),
                        patch("ameesh.decisions.verify_proof", return_value=(True, "valid")),
                        patch("ameesh.decisions.supersession_event", return_value=None),
                        patch("ameesh.review_provenance.resolve_commit", side_effect=lambda sha, **kw: sha),
                        patch("ameesh.review_lot.family_of", side_effect=lambda h, f: h if h == "codex" else "")]
        for p in self.patches: p.start(); self.addCleanup(p.stop)
    def record(self, **kw):
        args = dict(sha=SHA, harness="codex", host="pc-smichea", families={},
                    lot=11679, approval_id=1761)
        args.update(kw)
        return prov.record_decision_commit(None, **args)
    def test_exact_signed_decision_and_family(self):
        row = self.record()
        self.assertEqual((row["actor"], row["harness"], row["session"], row["turn"]),
                         ("human:smichea", "codex", "unbound", "decision:275305:1761"))
        self.assertEqual(prov.receipt_for_commit(None, SHA)["harness"], "codex")
    def test_ambiguous_answers(self):
        for value in ("ab", "a b", "non a", "", "b — a"):
            with self.subTest(value=value):
                self.view["answer"]["text"] = value
                self.assertNotEqual(prov.option_of_signed_answer(self.view), "a")
                with self.assertRaises(prov.ProvenanceError): self.record()
    def test_mismatch_and_invalid_proof(self):
        for args in ({"sha": "f" * 40}, {"harness": "claude"},
                     {"host": "other"}, {"lot": 2}, {"actor": "human:other"}):
            with self.subTest(args=args), self.assertRaises(prov.ProvenanceError): self.record(**args)
        with patch("ameesh.decisions.verify_proof", return_value=(False, "bad signature")):
            with self.assertRaises(prov.ProvenanceError): self.record()
    def test_choice_and_signed_scope(self):
        self.view["answer"]["text"] = "b"
        with self.assertRaises(prov.ProvenanceError): self.record()
        self.view = copy.deepcopy(VIEW)
        self.view["question"] += " " + "f" * 40
        with self.assertRaises(prov.ProvenanceError): self.record()

    def test_signed_replacement_refuses_old_authority_without_writing(self):
        replacement = {"id": 275999, "state": "answered", "needs_signature": True,
                       "supersedes": 275305, "supersedes_option": "a",
                       "options": [{"key": "a", "label": "Oui"}],
                       "answer": {"channel": "signed", "option": "a", "text": "a",
                                  "by": "human:smichea", "ts": 1000,
                                  "proof": {"approval_id": 2000}}}
        event = {"superseded_by": 275999, "person": "human:smichea",
                 "occurred_at": "1970-01-01T00:16:40+00:00",
                 "proof": replacement["answer"]["proof"]}
        self.view["superseded_by"] = 275999
        with patch("ameesh.decisions.supersession_event", return_value=event), \
             patch("ameesh.decisions.get", side_effect=lambda db, key: self.view if key == 275305 else replacement):
            with self.assertRaisesRegex(prov.ProvenanceError, "superseded by decision #275999"):
                self.record()
        self.assertEqual(self.ops.rows, {})

if __name__ == "__main__": unittest.main()
