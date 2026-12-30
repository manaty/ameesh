# SPDX-License-Identifier: AGPL-3.0-only
"""#11479 — débit et réveils autour des holds de déploiement et du paquet.

Constat de l'auditeur, 30/12 : #11324 et #11363 comptés en attentes d'agent
alors que leur pose attendait la décision owner #272195 (portée par #11374,
qui les cite dans son texte) ; #11411 resté 8 h hors paquet, gelé sur une
tête dépassée, avec une seule note du composeur et sans réveil de l'auteur ;
une levée libre de mesh-design sur #11324 reposée une minute après.

Témoins : un `hold_undeployed` couvert par une demande ouverte qui cite le
lot est une attente humaine ; `freeze-not-head` et `conflict` réveillent
l'assigné une fois par constat ; chaque pose mécanique dit la forme de levée
que le passage retient. Aucune base réelle.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import deployed_components as dc
from ameesh import mail, undeployed_holds as uh, work

import tests.test_10410_debit_hold_livre as base
from tests.test_10410_debit_hold_livre import LOT
from tests.test_10439_undeployed_holds import (BOUNDS, REGISTRY, lot, pair,
                                               report, touched)
from tests.test_3498_hold_externe import run
from tests.test_7989_paquet_attente import (FakeJournal, candidates_script,
                                            write_note)

NOTE = ("hold: attente déploiement — vm-adapter (root, exécutant bureau), "
        "v2.30.0 abcd : non posé sur tous les hôtes requis (a, b) ; "
        "levée par la sonde, la borne de pose ou le lot de pose")
ACTOR = "ameesh:undeployed:vm-adapter"


def decision(ident, *, lot=None, question=""):
    return {"id": ident, "state": "pending", "lot": lot, "question": question,
            "options": [{"key": "a", "label": "poser"}], "why": "",
            "due_ts": None}


def undeployed_report(decisions=()):
    """Le lot livré #10410 sous un hold mécanique, avec ces demandes ouvertes."""
    with mock.patch.object(base, "run", side_effect=lambda **kw: run(
            decisions=list(decisions), **kw)):
        return base.hold_report(state="delivered", note=NOTE, actor=ACTOR)


class UndeployedDecisionTest(unittest.TestCase):
    def test_decision_citing_the_lot_in_its_text_makes_it_human(self):
        report_ = undeployed_report([decision(
            272195, lot=11374,
            question="poser les helpers ; lève les holds #%d/#11363" % LOT)])
        self.assertEqual([], report_["slow_waits"])
        self.assertEqual([(row["lot"], row["kind"])
                          for row in report_["human_waits"]],
                         [(LOT, "hold_undeployed")])
        row = report_["human_waits"][0]
        self.assertEqual([272195], row["decision_ids"])
        self.assertIn("#272195", row["gesture"])

    def test_decision_carried_by_the_lot_makes_it_human(self):
        report_ = undeployed_report([decision(9, lot=LOT, question="poser ?")])
        self.assertEqual([LOT], [row["lot"] for row in report_["human_waits"]])

    def test_without_citing_decision_it_stays_an_agent_wait(self):
        for decisions in ((), [decision(9, lot=11374, question="#11363")]):
            with self.subTest(decisions=decisions):
                report_ = undeployed_report(decisions)
                self.assertEqual([], report_["human_waits"])
                self.assertEqual([(LOT, "hold_undeployed")],
                                 [(row["lot"], row["kind"])
                                  for row in report_["slow_waits"]])


def waiting_payload(code, detail, *, state="validated"):
    return {"waiting": [7], "candidates": [
        {"work_item": 7, "state": state,
         "causes": [{"code": code, "detail": detail}]}]}


class AuthorWakeTest(unittest.TestCase):
    def run_notes(self, conn, payload, *, assignee="ameesh-dev3"):
        sent = []
        with mock.patch.object(work, "note", side_effect=write_note), \
                mock.patch.object(work, "get",
                                  return_value={"id": 7, "assignee": assignee}), \
                mock.patch.object(mail, "send", side_effect=lambda *a, **k:
                                  sent.append((a, k)) or 1):
            candidates_script.journal_waiting_notes(conn, payload)
        return sent

    def test_freeze_not_head_wakes_the_assignee_once_per_head(self):
        conn = FakeJournal()
        first = waiting_payload("freeze-not-head",
                                "freeze 256b15eaff43 is not the published head "
                                "7291daf7c961: freeze again, then review")
        sent = self.run_notes(conn, first) + self.run_notes(conn, first)
        self.assertEqual(["ameesh-dev3", "ameesh-dev3"],
                         [args[2] for args, _ in sent])
        self.assertEqual(1, len({kw["idempotency_key"] for _, kw in sent}))
        args, kw = sent[0]
        self.assertEqual("event", kw["kind"])
        self.assertEqual("7", kw["work_item_id"])
        self.assertIn("ameesh work milestone 7 frozen", args[3])
        self.assertEqual(1, len(conn.notes))     # la note reste unique
        moved = waiting_payload("freeze-not-head",
                                "freeze 7291daf7c961 is not the published head "
                                "aaaaaaaaaaaa: freeze again, then review")
        again = self.run_notes(conn, moved)
        self.assertNotEqual(kw["idempotency_key"], again[0][1]["idempotency_key"])

    def test_conflict_wakes_the_assignee(self):
        sent = self.run_notes(FakeJournal(), waiting_payload("conflict", "x.py"))
        self.assertEqual(1, len(sent))

    def test_other_causes_and_human_assignee_wake_nobody(self):
        self.assertEqual([], self.run_notes(
            FakeJournal(), waiting_payload("verdicts-missing", "1 missing")))
        self.assertEqual([], self.run_notes(
            FakeJournal(), waiting_payload("conflict", "x"),
            assignee="human:smichea"))


class LiftHintTest(unittest.TestCase):
    def test_pose_note_names_the_durable_lift_form(self):
        report_ = report([pair("a", "vm-adapter", dc.BEHIND),
                          pair("a", "adapter-catchup", dc.UP_TO_DATE)])
        plans = uh.assess([lot(touched("deploy/root/x.py"))], report=report_,
                          bounds=BOUNDS, registry=REGISTRY, current={},
                          now=2000.0)
        pose = [plan for plan in plans if plan.action == "pose"]
        self.assertEqual(["vm-adapter"], [plan.component for plan in pose])
        self.assertIn("une levée libre est reposée au passage suivant",
                      pose[0].note)
        self.assertIn("`unhold: pose différée — vm-adapter jusqu'au "
                      "AAAA-MM-JJ : <motif>`", pose[0].note)


if __name__ == "__main__":
    unittest.main()
