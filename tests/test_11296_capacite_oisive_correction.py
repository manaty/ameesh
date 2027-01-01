# SPDX-License-Identifier: AGPL-3.0-only
"""#11296 — capacité oisive et forfait sous-utilisé (tâche retirée en #11707).

Constat du 28/12 : claude/primaire à 27 % de sa fenêtre 7 j, quatre agents
d'exécution sans lot démarrable, et la feuille de route d'ameesh déclarée
épuisée (#10810) alors que dix lots d'intake attendaient le bureau. ameesh
le détectait (`plan_underused`, `idle_capacity`, `roadmap_exhausted`) sans
rien corriger.

Témoins depuis #11707 (canon §4) : ni tâche bornée au pilote ni refus de la
note d'épuisement ; l'alerte `roadmap_exhausted` part et nomme les lots
réservés ; un projet dont les lots d'intake ont tous un preneur la garde.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import file_decoupage as fd, mechanics, registry, work

from .support import PgTestCase, legacy_split

SETTINGS = mechanics.QueueFill(repos_part=0.20, repos_s=1800)


def agent(name, *, idle=True, project="ameesh", **extra):
    row = {"name": name, "mode": "execute", "status": "idle", "lease_live": True,
           "lease_owner": "runner:h1", "unread": 0, "assigned_lot_id": None,
           "active_lots": 0, "actionable_lots": 0 if idle else 1,
           "projects": [project], "responsible": "human:alice"}
    row.update(extra)
    return row


def plan_alert(*, reset=1_900_000_000.0, gauge="seven_day", used=0.27):
    return {"type": "plan_underused", "harness": "claude", "account": "primaire",
            "gauge": gauge, "resets_at": reset, "value": round(100 * (1 - used)),
            "used": used, "idle_agents": ["dev0", "dev1"]}


class UnderuseCorrectionTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for name in ("pilote", "dev0", "dev1", "devb0"):
            registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host,
                            cwd=self.tmp)
        self.db.execute("UPDATE agent_registry SET responsible = 'human:alice'")
        pilots = mock.patch("ameesh.alert_briefs.project_pilots",
                            return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        self.plan = [plan_alert()]
        underused = mock.patch("ameesh.sous_utilisation.plan_underused",
                               side_effect=lambda *a, **k: list(self.plan))
        underused.start()
        self.addCleanup(underused.stop)
        self.state: dict = {}
        self.t0 = time.time()

    def listing(self):
        return [agent("dev0"), agent("dev1"), agent("devb0", idle=False)]

    def run_pass(self, offset, listing=None):
        return fd.run(None, self.db, now=self.t0 + offset, state=self.state,
                      listing=listing if listing is not None else self.listing(),
                      canons=[], settings=SETTINGS)

    def make_split(self):
        # #11707 : le module n'ouvre plus de découpage ; lot d'avant la règle
        return legacy_split(self.db)

    def reserved_lot(self, title):
        """Un lot réservé à l'exécuteur externe `bureau` (non démarrable par un
        agent du mesh), comme les gestes bureau du 28/12."""
        if not self.db.query("SELECT 1 FROM agent_registry WHERE name = 'bureau'"):
            registry.upsert(self.db, "bureau", harness="codex", host=self.cfg.host,
                            cwd=self.tmp)
            self.db.execute("UPDATE agent_registry SET mode = 'externe',"
                            " responsible = 'human:alice' WHERE name = 'bureau'")
        return int(work.add(self.db, title=title, app="ameesh",
                            external_executor="bureau", actor="human:alice",
                            cfg=self.cfg)["id"])

    def mails(self, recipient="pilote"):
        return self.db.query("SELECT body FROM agent_mailbox WHERE recipient = %s"
                             " ORDER BY id", (recipient,))

    def kinds(self, out):
        return [g["kind"] for g in out]

    def test_the_28_12_situation_sends_no_task_since_11707(self):
        split = self.make_split()
        self.reserved_lot("geste bureau A")
        self.reserved_lot("geste bureau B")
        work.note(self.db, split, "roadmap: épuisée ameesh — gestes bureau seuls",
                  actor="pilote")
        for offset in (1900, 4000, 9000):
            kinds = self.kinds(self.run_pass(offset))
            self.assertNotIn("underuse_task", kinds)
            self.assertNotIn("exhaustion_refused", kinds)
        self.assertEqual(self.mails(), [])
        # L'owner reçoit `roadmap_exhausted`, qui nomme les lots réservés.
        alerts = fd.exhausted_alerts(self.db, self.listing())
        self.assertEqual([a["type"] for a in alerts], ["roadmap_exhausted"])
        self.assertIn("reserved for external executor bureau", alerts[0]["detail"])

    def test_no_underused_plan_no_task(self):
        self.make_split()
        self.plan = []
        self.assertEqual(self.kinds(self.run_pass(1900)), [])
        self.assertEqual(self.mails(), [])

    def test_exhaustion_with_every_intake_lot_taken_keeps_the_alert(self):
        self.plan = []
        split = self.make_split()
        taken = int(work.add(self.db, title="lot attribué", app="ameesh",
                             assignee="devb0", actor="pilote", cfg=self.cfg)["id"])
        work.note(self.db, split, "roadmap: épuisée ameesh — attendre #%d" % taken,
                  actor="pilote")
        out = self.run_pass(1900)
        self.assertNotIn("exhaustion_refused", self.kinds(out))
        alerts = fd.exhausted_alerts(self.db, self.listing())
        self.assertEqual([a["type"] for a in alerts], ["roadmap_exhausted"])


if __name__ == "__main__":
    unittest.main()
