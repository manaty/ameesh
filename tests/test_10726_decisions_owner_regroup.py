# SPDX-License-Identifier: AGPL-3.0-only
"""#10726 : la file des décisions owner est triée par lots et jalons bloqués,
la présence de l'owner la présente groupée et triée, et le demandeur sait à
la création qu'une demande hors présence attend la prochaine séance."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from ameesh import decisions, owner_presence, registry, storage, work, work_dependencies

from .support import PgTestCase

ALICE = "human:alice"
_IDENTITY = ("AGENT_MAIL_NAME", "AMEESH_RUNNER_ID", "AGENT_MESH_RUNNER_ID",
             "AMEESH_LEASE_EPOCH", "AGENT_MESH_LEASE_EPOCH", "AMEESH_CHAT", "AMEESH_CHAT_PID")


class _Base(PgTestCase):
    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k not in _IDENTITY}
        env["USER"] = "alice"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        registry.upsert(self.db, "orch", harness="claude", host=self.cfg.host)
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'orch'",
                        (ALICE,))

    def lot(self, title):
        return work.add(self.db, title=title, assignee="orch")

    def ask(self, lot, question):
        return decisions.ask(self.cfg, self.db, requester="orch", lot=str(lot["id"]),
                             question=question)

    def mesh_env(self, **extra):
        extra.setdefault("USER", "alice")
        return self.env(**extra)


class ImpactTest(_Base):
    def test_queue_sorted_by_blocked_lots_then_milestones_then_age(self):
        a, b, c = self.lot("A"), self.lot("B"), self.lot("C")
        work_dependencies.add(self.db, b["id"], a["id"], actor="orch")
        work_dependencies.add(self.db, c["id"], b["id"], actor="orch")
        milestone_lot, frozen = self.lot("with milestone"), self.lot("frozen")
        storage.of(self.db).packages.upsert(
            {"id": "MS1", "kind": "milestone", "title": "jalon",
             "canon_ref": "plan/ms1.md"})
        self.db.execute("UPDATE work_items SET package_id = 'MS1' WHERE id = %s",
                        (milestone_lot["id"],))
        first = self.ask(milestone_lot, "Jalon bloqué ?")
        second = self.ask(a, "Chaîne de trois lots ?")
        third = self.ask(frozen, "Un seul lot ?")
        # la lecture brute reste la plus ancienne d'abord
        self.assertEqual([v["id"] for v in decisions.pending(self.db)],
                         [first["id"], second["id"], third["id"]])
        queue = decisions.queue(self.db)
        ordered = queue["pending"]
        self.assertEqual([v["id"] for v in ordered],
                         [second["id"], first["id"], third["id"]])
        self.assertEqual([v["impact"] for v in ordered],
                         [{"lots": 3, "milestones": 0},
                          {"lots": 1, "milestones": 1},
                          {"lots": 1, "milestones": 0}])
        text = "\n".join(decisions.format_view(ordered[0]))
        self.assertIn("impact: 3 open lot(s), 0 milestone(s) blocked", text)

    def test_creation_tells_the_requester_about_the_next_presence_session(self):
        lot = self.lot("RT-9")
        proc = self.mesh("decide", "ask", "--lot", str(lot["id"]), "--question",
                         "Fusionner ?", "--option", "a=oui",
                         env=self.mesh_env(AGENT_MAIL_NAME="orch"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("grouped for the owner's next presence session", proc.stdout)

    def test_cli_queue_shows_most_blocking_first_with_counts(self):
        blocker, dependent = self.lot("bloque"), self.lot("dépend")
        work_dependencies.add(self.db, dependent["id"], blocker["id"], actor="orch")
        first = self.ask(dependent, "Un lot ?")
        second = self.ask(blocker, "Deux lots ?")
        proc = self.mesh("decisions", "--json", env=self.mesh_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        queue = json.loads(proc.stdout)
        self.assertEqual([r["id"] for r in queue["requests"]],
                         [second["id"], first["id"]])
        self.assertEqual([r["impact"]["lots"] for r in queue["requests"]], [2, 1])
        text = self.mesh("decisions", env=self.mesh_env()).stdout
        self.assertIn("requests from agents (most blocking first):", text)
        self.assertIn("impact: 2 open lot(s), 0 milestone(s) blocked", text)


class PresenceTest(_Base):
    def test_presence_gestures_rank_and_list_all_pending_decisions(self):
        blocker, dependent = self.lot("bloque"), self.lot("dépend")
        work_dependencies.add(self.db, dependent["id"], blocker["id"], actor="orch")
        first = self.ask(dependent, "Un lot ?")
        second = self.ask(blocker, "Deux lots ?")
        gestures = owner_presence.pending_gestures(self.cfg, self.db, ALICE)
        self.assertEqual([v["id"] for v in gestures["decisions"]],
                         [second["id"], first["id"]])
        self.assertEqual(gestures["decisions"][0]["impact"],
                         {"lots": 2, "milestones": 0})
        lines = []
        for index in range(10):
            lines.append({"id": 100 + index, "lot": index + 1,
                          "question": "Question %d ?" % index,
                          "needs_signature": False, "urgent": False, "overdue": False,
                          "impact": {"lots": 10 - index, "milestones": 0}})
        where = owner_presence.Station(human=ALICE, account="alice@pc-alice")
        text = owner_presence.body(where, source="note", lot=None, accord=False,
                                   gestures={"decisions": lines, "logins": [],
                                             "sessions": []},
                                   accord_ids=[], now=1_800_000_000.0)
        for index in range(10):
            self.assertIn("décision #%d" % (100 + index), text)
        self.assertIn("bloque 10 lot(s)", text)
        self.assertLess(text.index("décision #100"), text.index("décision #109"))


if __name__ == "__main__":
    unittest.main()
