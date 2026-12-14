# SPDX-License-Identifier: AGPL-3.0-only
"""#10516 : relever une retenue reposée après une levée identique.

Le 14/12, #10488 a levé les holds helpers de #10452 (« registre changé »),
puis un évaluateur resté en 2.30.2 (carte large) les a reposés pendant le
déploiement roulant. Les passages suivants calculaient bien la même levée,
mais `work.note(once=True)` la dédupliquait sur tout l'historique du lot :
le texte exact avait déjà été écrit à 13:57, donc plus aucune levée n'était
inscrite. L'écriture mécanique décide maintenant sur la retenue active.
"""
from __future__ import annotations

from contextlib import contextmanager
import types
import unittest
from unittest import mock

from ameesh import undeployed_holds as uh

LOT = 10452
COMPONENT = "adapter-catchup"
ACTOR = uh.actor(COMPONENT)
LIFT = ("unhold: registre changé — %s : la carte du diff ne le déclare plus"
        % COMPONENT)
HOLD = ("hold: attente déploiement — %s (root, exécutant bureau), "
        "v2.30.2 b6ae9deedcd7 : non posé sur tous les hôtes requis "
        "(ameesh-agents-1, ameesh-agents-2, ameesh-agents-3) ; levée par la "
        "sonde, la borne de pose ou le lot de pose" % COMPONENT)


class FakeRepo:
    """Un journal de lot minimal, sous le verrou comme en base."""

    def __init__(self, events=(), state="delivered"):
        self.state = state
        self.events = [dict(event) for event in events]
        self.notes = []
        self.next_id = max((int(e["id"]) for e in self.events), default=0) + 1
        self.storage = types.SimpleNamespace(
            progress=types.SimpleNamespace(
                lot_hold_events=self.lot_hold_events),
            work=types.SimpleNamespace(lock=self.lock, note=self.note))

    def lot_hold_events(self, ids, patterns):
        wanted = {int(ident) for ident in ids}
        return [dict(event) for event in self.events
                if int(event["work_item_id"]) in wanted]

    def lock(self, lot):
        return {"id": int(lot), "state": self.state}

    def note(self, lot, state, text, actor, **options):
        self.notes.append((int(lot), state, text, actor, options))
        self.events.append({
            "id": self.next_id, "work_item_id": int(lot), "state": state,
            "note": text, "actor": actor,
            "created_ts": 1000.0 + self.next_id})
        self.next_id += 1

    def append(self, note, actor=ACTOR):
        self.events.append({
            "id": self.next_id, "work_item_id": LOT, "state": self.state,
            "note": note, "actor": actor,
            "created_ts": 1000.0 + self.next_id})
        self.next_id += 1

    @contextmanager
    def transaction(self):
        yield self


def event(ident, note, actor=ACTOR, state="delivered"):
    return {"id": ident, "work_item_id": LOT, "state": state,
            "note": note, "actor": actor,
            "created_ts": 1000.0 + ident}


class ReposeTest(unittest.TestCase):
    def call(self, repo, text):
        with mock.patch.object(uh.storage, "of", lambda obj: obj.storage), \
             mock.patch.object(uh.planned_waits, "lift_authority",
                               return_value=lambda who: False):
            return uh._write(repo, LOT, text, ACTOR)

    def test_same_lift_is_written_again_after_an_old_pose(self):
        # 13:57 levée identique, 13:58 pose de l'évaluateur 2.30.2 : la levée
        # doit s'inscrire à nouveau, pas être dédupliquée sur l'ancien texte.
        repo = FakeRepo([
            event(1, HOLD.replace("v2.30.2", "v2.29.3")),
            event(2, LIFT),
            event(3, HOLD),
        ])
        self.assertTrue(self.call(repo, LIFT))
        self.assertEqual(1, len(repo.notes))
        self.assertEqual(LIFT, repo.notes[0][2])
        self.assertEqual(ACTOR, repo.notes[0][3])
        self.assertEqual({}, repo.notes[0][4])

    def test_repeated_lift_without_a_new_hold_writes_nothing(self):
        # Deux VM passent la même levée : une seule note, la seconde est un
        # non-geste (le passage concurrent reste idempotent).
        repo = FakeRepo([event(1, HOLD)])
        self.assertTrue(self.call(repo, LIFT))
        self.assertFalse(self.call(repo, LIFT))
        self.assertEqual(1, len(repo.notes))

    def test_lift_after_repose_writes_again(self):
        repo = FakeRepo([event(1, HOLD)])
        self.assertTrue(self.call(repo, LIFT))
        repo.append(HOLD)
        self.assertTrue(self.call(repo, LIFT))
        self.assertEqual([LIFT, LIFT], [row[2] for row in repo.notes])

    def test_pose_is_not_repeated_while_the_hold_is_active(self):
        repo = FakeRepo([event(1, HOLD)])
        self.assertFalse(self.call(repo, HOLD))
        self.assertEqual([], repo.notes)

    def test_pose_is_written_again_after_a_lift(self):
        repo = FakeRepo([event(1, HOLD), event(2, LIFT)])
        self.assertTrue(self.call(repo, HOLD))
        self.assertEqual([HOLD], [row[2] for row in repo.notes])


if __name__ == "__main__":
    unittest.main()
