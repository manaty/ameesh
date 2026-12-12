# SPDX-License-Identifier: AGPL-3.0-only
"""#10333 : un lot en file que la passe ne compose pas est nommé.

Le rapport (nexlink #10313) : passe du train en phase `empty`, plan vide,
`enrollment_deferred` ne listait que les refus d'inscription ; le report de
composition du lot n'était lisible que dans `selection`, que `train_cli show`
n'affiche pas, et rien n'était noté au lot. Le pilote a attendu ~1 h 40.
"""
import unittest

from ameesh import train, train_runtime
from .test_1467_train import MemoryPorts, row

GAP = ("migration supabase/migrations/832_x.sql: number 832 leaves a gap after "
       "develop (829), missing 830: renumber, reserve, freeze again")


class ReportNommeTest(unittest.TestCase):

    def make(self, rows, refused, noted=False):
        self.ports = MemoryPorts(rows)
        self.notes = []
        self.ports.note_deferred = lambda r, reason: self.notes.append(
            (r["work_item_id"], reason)) or ""
        original = self.ports.compose

        def compose(base, members, nonce, sync=None):
            bad = [r for r in members if r["work_item_id"] in refused]
            if bad:
                deferred = train.MemberDeferred(bad[0], GAP)
                deferred.noted = noted
                raise deferred
            return original(base, members, nonce, sync=sync)

        self.ports.compose = compose
        self.engine = train.Engine(self.ports, source="github.com/o/r", target="main",
                                   policy=train.Policy(enabled=True, build_beta=False))

    def test_empty_pass_names_the_deferred_lot_and_notes_it(self):
        self.make([row(1)], refused={1})
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "empty", result)
        listed = self.ports.document["enrollment_deferred"]
        self.assertEqual([r["lot"] for r in listed], [1])
        self.assertEqual(listed[0]["reason"], GAP)
        self.assertEqual(listed[0]["stage"], "composition")
        self.assertEqual(listed[0]["frozen_sha"], row(1)["frozen_sha"])
        self.assertEqual(self.notes, [(1, "deferred at composition: " + GAP)])
        self.assertIn("train member deferred at composition: " + GAP,
                      self.ports.notices)

    def test_a_deferral_already_noted_by_the_runtime_is_not_noted_twice(self):
        # la qualification (train_runtime) note déjà le refus au lot ; la
        # ligne du document reste écrite, la note n'est pas répétée
        self.make([row(1), row(2)], refused={1}, noted=True)
        self.ports.edges = [dict(work_item_id=2, blocker_id=1, blocking=True)]
        self.engine.step(3600)
        self.assertEqual([r["lot"] for r in self.ports.document["enrollment_deferred"]],
                         [1, 2])
        self.assertEqual([lot for lot, _ in self.notes], [2])

    def test_dependents_are_named_with_their_blocker(self):
        self.make([row(1), row(2), row(3)], refused={1})
        self.ports.edges = [dict(work_item_id=2, blocker_id=1, blocking=True)]
        self.engine.step(3600)
        listed = {r["lot"]: r["reason"]
                  for r in self.ports.document["enrollment_deferred"]}
        self.assertEqual(sorted(listed), [1, 2])
        self.assertEqual(listed[2], "depends on deferred #1: " + GAP)
        self.assertEqual(sorted(lot for lot, _ in self.notes), [1, 2])

    def test_next_composition_rereads_the_previous_deferrals(self):
        self.make([row(1)], refused={1})
        self.engine.step(3600)
        self.assertEqual([r["lot"] for r in self.ports.document["enrollment_deferred"]], [1])
        # Lot 1 renuméroté : la composition suivante le prend, sa ligne tombe.
        self.ports.compose = MemoryPorts.compose.__get__(self.ports)
        result = self.engine.step(3600 + 7200)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(self.ports.document["enrollment_deferred"], [])

    def test_enrollment_record_keeps_the_composition_deferrals(self):
        class Ledger:
            key, owner = "k", "o"

            def __init__(self, state):
                self.state = state

            def load(self):
                return self.state

            def save(self, state, expected, epoch):
                self.state = state
                return state

        kept = dict(lot=1, reason=GAP, stage="composition")
        stale = dict(lot=3, reason="old enrollment refusal")
        runtime = train_runtime.Runtime.__new__(train_runtime.Runtime)
        runtime.ledger = Ledger(dict(phase="empty", revision=4,
                                     enrollment_deferred=[kept, stale]))
        runtime.notify = lambda *a: None
        runtime._record_enrollment([dict(work_item_id=2, reason="freeze withdrawn")], 1)
        listed = runtime.ledger.state["enrollment_deferred"]
        self.assertEqual([r["lot"] for r in listed], [2, 1])
        self.assertEqual(listed[1], kept)


if __name__ == "__main__":
    unittest.main()
