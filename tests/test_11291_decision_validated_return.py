# SPDX-License-Identifier: AGPL-3.0-only
"""#11291 — une décision répondue en transaction rend le lot `validated` avec
la cible de revue fraîche.

Constat (auditeur, 28/12) : lot #10999 validé par trois verdicts ok reportés
sur la tête gelée, `develop` avancé depuis le dernier fetch du clone qui
répond ; la réponse signée à la décision clôt en transaction puis tente le
retour en `validated`. `work.move` ne fetche jamais dans une transaction
(#7677) : la porte relit l'`origin/develop` local périmé, classe le diff
`deploy/` sensible, refuse le quorum et le lot reste en `waiting_human` sans
question ouverte. Hors transaction, `ameesh work move 10999 validated`
réussissait avec les mêmes avis.

Témoins :
(1) réponse en transaction sur clone périmé : le lot revient en `validated`
    (la cible a été rafraîchie hors transaction) ;
(2) le retrait suit le même chemin ;
(3) porte réellement fermée sur la cible fraîche : le lot revient en `qa`,
    jamais en `waiting_human` sans question.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import canon, decisions, lot_class, merge_queue, registry, storage, work

from .support import PgTestCase

NOTE = "src/ameesh/example.py"
CRITICAL = "deploy/serveur/install.sh"


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(cwd, path, text, message):
    full = os.path.join(cwd, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as handle:
        handle.write(text)
    _git(cwd, "add", path)
    _git(cwd, "commit", "-q", "-m", message)
    return _git(cwd, "rev-parse", "HEAD")


class ReturnValidatedFreshTargetTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("orch", "dev1"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET responsible = 'human:alice' WHERE name = 'orch'")
        self._git_fixture()
        self.lot = work.add(self.db, title="Retour validated", app="demo",
                            assignee="dev1", actor="orch")["id"]
        work.move(self.db, self.lot, "build", actor="dev1")
        work.move(self.db, self.lot, "qa", actor="dev1")
        self.db.execute(
            "UPDATE work_items SET branch = %s, branch_target = 'develop' WHERE id = %s",
            ("lot/11291-return", self.lot))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, verdict, note)"
            " VALUES (%s, 'frozen', %s, 'dev1', NULL, ''),"
            "        (%s, 'verdict', %s, 'reader', 'ok', '')",
            (self.lot, self.head, self.lot, self.head))
        # Le lot est validé avant que la cible n'ait été récupérée par ce clone
        # (état d'un clone d'hôte en retard au moment de la réponse).
        with mock.patch.object(merge_queue, "review_gate_for_item",
                               return_value={"ok": True}):
            work.move(self.db, self.lot, "validated", actor="dev1")
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")

    def _git_fixture(self):
        self.tmpgit = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmpgit.cleanup)
        root = self.tmpgit.name
        self.remote = os.path.join(root, "remote.git")
        _git(root, "init", "-q", "--bare", "-b", "develop", self.remote)
        author = os.path.join(root, "author")
        _git(root, "clone", "-q", self.remote, author)
        _git(author, "checkout", "-q", "-b", "develop")
        self.old = _commit(author, "README.md", "a\n", "old develop")
        _git(author, "push", "-q", "origin", "develop")
        self.stale = os.path.join(root, "stale")
        _git(root, "clone", "-q", self.remote, self.stale)
        # La cible avance d'un chemin critique ; la branche du lot part de la
        # cible fraîche (elle porte ce commit comme ancêtre) et n'ajoute qu'un
        # fichier léger. Le clone de réponse reste à l'ancienne cible.
        self.fresh = _commit(author, CRITICAL, "x\n", "deploy merged")
        _git(author, "push", "-q", "origin", "develop")
        _git(author, "checkout", "-q", "-b", "lot/11291-return")
        self.head = _commit(author, NOTE, "note\n", "lot change")
        _git(author, "push", "-q", "origin", "lot/11291-return")
        _git(self.stale, "fetch", "-q", "origin",
             "+refs/heads/lot/11291-return:refs/remotes/origin/lot/11291-return")
        self.assertEqual(_git(self.stale, "rev-parse", "origin/develop"), self.old)

    def _ask(self):
        view = decisions.ask(
            self.cfg, self.db, requester="orch",
            question="Fusionner la branche avant la démo ?",
            options=["a=oui, fusionner", "b=non, attendre"], lot=str(self.lot))
        self.assertEqual(view["previous_state"], "validated")
        self.assertEqual(work.get(self.db, self.lot)["state"], "waiting_human")
        return view

    def _gate_context(self, gate_ok_on_fresh=True):
        seen = {}

        def of_lot(db, lot, **kw):
            paths = canon.git_range_paths(kw["repo"], kw["base_sha"], kw["head"])
            seen["base_sha"] = kw["base_sha"]
            seen["paths"] = paths
            klass = "sensitive" if CRITICAL in paths else "light"
            if not gate_ok_on_fresh:
                klass = "sensitive"
            return {"class": klass,
                    "files": [{"path": p, "class": klass} for p in paths],
                    "repo": kw["repo"], "frozen_sha": kw["head"], "doubt": False}

        def review_gate(db, marks, frozen, **kw):
            if kw["klass"]["class"] == "light":
                return {"ok": True}
            return {"ok": False,
                    "why": "class: sensitive: 2 verdicts required"}

        stack = [
            mock.patch.object(lot_class, "repo_for_freeze",
                              return_value=(self.stale, self.head)),
            mock.patch.object(lot_class, "default_base", return_value="develop"),
            mock.patch.object(lot_class, "of_lot", side_effect=of_lot),
            mock.patch.object(merge_queue, "review_gate", side_effect=review_gate),
        ]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)
        return seen

    def test_answer_returns_to_validated_with_a_fresh_target(self):
        view = self._ask()
        seen = self._gate_context()
        # Sans requête de rafraîchissement, le clone périmé lit l'ancienne
        # cible : le diff porte le chemin critique et la porte refuse.
        stale_gate = merge_queue.review_gate_for_item(
            self.db, self.cfg, work.get(self.db, self.lot),
            work.milestones(self.db, self.lot))
        self.assertFalse(stale_gate.get("ok"))
        self.assertEqual(seen["base_sha"], self.old)
        self.assertIn(CRITICAL, seen["paths"])
        out = decisions.answer(self.cfg, self.db, view["id"], "a",
                               human="human:alice", channel="cli")
        self.assertEqual(out["lot"], {"lot": self.lot, "state": "validated",
                                      "moved": True, "others": 0})
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(_git(self.stale, "rev-parse", "origin/develop"), self.fresh)
        self.assertEqual(decisions.pending(self.db), [])

    def test_signed_answer_returns_to_validated_with_a_fresh_target(self):
        from ameesh import authority, signing
        registry.upsert(self.db, "alice", harness="other", host=self.cfg.host)
        private, public, _fp = signing.write_keypair(
            os.path.join(self.tmp, "cles-alice"), "alice")
        authority.register_key(self.db, "alice", signing.read_public(public), role="owner")
        view = decisions.ask(
            self.cfg, self.db, requester="orch",
            question="Fusionner la branche avant la démo ?",
            options=["a=oui, fusionner", "b=non, attendre"], lot=str(self.lot),
            needs_signature=True)
        self.assertEqual(view["previous_state"], "validated")
        self._gate_context()
        out = decisions.answer(self.cfg, self.db, view["id"], "a",
                               human="human:alice", channel="cli", key_path=private)
        self.assertEqual(out["decision"]["answer"]["channel"], "signed")
        self.assertEqual(out["lot"], {"lot": self.lot, "state": "validated",
                                      "moved": True, "others": 0})
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")

    def test_withdraw_returns_to_validated_with_a_fresh_target(self):
        view = self._ask()
        self._gate_context()
        out = decisions.withdraw(self.cfg, self.db, view["id"], requester="orch")
        self.assertEqual(out["lot"], {"lot": self.lot, "state": "validated",
                                      "moved": True, "others": 0})
        self.assertEqual(work.get(self.db, self.lot)["state"], "validated")
        self.assertEqual(_git(self.stale, "rev-parse", "origin/develop"), self.fresh)

    def test_closed_gate_returns_to_qa_instead_of_waiting_without_question(self):
        view = self._ask()
        self._gate_context(gate_ok_on_fresh=False)
        out = decisions.answer(self.cfg, self.db, view["id"], "a",
                               human="human:alice", channel="cli")
        self.assertEqual(out["lot"], {"lot": self.lot, "state": "qa",
                                      "moved": True, "others": 0})
        self.assertEqual(work.get(self.db, self.lot)["state"], "qa")
        notes = [event["note"] for event in work.events(self.db, self.lot)]
        self.assertTrue(any("returns to qa" in note and "review gate" in note
                            for note in notes), notes)
        self.assertEqual(decisions.pending(self.db), [])


if __name__ == "__main__":
    unittest.main()
