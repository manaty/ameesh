# SPDX-License-Identifier: AGPL-3.0-only
"""#10321 : `ameesh decide ask --question -` lit la question sur l'entrée
standard (même convention que `work add --body -`) ; une question réduite à
« - » ou vide est refusée à la demande, et une décision sans question n'est
pas signable."""
from __future__ import annotations

import json
import os
import subprocess
import sys

from ameesh import authority, decisions, registry, signing

from .support import scaled
from .test_l124_decisions import ALICE, _Base


class QuestionStdinTest(_Base):
    def owner_key(self, name="alice"):
        registry.upsert(self.db, name, harness="other", host=self.cfg.host)
        private, public, _fp = signing.write_keypair(os.path.join(self.tmp, "cles-" + name),
                                                     name)
        authority.register_key(self.db, name, signing.read_public(public), role="owner")
        return private

    def ask_cli(self, stdin: str, *extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "ameesh.main", "decide", "ask", "--lot", "RT-9",
             "--option", "a=oui", "--option", "b=non", *extra],
            input=stdin, capture_output=True, text=True, timeout=scaled(60.0),
            env=self.mesh_env(AGENT_MAIL_NAME="orch"), cwd=self.tmp)

    def test_question_lue_sur_l_entree_standard(self):
        proc = self.ask_cli("  Fusionner la branche avant la démo ?\n", "--question", "-",
                            "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        view = json.loads(proc.stdout)
        self.assertEqual(view["question"], "Fusionner la branche avant la démo ?")
        self.assertEqual(decisions.get(self.db, view["id"])["question"],
                         "Fusionner la branche avant la démo ?")

    def test_entree_standard_vide_ou_marqueur_refusee(self):
        for stdin in ("", "  \n", "-\n"):
            proc = self.ask_cli(stdin, "--question", "-")
            self.assertNotEqual(proc.returncode, 0, stdin)
            self.assertIn("standard input", proc.stderr)
        self.assertEqual(decisions.pending(self.db, human=ALICE), [])

    def test_question_litterale_tiret_refusee(self):
        for question in ("-", " - ", ""):
            with self.assertRaises(decisions.DecisionError) as ctx:
                self.ask(question=question)
            self.assertIn("question", str(ctx.exception))
        self.assertEqual(decisions.pending(self.db, human=ALICE), [])

    def test_decision_sans_question_non_signable(self):
        view = self.ask(needs_signature=True)
        # une décision d'avant le refus, à question « - »
        with mock_question(self, view["id"], "-"):
            key = self.owner_key()
            with self.assertRaises(decisions.DecisionError) as ctx:
                self.answer(view["id"], "a", key_path=key)
            self.assertIn("cannot be signed", str(ctx.exception))
            self.assertEqual(decisions.get(self.db, view["id"])["state"], "pending")


class mock_question:
    """Réécrit la question gardée d'une demande (décision historique)."""

    def __init__(self, test, decision_id, question):
        self.test, self.id, self.question = test, decision_id, question

    def __enter__(self):
        from unittest import mock
        real = decisions.get

        def get(db, decision_id, *a, **kw):
            view = real(db, decision_id, *a, **kw)
            if view is not None and view["id"] == self.id:
                view = dict(view, question=self.question)
            return view
        self.patcher = mock.patch.object(decisions, "get", get)
        self.patcher.start()
        return self

    def __exit__(self, *exc):
        self.patcher.stop()
