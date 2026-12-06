# SPDX-License-Identifier: AGPL-3.0-only
"""#9866 : départ de paquet dès qu'un lot est prêt, sans créneau compilé.

Le train build/beta ne lit plus de calendrier de paquet (`packets.cutoffs`) :
dès qu'un lot est admissible à la passe et qu'aucun paquet n'est en cours, un
petit paquet part. La réservation de la cible garde la règle « une seule CI de
paquet à la fois ». Un plan terminal sans promotion ne recompose pas la même
composition à chaque passe ; il attend un changement de composition, ou pour
une invalidation le rythme d'une heure du `Policy`.
"""
from datetime import datetime
from zoneinfo import ZoneInfo
import unittest
from unittest import mock

from ameesh import train
from .test_1467_train import MemoryPorts, row


def stamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Europe/Paris")).timestamp()


def admitted(lot, when="2026-10-15T10:00:00"):
    return dict(row(lot), queued_ts=stamp(when))


class ImmediatePacketTest(unittest.TestCase):
    def test_beta_policy_cannot_require_individual_lot_ci(self):
        with self.assertRaisesRegex(ValueError, "without per-lot CI"):
            train.Policy(enabled=True, ci_mode="targeted")

    def engine(self, rows, **policy):
        self.ports = MemoryPorts(rows)
        return train.Engine(self.ports, source="github.com/o/r", target="main",
                            policy=train.Policy(enabled=True, **policy))

    def test_due_is_immediate_for_an_admitted_row(self):
        policy = train.Policy(enabled=True)
        self.assertTrue(train.due([admitted(1)], stamp("2026-10-15T10:17:00"), policy))
        self.assertFalse(train.due([], stamp("2026-10-15T10:17:00"), policy))

    def test_a_ready_lot_starts_a_packet_on_the_first_pass(self):
        engine = self.engine([admitted(1)])
        result = engine.step(stamp("2026-10-15T10:17:00"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)

    def test_one_packet_ci_at_a_time_until_landing(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T10:17:00"))["plan"]
        self.assertEqual([r["work_item_id"] for r in first["members"]], [1, 2])
        # Pending CI: another pass never dispatches a second packet.
        self.assertEqual(engine.step(stamp("2026-10-15T10:18:00"))["result"], "ci")
        self.assertEqual(len(self.ports.probes), 1)
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)
        self.ports.ci_by_head[first["head"]] = "green"
        self.assertEqual(engine.step(stamp("2026-10-15T10:19:00"))["result"], "landed")
        self.assertEqual(engine.step(stamp("2026-10-15T10:19:01"))["result"], "idle")

    def test_landed_packet_starts_the_next_lot_at_once_and_excludes_its_members(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T10:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "green"
        self.assertEqual(engine.step(stamp("2026-10-15T10:05:00"))["result"], "landed")
        # The delivered rows may still be in the queue; they are not members of
        # the next packet, and a new ready lot starts it immediately.
        self.ports.rows = [admitted(1), admitted(2), admitted(3)]
        result = engine.step(stamp("2026-10-15T10:05:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [3])
        self.assertNotEqual(result["plan"]["id"], first["id"])

    def test_late_admission_and_its_dependent_wait_for_the_next_packet(self):
        now = stamp("2026-10-15T11:00:00")
        engine = self.engine([admitted(1), admitted(2, "2026-10-15T11:00:05"), admitted(3)])
        self.ports.edges = [dict(work_item_id=3, blocker_id=2, blocking=True)]
        first = engine.step(now)
        self.assertEqual(first["result"], "ci", first)
        self.assertEqual([r["work_item_id"] for r in first["plan"]["members"]], [1])
        self.ports.ci_by_head[first["plan"]["head"]] = "green"
        self.assertEqual(engine.step(now + 2)["result"], "landed")
        # #2 is not admissible yet, and its dependent cannot compose without it.
        self.assertEqual(engine.step(now + 3)["result"], "idle")
        result = engine.step(now + 6)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [2, 3])

    def test_pending_packet_survives_restart_without_second_dispatch(self):
        first_at = stamp("2026-10-15T11:00:00")
        engine = self.engine([admitted(1, "2026-10-15T10:00:00")])
        original = engine.step(first_at)["plan"]
        late = admitted(2, "2026-10-15T11:00:05")
        self.ports.rows.append(late)
        self.ports.held = False           # the previous process died
        resumed = train.Engine(self.ports, source=engine.source,
                               target=engine.target, policy=engine.policy)
        result = resumed.step(stamp("2026-10-15T11:00:10"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual(result["plan"], original)
        self.assertEqual(len(self.ports.probes), 1)
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)
        self.ports.ci_by_head[original["head"]] = "green"
        self.assertEqual(resumed.step(stamp("2026-10-15T11:00:11"))["result"], "landed")
        self.ports.rows = [late]
        result = resumed.step(stamp("2026-10-15T11:00:12"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [2])
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 2)

    def test_invalidated_packet_chains_only_when_its_composition_changed(self):
        engine = self.engine([admitted(1), admitted(2)])
        self.ports.published = lambda plan: ""
        self.ports.publish = mock.Mock(side_effect=train.PublicationRefused(
            "full-suite source differs from audited CI contract"))
        outcome = engine.step(stamp("2026-10-15T12:00:00"))
        self.assertEqual(outcome["result"], "invalidated", outcome)
        # Same composition: the plan would be refused identically, no loop.
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:01"))["result"], "idle")
        # A member leaves (the faulty lot is withdrawn): the remaining lots are
        # due at once, without waiting for a packet slot.
        self.ports.rows = [admitted(1)]
        self.ports.publish = lambda plan, epoch: self.ports.effects.append(
            ("publish", plan["head"]))
        result = engine.step(stamp("2026-10-15T12:00:02"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_invalidated_plan_is_retried_after_the_policy_rhythm(self):
        """Sans créneau, une cause transitoire ne laisse pas le train endormi."""
        engine = self.engine([admitted(1)])
        self.ports.published = lambda plan: ""
        self.ports.publish = mock.Mock(side_effect=train.PublicationRefused(
            "full-suite source differs from audited CI contract"))
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:00"))["result"], "invalidated")
        self.assertEqual(engine.step(stamp("2026-10-15T12:30:00"))["result"], "idle")
        self.ports.publish = lambda plan, epoch: self.ports.effects.append(
            ("publish", plan["head"]))
        result = engine.step(stamp("2026-10-15T13:00:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_invalidated_plan_ignores_a_dependency_blocked_lot(self):
        """#8304 B P1 (#234582) : un lot de file jamais composable (prérequis
        ouvert) ne rend pas la composition « nouvelle » à chaque passe."""
        engine = self.engine([admitted(1), admitted(2), admitted(3)])
        # #3 depends on a merged lot outside the queue: `ordered` drops it.
        self.ports.edges = [dict(work_item_id=3, blocker_id=99, blocking=True)]
        self.ports.published = lambda plan: ""
        self.ports.publish = mock.Mock(side_effect=train.PublicationRefused(
            "full-suite source differs from audited CI contract"))
        outcome = engine.step(stamp("2026-10-15T12:00:00"))
        self.assertEqual(outcome["result"], "invalidated", outcome)
        self.assertEqual([r["work_item_id"] for r in outcome["plan"]["members"]],
                         [1, 2])
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:01"))["result"], "idle")
        self.assertEqual(self.ports.publish.call_count, 1)

    def test_invalidated_plan_ignores_a_composition_deferred_lot(self):
        """#8304 B P1 (#234582) : un lot reporté par la composition fait
        partie des entrées du plan invalidé ; il ne relance pas la même
        composition à chaque passe."""
        engine = self.engine([admitted(1), admitted(2), admitted(3)])
        compose = self.ports.compose

        def defer_three(base, rows, nonce, sync=None):
            culprit = next((r for r in rows if r["work_item_id"] == 3), None)
            if culprit is not None:
                raise train.MemberDeferred(culprit, "incompatible context")
            return compose(base, rows, nonce, sync=sync)

        self.ports.compose = defer_three
        self.ports.published = lambda plan: ""
        self.ports.publish = mock.Mock(side_effect=train.PublicationRefused(
            "full-suite source differs from audited CI contract"))
        outcome = engine.step(stamp("2026-10-15T12:00:00"))
        self.assertEqual(outcome["result"], "invalidated", outcome)
        self.assertEqual([r["work_item_id"] for r in outcome["plan"]["members"]],
                         [1, 2])
        self.assertEqual([r["work_item_id"] for r in self.ports.document["deferred"]],
                         [3])
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:01"))["result"], "idle")
        self.assertEqual(self.ports.publish.call_count, 1)

    def test_an_empty_composition_is_not_retried_identically(self):
        engine = self.engine([admitted(1)])
        compose = self.ports.compose

        def defer_one(base, rows, nonce, sync=None):
            raise train.MemberDeferred(rows[0], "incompatible context")

        self.ports.compose = defer_one
        outcome = engine.step(stamp("2026-10-15T12:00:00"))
        self.assertEqual(outcome["result"], "empty", outcome)
        self.assertEqual(self.ports.document["phase"], "empty")
        self.assertEqual(self.ports.document["deferred"][0]["work_item_id"], 1)
        # Unchanged empty composition: no loop, no new composition attempt.
        probes = len(self.ports.probes)
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:01"))["result"], "idle")
        self.assertEqual(len(self.ports.probes), probes)
        # A new ready lot changes the composition and starts it.
        self.ports.compose = compose
        self.ports.rows.append(admitted(2))
        result = engine.step(stamp("2026-10-15T12:00:02"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1, 2])

    def test_an_empty_plan_retries_the_same_composition_after_the_interval(self):
        """B impl-11/impl-12 #9866 : un report transitoire qui vide la
        composition ne doit pas endormir le train pour toujours."""
        engine = self.engine([admitted(1)])
        compose = self.ports.compose
        attempts = []

        def defer_one(base, rows, nonce, sync=None):
            attempts.append(1)
            raise train.MemberDeferred(rows[0], "incompatible context")

        self.ports.compose = defer_one
        start = stamp("2026-10-15T12:00:00")
        self.assertEqual(engine.step(start)["result"], "empty")
        self.assertEqual(engine.step(start + 3599)["result"], "idle")
        self.assertEqual(len(attempts), 1, "composition retried before the bound")
        # Même composition, cause transitoire réparée : la borne d'une heure
        # relance la composition identique au lieu d'attendre un nouveau lot.
        self.ports.compose = compose
        result = engine.step(start + 3600)
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_red_packet_pauses_without_any_diagnostic_or_second_ci(self):
        engine = self.engine([admitted(1), admitted(2)])
        result = engine.step(stamp("2026-10-15T11:00:00"))
        self.ports.ci_by_head[result["plan"]["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.assertEqual(engine.step(stamp("2026-10-15T23:00:00"))["result"], "paused")
        self.assertEqual(len(self.ports.probes), 1)
        self.assertEqual([e[0] for e in self.ports.effects], ["publish", "ci"])
        self.assertTrue(self.ports.notices)

    def test_withdrawn_packet_drains_its_ci_before_the_next_packet(self):
        engine = self.engine([admitted(1)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.rows = [admitted(2, "2026-10-15T11:01:00")]
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "refused")
        self.assertEqual(self.ports.document["phase"], "draining")
        self.assertTrue(self.ports.held)
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:00"))["result"], "draining")
        self.assertEqual(len(self.ports.probes), 1)
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)
        original = self.ports.ci
        self.ports.ci = lambda plan: dict(head="f" * 40, tree=plan["tree"],
                                         status="green", complete=True)
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:00"))["result"], "refused")
        self.assertEqual(self.ports.document["phase"], "draining")
        self.assertTrue(self.ports.held)
        self.ports.ci = original
        self.ports.ci_by_head[first["head"]] = "green"
        result = engine.step(stamp("2026-10-15T12:00:01"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertFalse(self.ports.held)
        self.assertEqual(len(self.ports.probes), 1)
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)
        result = engine.step(stamp("2026-10-15T12:00:02"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [2])
        self.assertNotEqual(result["plan"]["id"], first["id"])
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 2)

    def test_publication_refusal_keeps_the_target_free_and_retries_after_the_rhythm(self):
        """#8175 : le bail est rendu ; la même composition n'est pas rejouée en
        boucle, elle est retentée au bout du rythme d'une heure."""
        engine = self.engine([admitted(1)])
        self.ports.published = lambda plan: ""   # aucune référence distante
        self.ports.publish = mock.Mock(side_effect=train.PublicationRefused(
            "full-suite source differs from audited CI contract"))
        outcome = engine.step(stamp("2026-10-15T12:00:00"))
        self.assertEqual(outcome["result"], "invalidated", outcome)
        self.assertFalse(self.ports.held)
        self.assertEqual(self.ports.document["phase"], "invalidated")
        self.assertIsNone(self.ports.document.get("recompose"))
        self.assertEqual(engine.step(stamp("2026-10-15T12:00:01"))["result"], "idle")
        # La tête n'a pas bougé, mais la même composition est retentée une
        # heure après le départ du plan.
        self.ports.publish = lambda plan, epoch: self.ports.effects.append(
            ("publish", plan["head"]))
        result = engine.step(stamp("2026-10-15T13:00:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])


class PausedRecoveryTest(unittest.TestCase):
    """#8096 : la pause et son invalidation, sans calendrier."""

    def engine(self, rows):
        self.ports = MemoryPorts(rows)
        return train.Engine(self.ports, source="github.com/o/r", target="main",
                            policy=train.Policy(enabled=True))

    def test_8096_paused_plan_invalidates_when_a_proven_culprit_leaves(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.document["diagnosis"] = {"attribution": {
            "status": "proven", "candidates": [], "proven_lots": [{"work_item_id": 2}]}}
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:10:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(result["invalidated"]["members"], [2])
        self.assertEqual(result["invalidated"]["previous_phase"], "paused")
        self.assertFalse(self.ports.held)
        result = engine.step(stamp("2026-10-15T11:10:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])
        self.assertNotEqual(result["plan"]["id"], first["id"])
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 2)

    def test_8096_a_complete_declaration_attributes_the_removal(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.faults = {2}
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:10:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(result["invalidated"]["members"], [2])
        result = engine.step(stamp("2026-10-15T11:10:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_8096_a_pass_before_the_complete_declaration_keeps_the_pause(self):
        engine = self.engine([admitted(1), admitted(2), admitted(3)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.rows = [admitted(1), admitted(3)]
        self.assertEqual(engine.step(stamp("2026-10-15T11:10:00"))["result"], "paused")
        self.ports.faults = {2, 3}
        self.assertEqual(engine.step(stamp("2026-10-15T11:11:00"))["result"], "paused")
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:12:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(sorted(result["invalidated"]["members"]), [2, 3])
        result = engine.step(stamp("2026-10-15T11:12:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_8096_innocent_or_partial_declared_removal_keeps_the_pause(self):
        engine = self.engine([admitted(1), admitted(2), admitted(3)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.faults = {3}
        self.ports.rows = [admitted(1), admitted(3)]
        self.assertEqual(engine.step(stamp("2026-10-15T11:10:00"))["result"], "paused")
        self.ports.faults = {2, 3}
        self.assertEqual(engine.step(stamp("2026-10-15T11:11:00"))["result"], "paused")
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:12:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(sorted(result["invalidated"]["members"]), [2, 3])
        result = engine.step(stamp("2026-10-15T11:12:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_8096_removing_an_innocent_or_part_of_the_culprits_keeps_the_pause(self):
        engine = self.engine([admitted(1), admitted(2), admitted(3)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.rows = [admitted(1), admitted(3)]
        self.assertEqual(engine.step(stamp("2026-10-15T11:10:00"))["result"], "paused")
        self.ports.document["diagnosis"] = {"attribution": {
            "status": "proven", "candidates": [],
            "proven_lots": [{"work_item_id": 2}, {"work_item_id": 3}]}}
        self.ports.rows = [admitted(1), admitted(3)]
        self.assertEqual(engine.step(stamp("2026-10-15T11:11:00"))["result"], "paused")
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:12:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(sorted(result["invalidated"]["members"]), [2, 3])
        result = engine.step(stamp("2026-10-15T11:12:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [1])

    def test_8096_a_plan_whose_members_all_left_is_invalidated_without_culprit(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.rows = []
        result = engine.step(stamp("2026-10-15T11:10:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(sorted(result["invalidated"]["members"]), [1, 2])

    def test_8096_an_isolated_singleton_red_names_its_culprit(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        plan = self.ports.document["plan"]
        plan["diagnostic"] = True
        plan["suspects"] = [row for row in plan["members"] if row["work_item_id"] == 2]
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:10:00"))
        self.assertEqual(result["result"], "invalidated", result)
        self.assertEqual(result["invalidated"]["members"], [2])

    def test_8096_recompose_takes_a_new_freeze_admitted_after_the_pause(self):
        """B cx2 #45448: un nouveau gel après la pause n'est pas exclu."""
        engine = self.engine([admitted(1)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")
        self.ports.rows = [admitted(2, "2026-10-15T11:10:00")]
        result = engine.step(stamp("2026-10-15T11:11:00"))
        self.assertEqual(result["result"], "invalidated", result)
        result = engine.step(stamp("2026-10-15T11:11:01"))
        self.assertEqual(result["result"], "ci", result)
        self.assertEqual([r["work_item_id"] for r in result["plan"]["members"]], [2])
        self.assertNotEqual(result["plan"]["id"], first["id"])
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 2)

    def test_8096_paused_rule_never_recomposes_over_a_running_packet_ci(self):
        """Un plan qui a déjà sa CI ne se recompose pas : il draine d'abord."""
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.rows = [admitted(1)]
        result = engine.step(stamp("2026-10-15T11:05:00"))
        self.assertEqual(result["result"], "refused", result)
        self.assertEqual(self.ports.document["phase"], "draining")
        self.assertEqual(self.ports.document["plan"]["id"], first["id"])
        self.assertEqual(len(self.ports.probes), 1)
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)
        self.assertEqual(engine.step(stamp("2026-10-15T11:06:00"))["result"], "draining")
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:07:00"))["result"], "invalidated")
        self.assertNotIn("promote", [e[0] for e in self.ports.effects])
        self.assertEqual([e[0] for e in self.ports.effects].count("ci"), 1)

    def test_8096_unreadable_members_keep_the_paused_train_fail_closed(self):
        engine = self.engine([admitted(1), admitted(2)])
        first = engine.step(stamp("2026-10-15T11:00:00"))["plan"]
        self.ports.ci_by_head[first["head"]] = "red"
        self.assertEqual(engine.step(stamp("2026-10-15T11:05:00"))["result"], "paused")

        def unreadable():
            raise train.TrainError("connection closed")

        self.ports.entries = unreadable
        self.assertEqual(engine.step(stamp("2026-10-15T11:10:00"))["result"], "paused")
        self.assertEqual(self.ports.document["phase"], "paused")
        self.ports.entries = None
        self.assertEqual(engine.step(stamp("2026-10-15T11:11:00"))["result"], "paused")
        self.assertEqual(self.ports.document["phase"], "paused")


if __name__ == "__main__":
    unittest.main()
