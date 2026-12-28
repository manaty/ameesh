# SPDX-License-Identifier: AGPL-3.0-only
"""#11296 — capacité oisive et forfait sous-utilisé déclenchent une correction.

Constat du 28/12 : claude/primaire à 27 % de sa fenêtre 7 j, quatre agents
d'exécution sans lot démarrable, et la feuille de route d'ameesh déclarée
épuisée (#10810) alors que dix lots d'intake attendaient le bureau. ameesh
le détectait (`plan_underused`, `idle_capacity`, `roadmap_exhausted`) sans
rien corriger.

Témoins :
* forfait sous-utilisé + agents au repos + lots réservés → UNE tâche bornée
  « produire N lots démarrables » au pilote par fenêtre de forfait et par
  projet ; une fenêtre nouvelle la renvoie, aucune jauge sous-utilisée non ;
* la note d'épuisement est refusée (une fois par note) tant qu'un lot
  d'intake sans preneur existe, et `roadmap_exhausted` n'est pas émis ; un
  projet dont les lots d'intake ont tous un preneur garde l'alerte.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import file_decoupage as fd, mechanics, registry, work

from .support import PgTestCase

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


class UnclaimedIntakeTest(unittest.TestCase):
    def test_only_lots_without_a_mesh_taker_count(self):
        lots = [
            {"id": 1, "state": "intake", "app": "ameesh"},  # libre
            {"id": 2, "state": "intake", "app": "ameesh", "assignee": "dev0"},
            {"id": 3, "state": "intake", "app": "ameesh", "assignee": "bureau",
             "external_executor": "bureau"},
            {"id": 4, "state": "intake", "app": "ameesh",
             "branch": "integration/paquet-h-20261228-01"},
            {"id": 5, "state": "intake", "app": "ameesh",
             "source": "file-decoupage:ameesh"},
            {"id": 6, "state": "in_progress", "app": "ameesh"},
            {"id": 7, "state": "intake", "app": "nexlink"},
            {"id": 8, "state": "intake", "app": "ameesh"},
        ]
        got = [int(l["id"]) for l in fd.unclaimed_intake(lots, "ameesh", exclude=(8,))]
        self.assertEqual(got, [1, 3])

    def test_window_key_names_every_gauge_and_its_reset(self):
        key = fd.underuse_window_key([plan_alert(reset=200.5),
                                      plan_alert(gauge="five_hour", reset=100.0)])
        self.assertEqual(key, "claude/primaire/five_hour@100,"
                              "claude/primaire/seven_day@200")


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
        self.plan_saved, self.plan = self.plan, []
        self.assertEqual(self.run_pass(0), [])
        out = self.run_pass(1800)
        self.assertEqual([g["kind"] for g in out], ["split"])
        self.plan = self.plan_saved
        rows = self.db.query("SELECT id FROM work_items WHERE source = %s",
                             ("file-decoupage:ameesh",))
        return int(rows[0]["id"])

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

    def test_the_28_12_situation_wakes_the_pilot_once(self):
        split = self.make_split()
        reserved = [self.reserved_lot("geste bureau A"),
                    self.reserved_lot("geste bureau B")]
        work.note(self.db, split, "roadmap: épuisée ameesh — gestes bureau seuls",
                  actor="pilote")
        out = self.run_pass(1900)
        kinds = self.kinds(out)
        self.assertIn("underuse_task", kinds)
        self.assertIn("exhaustion_refused", kinds)
        task = next(g for g in out if g["kind"] == "underuse_task")
        self.assertEqual(task["count"], 2)
        refused = next(g for g in out if g["kind"] == "exhaustion_refused")
        self.assertEqual(refused["unclaimed"], reserved)
        bodies = [m["body"] for m in self.mails()]
        self.assertEqual(len(bodies), 2, bodies)
        self.assertTrue(any("produire 2 lot(s) démarrable(s)" in b for b in bodies))
        self.assertTrue(any("#%d" % reserved[0] in b for b in bodies))
        # Une seule fois : ni la passe suivante, ni la même fenêtre plus tard.
        for offset in (2000, 4000, 9000):
            out = self.run_pass(offset)
            self.assertNotIn("underuse_task", self.kinds(out))
            self.assertNotIn("exhaustion_refused", self.kinds(out))
        self.assertEqual(len(self.mails()), 2)
        # `roadmap_exhausted` n'est pas émis tant que les lots réservés attendent.
        self.assertEqual(fd.exhausted_alerts(self.db, self.listing()), [])

    def test_a_new_plan_window_sends_a_new_task(self):
        split = self.make_split()
        self.reserved_lot("geste bureau A")
        out = self.run_pass(1900)
        self.assertEqual(self.kinds(out), ["underuse_task"])
        self.assertEqual(self.kinds(self.run_pass(2000)), [])
        self.plan = [plan_alert(reset=1_900_604_800.0)]
        self.assertEqual(self.kinds(self.run_pass(3000)), ["underuse_task"])
        notes = [r["note"] for r in self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s"
            " ORDER BY id", (split,))
            if r["note"].startswith(fd.UNDERUSE_NOTE_PREFIX)]
        self.assertEqual(len(notes), 2, notes)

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
