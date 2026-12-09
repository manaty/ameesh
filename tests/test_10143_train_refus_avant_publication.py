# SPDX-License-Identifier: AGPL-3.0-only
"""#10143 : un refus d'admission avant publication ne bloque plus le train.

Le rapport (nexlink, plan 175c79a9) : la requalification d'avant publication
de #6625 dépassait le budget de lecture d'auteurs (300 s). Le refus d'un seul
membre faisait passer le plan entier en `draining` alors que rien n'était
publié : aucune CI ne pouvait venir, la cible restait réservée jusqu'à un
abandon manuel. Deux gardes :

1. un `MemberDeferred` d'avant publication retire ce membre (et ses
   dépendants) et recompose, comme le report de composition ;
2. tout autre refus d'un plan jamais publié et sans feu le termine dans la
   même passe, sans attendre une passe qui peut venir une heure plus tard.

Une référence publiée (ou illisible) garde le plan immuable.
"""
import unittest

from ameesh import train
from .test_1467_train import MemoryPorts, row


class RefusAvantPublicationTest(unittest.TestCase):

    def make(self, rows, published=""):
        self.ports = MemoryPorts(rows)
        self.ports.published = (published if callable(published)
                                else (lambda plan: published))
        self.notes = []
        self.ports.note_deferred = lambda r, reason: self.notes.append(
            (r["work_item_id"], reason)) or ""
        self.engine = train.Engine(self.ports, source="github.com/o/r", target="main",
                                   policy=train.Policy(enabled=True, build_beta=False))

    def refuse_at_publication(self, lot, exc_factory):
        """La composition qualifie ; la requalification suivante refuse `lot`."""
        original = self.ports.qualify
        calls = {"n": 0}

        def qualify(rows, base, mode):
            calls["n"] += 1
            if calls["n"] == 2:
                bad = [r for r in rows if r["work_item_id"] == lot]
                if bad:
                    raise exc_factory(bad[0])
            return original(rows, base, mode)

        self.ports.qualify = qualify

    @staticmethod
    def sweep(r):
        return train.MemberDeferred(r, "admission #%s frozen=%s: lecture d'auteurs non "
                                    "concluante: the authorship sweep exceeded 300 s at "
                                    "step git show" % (r["work_item_id"], r["frozen_sha"][:12]))

    def test_unpublished_plan_drops_the_refused_member_and_recomposes(self):
        self.make([row(1), row(2)])
        self.refuse_at_publication(1, self.sweep)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "deferred", result)
        self.assertTrue(result["recheck"])
        state = self.ports.document
        self.assertEqual(state["phase"], "publishing")
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [2])
        self.assertEqual([r["work_item_id"] for r in state["deferred"]], [1])
        self.assertEqual(tuple(state["selection"][-1]["admission"]), train.identity(row(1)))
        self.assertIn("authorship sweep", state["selection"][-1]["reason"])
        self.assertTrue(self.ports.held)
        self.assertEqual(self.ports.effects, [])
        self.assertEqual([lot for lot, _ in self.notes], [1])
        self.assertNotIn("quarantine", [e[0] for e in self.ports.effects])
        # La passe suivante publie le paquet réduit et lance sa CI.
        result = self.engine.step(3601)
        self.assertEqual(result["result"], "ci", result)
        head = self.ports.document["plan"]["head"]
        self.assertEqual(self.ports.effects, [("publish", head), ("ci", head)])

    def test_dependents_of_the_refused_member_leave_with_it(self):
        self.make([row(1), row(2), row(3)])
        self.ports.edges = [dict(work_item_id=2, blocker_id=1, blocking=True)]
        self.refuse_at_publication(1, self.sweep)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "deferred", result)
        state = self.ports.document
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [3])
        self.assertEqual(sorted(r["work_item_id"] for r in state["deferred"]), [1, 2])

    def test_a_single_refused_member_empties_the_plan_and_frees_the_target(self):
        self.make([row(1)])
        self.refuse_at_publication(1, self.sweep)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "empty", result)
        self.assertEqual(self.ports.document["phase"], "empty")
        self.assertFalse(self.ports.held)
        self.assertEqual(self.ports.effects, [])

    def test_a_published_plan_is_never_shrunk(self):
        self.make([row(1), row(2)], published=lambda plan: plan["head"])
        self.refuse_at_publication(1, self.sweep)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "refused", result)
        state = self.ports.document
        self.assertEqual(state["phase"], "draining")
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [1, 2])
        self.assertTrue(self.ports.held)

    def test_an_unreadable_publication_keeps_the_plan(self):
        def unreadable(plan):
            raise train.TrainError("forge unreadable")
        self.make([row(1), row(2)], published=unreadable)
        self.refuse_at_publication(1, self.sweep)
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "refused", result)
        self.assertEqual(self.ports.document["phase"], "draining")
        self.assertTrue(self.ports.held)

    def test_a_fired_plan_is_never_proven_unpublished(self):
        self.make([row(1)])
        self.assertTrue(self.engine._never_published({"plan": {}, "fire": None}))
        self.assertFalse(self.engine._never_published({"plan": {}, "fire": {"id": 9}}))

    def test_another_refusal_of_an_unpublished_plan_ends_it_at_once(self):
        self.make([row(1), row(2)])
        self.refuse_at_publication(
            1, lambda r: train.TrainError("admission evidence changed before train effect"))
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "invalidated", result)
        state = self.ports.document
        self.assertEqual(state["phase"], "invalidated")
        self.assertEqual(state["diagnosis"]["stage"], "publication")
        self.assertIn("never published", state["error"])
        self.assertFalse(self.ports.held)
        self.assertEqual(self.ports.effects, [])

    def test_publish_port_refusal_shrinks_the_same_way(self):
        # La requalification relue par le port juste avant son push.
        self.make([row(1), row(2)])
        original = self.ports.publish
        calls = {"n": 0}

        def publish(plan, epoch):
            calls["n"] += 1
            if calls["n"] == 1:
                raise self.sweep(plan["members"][0])
            return original(plan, epoch)

        self.ports.publish = publish
        result = self.engine.step(3600)
        self.assertEqual(result["result"], "deferred", result)
        state = self.ports.document
        self.assertNotIn("publication_uncertain", state)
        self.assertEqual([r["work_item_id"] for r in state["plan"]["members"]], [2])


if __name__ == "__main__":
    unittest.main()
