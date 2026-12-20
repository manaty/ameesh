# SPDX-License-Identifier: AGPL-3.0-only
"""#10723 : un lot relu reporté de façon déterministe au paquet (« migration
déjà réservée par le lot #N » ou note de pilote `Hors paquet` motivée) est
« bloqué par #N », hors qa_merge et hors packet_ready_waiting.

Témoin : un train avec un `enrollment_deferred` de ce motif ne donne ni ligne
`qa_merge` ni alerte `packet_ready_waiting` pour le membre reporté, et donne
une ligne `blocked_by` « bloqué par #N » ; le lot bloquant porte l'attente.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ameesh import debit, exploitation, packet_deferral

T = 1792812000.0
H = 3600.0
REASON = ("migration 853 -> 847: migration 847 of manaty/nexlink already "
          "reserved by lot #10137")


def item(ident, *, app="nexlink", branch=None, branch_target=None,
         assignee="deepseek6"):
    return {"id": ident, "title": "lot %d" % ident, "app": app,
            "assignee": assignee, "priority": 2,
            "branch": branch, "branch_target": branch_target}


def frozen(ident, mid, at, sha="a" * 40):
    return {"work_item_id": ident, "id": mid, "kind": "frozen", "at_ts": at,
            "sha": sha, "actor": "auteur", "verdict": None, "note": ""}


def verdict(ident, mid, at, actor="orchestrateur", kind="ok", sha="a" * 40):
    return {"work_item_id": ident, "id": mid, "kind": "verdict", "at_ts": at,
            "sha": sha, "actor": actor, "verdict": kind, "note": ""}


def event(ident, eid, at, note, actor="orchestrateur", state="qa"):
    return {"work_item_id": ident, "id": eid, "state": state, "at_ts": at,
            "actor": actor, "note": note}


def mark(ident, freeze_id, names):
    return "review-designation:%d:%d: %s" % (
        ident, freeze_id,
        json.dumps({"reviewers": [{"name": n} for n in names]}))


def reviewed(ident, freeze_id, at, reviewer="orchestrateur"):
    return ([frozen(ident, freeze_id, at),
             verdict(ident, freeze_id + 1, at + H)],
            [event(ident, freeze_id, at, mark(ident, freeze_id, [reviewer]))])


def run(**extra):
    values = dict(items=[], milestones=[], events=[], agents=[], turns=[],
                  merges=[], ci_runs=[], jobs=[], now=T, installed="2.40.0",
                  devices={"names": [], "phrases": [], "sources": [],
                           "unreadable": []},
                  hours=6, wait_s=2 * H, ci_hours=24, ci_slow_s=30 * 60)
    values.update(extra)
    return debit.build(**values)


class PacketDeferralParsingTest(unittest.TestCase):
    def test_motif_train_nomme_le_lot_reservant(self):
        self.assertEqual(packet_deferral.reserved_blocker(REASON), 10137)
        self.assertIsNone(packet_deferral.reserved_blocker(
            "qualification failed"))

    def test_note_hors_paquet_motivee_nomme_le_bloquant(self):
        self.assertEqual(packet_deferral.note_blocker(
            "Hors paquet, pilote 13:20Z : migration 847 attend #10664, "
            "ordre des numéros", own_lot=10137), 10664)
        # sans motivation ou sans lot bloquant, aucune attente inventée
        self.assertIsNone(packet_deferral.note_blocker(
            "Hors paquet", own_lot=10137))
        self.assertIsNone(packet_deferral.note_blocker(
            "note ordinaire #10664", own_lot=10137))


class DebitReportReservationTest(unittest.TestCase):
    def test_report_migration_reservee_donne_bloque_par_lot_hors_qa_merge(self):
        blocker_ms, blocker_ev = reviewed(10137, 100, T - 30 * H)
        member_ms, member_ev = reviewed(10529, 200, T - 25 * H)
        documents = [({"target_key": "nexlink:develop"}, {
            "enrollment_deferred": [
                {"lot": 10529, "reason": REASON, "checked_ts": T - 2 * H}]})]
        report = run(
            items=[item(10137, branch="lot/10137-a"),
                   item(10529, branch="lot/10529-b")],
            milestones=blocker_ms + member_ms,
            events=blocker_ev + member_ev,
            train_documents=documents)
        waits = report["slow_waits"]
        self.assertNotIn((10529, "qa_merge"),
                         [(row["lot"], row["kind"]) for row in waits])
        blocked = [row for row in waits if row["lot"] == 10529]
        self.assertEqual([row["kind"] for row in blocked], ["blocked_by"])
        self.assertEqual(blocked[0]["blocker"], 10137)
        self.assertIn("bloqué par #10137", blocked[0]["who"])
        self.assertIn("ne pas relancer le pilote", blocked[0]["gesture"])
        self.assertEqual(blocked[0]["blocked_source"], "train")
        # le lot bloquant porte l'attente et nomme le dépendant
        carrier = [row for row in waits
                   if (row["lot"], row["kind"]) == (10137, "qa_merge")][0]
        self.assertIn(10529, carrier.get("dependents") or [])

    def test_bloqueur_fusionne_apres_report_libere_note_et_train(self):
        member_ms, member_ev = reviewed(10529, 200, T - 25 * H)
        note = event(10529, 500, T - 3 * H,
                     "Hors paquet derrière #10137")
        merged = {"work_item_id": 10137, "id": 800, "kind": "merged",
                  "at_ts": T - H}
        documents = [({"target_key": "nexlink:develop"}, {
            "enrollment_deferred": [
                {"lot": 10529, "reason": REASON, "checked_ts": T - 2 * H}]})]
        for docs in ([], documents):
            with self.subTest(train=bool(docs)):
                report = run(items=[item(10529, branch="lot/10529-b")],
                             milestones=member_ms + [merged],
                             events=member_ev + [note], train_documents=docs,
                             review_pilots={"nexlink": "orchestrateur"})
                self.assertNotIn((10529, "blocked_by"),
                                 [(row["lot"], row["kind"])
                                  for row in report["slow_waits"]])

    def test_train_postérieur_au_jalon_reste_bloquant(self):
        documents = [("nexlink:develop", {"enrollment_deferred": [
            {"lot": 10529, "reason": REASON, "checked_ts": T}]})]
        milestones = {10137: [{"kind": "merged", "at_ts": T - H}]}
        self.assertIn(("nexlink", 10529), packet_deferral.train_blockers(
            documents, milestones_by_lot=milestones))

    def test_note_pilote_hors_paquet_motivee_donne_bloque_par_lot(self):
        blocker_ms, blocker_ev = reviewed(10664, 300, T - 30 * H)
        member_ms, member_ev = reviewed(10137, 400, T - 25 * H)
        note = event(10137, 500, T - 3 * H,
                     "Hors paquet, pilote 13:20Z : #10664 attend la migration "
                     "846, ordre des numéros")
        report = run(
            items=[item(10664, branch="lot/10664-a"),
                   item(10137, branch="lot/10137-b")],
            milestones=blocker_ms + member_ms,
            events=blocker_ev + member_ev + [note],
            review_pilots={"nexlink": "orchestrateur"})
        waits = report["slow_waits"]
        self.assertNotIn((10137, "qa_merge"),
                         [(row["lot"], row["kind"]) for row in waits])
        blocked = [row for row in waits
                   if (row["lot"], row["kind"]) == (10137, "blocked_by")]
        self.assertEqual(len(blocked), 1, waits)
        self.assertEqual(blocked[0]["blocker"], 10664)
        self.assertIn("bloqué par #10664", blocked[0]["who"])
        self.assertEqual(blocked[0]["blocked_source"], "note")

    def test_note_d_un_non_pilote_ne_cree_pas_de_blocage(self):
        blocker_ms, blocker_ev = reviewed(10664, 300, T - 30 * H)
        member_ms, member_ev = reviewed(10137, 400, T - 25 * H)
        note = event(10137, 500, T - 3 * H,
                     "Hors paquet : #10664", actor="auteur")
        report = run(
            items=[item(10664, branch="lot/10664-a"),
                   item(10137, branch="lot/10137-b")],
            milestones=blocker_ms + member_ms,
            events=blocker_ev + member_ev + [note],
            review_pilots={"nexlink": "orchestrateur"})
        waits = report["slow_waits"]
        self.assertIn((10137, "qa_merge"),
                      [(row["lot"], row["kind"]) for row in waits])


class PacketReadyWaitingDeferralTest(unittest.TestCase):
    def entry(self, ident, missed=True):
        return {"lot": ident, "title": "lot %d" % ident, "assignee": "dev",
                "since": T - 4 * H, "next_slot": T + H,
                "missed": ({"first_slot": T - H, "slot": T - H, "count": 1}
                           if missed else None)}

    def alerts(self, ready, documents, events=None, milestones=None):
        with mock.patch.object(exploitation, "_train_documents",
                               return_value=documents), \
                mock.patch.object(exploitation, "_composition_held",
                                  return_value=False):
            return exploitation._packet_ready_waiting(
                None, [], ready, now=T, compositions={},
                events=events or {}, milestones=milestones or {},
                pilots=["orchestrateur"])

    def test_membre_reporte_par_le_train_sort_de_packet_ready_waiting(self):
        documents = [({"target_key": "nexlink:develop"}, {
            "enrollment_deferred": [
                {"lot": 10529, "reason": REASON, "checked_ts": T - 2 * H}]})]
        # seul le membre reporté : aucune alerte
        self.assertEqual(
            self.alerts({"nexlink": [self.entry(10529)]}, documents), [])
        # avec un autre candidat prêt : l'alerte ne nomme que ce dernier
        alerts = self.alerts(
            {"nexlink": [self.entry(10529), self.entry(10530)]}, documents)
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual([row["lot"] for row in alerts[0]["lots"]], [10530])

    def test_note_pilote_hors_paquet_sort_de_packet_ready_waiting(self):
        events = {10137: [event(10137, 1, T - 3 * H,
                                "Hors paquet, pilote : attend #10664")]}
        ready = {"nexlink": [self.entry(10137)]}
        self.assertEqual(self.alerts(ready, [], events=events), [])

    def test_note_hors_paquet_dont_le_bloquant_est_termine_reste_une_attente(self):
        events = {10137: [event(10137, 1, T - 3 * H,
                                "Hors paquet, pilote : attend #10664")]}
        milestones = {10664: [{"work_item_id": 10664, "kind": "merged",
                                "at_ts": T - 2 * H}]}
        alerts = self.alerts({"nexlink": [self.entry(10137)]}, [],
                             events=events, milestones=milestones)
        self.assertEqual(len(alerts), 1, alerts)
        self.assertEqual([row["lot"] for row in alerts[0]["lots"]], [10137])


if __name__ == "__main__":
    unittest.main()
