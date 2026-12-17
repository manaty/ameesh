# SPDX-License-Identifier: AGPL-3.0-only
"""#10726 : la file des décisions owner est triée par lots et jalons bloqués,
la présence de l'owner la présente groupée et triée, et le demandeur sait à
la création qu'une demande hors présence attend la prochaine séance."""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

from ameesh import (decisions, exploitation, notify, owner_presence, registry, storage,
                    work, work_dependencies)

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

    def ask(self, lot, question, **kw):
        return decisions.ask(self.cfg, self.db, requester="orch", lot=str(lot["id"]),
                             question=question, **kw)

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

    def test_presence_relay_sends_one_grouped_message_with_all_decisions(self):
        registry.upsert(self.db, "bureau", harness="claude", host=self.cfg.host,
                        cwd=self.tmp, mode="execute")
        blocker, dependent = self.lot("bloque"), self.lot("dépend")
        work_dependencies.add(self.db, dependent["id"], blocker["id"], actor="orch")
        first = self.ask(dependent, "Un lot ?")
        second = self.ask(blocker, "Deux lots ?")
        where = owner_presence.Station(human=ALICE, account="alice@pc-alice")
        with mock.patch.object(owner_presence, "recipients", return_value=["bureau"]):
            sent = owner_presence.relay(self.cfg, self.db, where, source="note",
                                        text="retour en séance", now=1_800_000_000.0)
            self.assertEqual(sent, ["bureau"])
            rows = self.db.query(
                "SELECT body, payload FROM agent_mailbox WHERE recipient = 'bureau'")
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["payload"]["owner_presence"]["decisions"],
                             [second["id"], first["id"]])
            self.assertIn("Décisions dues (2)", row["body"])
            self.assertLess(row["body"].index("décision #%d" % second["id"]),
                            row["body"].index("décision #%d" % first["id"]))
            # même fenêtre : un seul envoi groupé
            self.assertEqual(owner_presence.relay(
                self.cfg, self.db, where, source="note", text="toujours là",
                now=1_800_000_060.0), [])


class NotificationTest(_Base):
    """Parcours réel de notification (#10726) : les non-urgentes attendent la
    présence, l'urgence et l'échéance poussent une fois, groupées."""

    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.sender = notify.DrySender()
        self.notifier = notify.Notifier(
            self.cfg, notify.parse_config({"default": ["desktop"]}),
            sender=self.sender, log=lambda text: None, clock=lambda: self.now)

    def alerts(self, kinds=("decision_pending", "decision_overdue")):
        return [a for a in exploitation.alerts(self.cfg, self.db, now=self.now)
                if a["type"] in kinds]

    @staticmethod
    def decision_records(records):
        return [r for r in records
                if r["type"] in ("decision_pending", "decision_overdue")]

    def test_non_urgent_requests_are_grouped_and_wait_for_presence(self):
        blocking = self.lot("bloque")
        waiting_lot = self.lot("dépend")
        work_dependencies.add(self.db, waiting_lot["id"], blocking["id"], actor="orch")
        first = self.ask(blocking, "Bloquant ?", now=self.now)
        second = self.ask(waiting_lot, "Dépendant ?", now=self.now)
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual((alert["type"], alert["grouped"], alert["urgent"],
                          alert["decisions"]),
                         ("decision_pending", True, False,
                          [first["id"], second["id"]]))
        self.assertNotIn("decision", alert)
        self.assertIn("2 pending decision(s) for human:alice", alert["detail"])
        # Aucune poussée unitaire : tout attend la présence de l'owner.
        self.assertEqual(self.decision_records(self.notifier.run_pass(self.db)), [])
        self.assertEqual(self.sender.sent, [])
        # Une demande urgente réveille une seule fois, avec tout le groupe.
        third = self.ask(self.lot("C"), "Urgente ?", urgent=True, now=self.now)
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["type"], r["human"], r["delivery"]) for r in records],
                         [("decision_pending", ALICE, "envoyee")])
        self.assertEqual(len(self.sender.sent), 1)
        (_channel, message), = self.sender.sent
        self.assertTrue(message.urgent)
        self.assertIn("3 pending decision(s) for human:alice", message.body)
        for decision in (first, second, third):
            self.assertIn("decision #%d" % decision["id"], message.body)
        self.assertNotIn("decision #%d" % third["id"], message.title)

    def test_urgent_group_refreshes_without_repushing_and_resolves_quietly(self):
        first = self.ask(self.lot("A"), "Non urgente ?", now=self.now)
        urgent = self.ask(self.lot("B"), "Urgente ?", urgent=True, now=self.now)
        self.assertEqual(len(self.decision_records(self.notifier.run_pass(self.db))), 1)
        self.assertEqual(len(self.sender.sent), 1)
        # Une décision non urgente ajoutée ne rappelle pas : le détail de
        # l'alerte groupée en place la montre.
        third = self.ask(self.lot("C"), "Encore une ?", now=self.now)
        self.assertEqual(self.decision_records(self.notifier.run_pass(self.db)), [])
        self.assertEqual(len(self.sender.sent), 1)
        entries = [entry for entry in self.notifier.state["active"].values()
                   if entry["alert"].get("type") == "decision_pending"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["alert"]["decisions"],
                         [first["id"], urgent["id"], third["id"]])
        self.assertIn("decision #%d" % third["id"], entries[0]["alert"]["detail"])
        # Répondre l'urgence laisse les non-urgentes attendre la présence :
        # résolution silencieuse, aucune nouvelle poussée.
        decisions.answer(self.cfg, self.db, urgent["id"], "a", human=ALICE,
                         channel="cli", now=self.now)
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["event"], r["type"], r["delivery"]) for r in records],
                         [("resolved", "decision_pending", "sans_envoi")])
        self.assertEqual(len(self.sender.sent), 1)

    def test_answering_one_of_two_urgent_decisions_does_not_push_again(self):
        first = self.ask(self.lot("A"), "Urgente 1 ?", urgent=True, now=self.now)
        second = self.ask(self.lot("B"), "Urgente 2 ?", urgent=True, now=self.now)
        self.assertEqual(len(self.decision_records(self.notifier.run_pass(self.db))), 1)
        self.assertEqual(len(self.sender.sent), 1)
        # Répondre un membre du groupe réduit l'ensemble : la livraison
        # acquise est conservée, aucune poussée du groupe restant.
        decisions.answer(self.cfg, self.db, first["id"], "a", human=ALICE,
                         channel="cli", now=self.now)
        self.assertEqual(self.decision_records(self.notifier.run_pass(self.db)), [])
        self.assertEqual(len(self.sender.sent), 1)
        entries = [entry for entry in self.notifier.state["active"].values()
                   if entry["alert"].get("type") == "decision_pending"]
        self.assertEqual([entry["alert"]["decisions"] for entry in entries],
                         [[second["id"]]])
        decisions.answer(self.cfg, self.db, second["id"], "a", human=ALICE,
                         channel="cli", now=self.now)
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["event"], r["type"], r["delivery"]) for r in records],
                         [("resolved", "decision_pending", "sans_envoi")])
        self.assertEqual(len(self.sender.sent), 1)

    def test_ownerless_groups_keep_each_requesters_route(self):
        registry.upsert(self.db, "dev1", harness="claude", host="other-host")
        self.db.execute("UPDATE agent_registry SET responsible = NULL")
        first_lot = self.lot("A")
        second_lot = work.add(self.db, title="B", assignee="dev1")
        first = self.ask(first_lot, "Première ?", now=self.now)
        second = decisions.ask(self.cfg, self.db, requester="dev1",
                               lot=str(second_lot["id"]), question="Deuxième ?",
                               urgent=True, now=self.now)
        self.assertEqual((first["owner"], second["owner"]), (None, None))
        alerts = self.alerts()
        self.assertEqual(len(alerts), 2)
        self.assertEqual({alert["agent"] for alert in alerts}, {"orch", "dev1"})
        self.assertTrue(all(alert["grouped"] for alert in alerts))
        self.assertEqual(len({exploitation.alert_key(alert) for alert in alerts}), 2)
        router = notify.Router(self.cfg, self.db,
                               notify.parse_config({"default": ["desktop"]}))
        hosts = {self.cfg.host: "human:alice", "other-host": "human:bob"}
        with mock.patch.object(notify.Router, "host_responsible",
                               lambda _router, host: hosts.get(host)):
            resolved = {alert["agent"]: router.resolve(alert) for alert in alerts}
        self.assertEqual(resolved, {"orch": ("human:alice", "hote"),
                                    "dev1": ("human:bob", "hote")})

    def test_single_overdue_reminder_keeps_legacy_detail(self):
        view = self.ask(self.lot("A"), "Seule ?", due_ts=self.now + 60,
                        now=self.now)
        self.now += 61
        overdue = self.alerts(("decision_overdue",))
        self.assertEqual(len(overdue), 1)
        alert = overdue[0]
        self.assertEqual((alert["decision"], alert["agent"], alert["grouped"]),
                         (view["id"], "orch", True))
        self.assertTrue(alert["detail"].startswith("REMINDER: no answer"))
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["type"], r["delivery"]) for r in records],
                         [("decision_overdue", "envoyee")])
        (_channel, message), = self.sender.sent
        self.assertIn("decision #%d" % view["id"], message.body)
        decisions.answer(self.cfg, self.db, view["id"], "ok", human=ALICE,
                         channel="cli", now=self.now)
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["event"], r["type"], r["delivery"]) for r in records],
                         [("resolved", "decision_overdue", "sans_envoi")])
        self.assertEqual(len(self.sender.sent), 1)

    def test_two_overdue_requests_make_one_grouped_reminder(self):
        first = self.ask(self.lot("A"), "Première ?", due_ts=self.now + 60,
                         now=self.now)
        second = self.ask(self.lot("B"), "Deuxième ?", due_ts=self.now + 60,
                          now=self.now)
        self.now += 61
        overdue = self.alerts(("decision_overdue",))
        self.assertEqual(len(overdue), 1)
        alert = overdue[0]
        self.assertEqual((alert["type"], alert["grouped"], alert["urgent"],
                          alert["decisions"]),
                         ("decision_overdue", True, False,
                          [first["id"], second["id"]]))
        self.assertIn("REMINDER: 2 decisions have no answer at the deadline",
                      alert["detail"])
        for decision in (first, second):
            self.assertIn("decision #%d" % decision["id"], alert["detail"])
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["type"], r["delivery"]) for r in records],
                         [("decision_overdue", "envoyee")])
        self.assertEqual(len(self.sender.sent), 1)
        (_channel, message), = self.sender.sent
        self.assertIn("decision unanswered by its deadline", message.title)
        self.assertIn("REMINDER: 2 decisions", message.body)
        # Répondre UN membre du groupe réduit l'ensemble : la livraison
        # acquise est conservée, aucune nouvelle relance.
        decisions.answer(self.cfg, self.db, first["id"], "ok", human=ALICE,
                         channel="cli", now=self.now)
        self.assertEqual(self.decision_records(self.notifier.run_pass(self.db)), [])
        self.assertEqual(len(self.sender.sent), 1)
        entries = [entry for entry in self.notifier.state["active"].values()
                   if entry["alert"].get("type") == "decision_overdue"]
        self.assertEqual([entry["alert"]["decisions"] for entry in entries],
                         [[second["id"]]])
        # Répondre le dernier retire l'alerte groupée sans message.
        decisions.answer(self.cfg, self.db, second["id"], "ok", human=ALICE,
                         channel="cli", now=self.now)
        records = self.decision_records(self.notifier.run_pass(self.db))
        self.assertEqual([(r["event"], r["type"], r["delivery"]) for r in records],
                         [("resolved", "decision_overdue", "sans_envoi")])
        self.assertEqual(len(self.sender.sent), 1)


if __name__ == "__main__":
    unittest.main()
