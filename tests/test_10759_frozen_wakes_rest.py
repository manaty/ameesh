# SPDX-License-Identifier: AGPL-3.0-only
"""#10759 — un réveil échu différé par une attente humaine (#8285) ne retient
plus l'hôte (#9961), sans jamais perdre la reprise.

Constat AG2 du 18/12 : #5465 et #7647 (retenue owner) et #10729 (décision en
attente) ont des réveils échus que le runner non médié diffère jusqu'à la
réponse, la levée ou un plafond de 24 h. `host_idle.wake_holds` retenait toute
échéance passée et l'agrégat `actionable_lots` comptait ces lots, `release_check`
les citait et le rappel central (`wake_due`, `elected_wake_due`) pouvait
rallumer une VM arrêtée pour un réveil qui serait aussitôt reporté.

La règle #10759 est partagée par la projection, `release_check`, le rappel
central et le runner (`planned_waits`): un réveil **échu** d'un lot ouvert,
positivement reconnu différé par une porte humaine (`human_gate`) et encore
dans les 24 h du plafond #8285, ne retient plus l'hôte. Tout le reste garde
#9961 : réveil futur ou proche, autre retenue, travail réel, lecture
incertaine, chemin médié. Dès que la porte se ferme (réponse, levée), que le
plafond est atteint ou que la lecture doute, le réveil redevient un motif de
réveil/retention : la reprise est garantie même VM arrêtée.
"""
from __future__ import annotations

import dataclasses
import time
import unittest
from unittest import mock

from ameesh import config, decisions, host_idle, host_release, planned_waits, registry, storage, vm_adapter, work
from ameesh.runner import AgentWorker

from .support import PgTestCase

NOW = 1_796_700_000.0
AG2 = "ameesh-agents-2"
IDLE = 1800.0
GATE_OWNER = {"what": "hold", "executor": "owner", "gesture": "login web",
              "by": "human:owner"}
GATE_DECISION = {"what": "decision", "executor": "human:owner", "gesture": "decision #9"}


def reading(**extra):
    return dict(dict(sampled_ts=NOW, turns_in_progress=0, cpu_count=8,
                     mem_total_bytes=16000, mem_available_bytes=12000,
                     app_cpu=0.25,
                     cgroup={"container": False, "limits_readable": True}), **extra)


def quiet_history():
    return [reading(sampled_ts=t) for t in range(int(NOW) - 2400, int(NOW) + 1, 60)]


def agent(name="cx1", **over):
    row = dict(name=name, host=AG2, admitted_hosts=[AG2], releve="hote",
               mode="execute", status="idle", actionable_lots=0, unread=0,
               lease_live=False, turn_started_ts=None, session_lot_state=None,
               status_since_ts=NOW - 3600, last_turn_ts=NOW - 3600)
    row.update(over)
    return row


def lot(wake_ts, *, ident=5465, state="build", assignee="cx1", **over):
    # Forme réelle de la projection réduite `work.activity` (#56207) : le
    # type, la date planifiée et les revendications sont toujours présents.
    row = dict(id=ident, state=state, assignee=assignee, title="lot",
               type="evolution", planned_start=None, wake_ts=wake_ts,
               wake_claim_ts=None, external_claim_session=None,
               updated_ts=NOW - 4000)
    row.update(over)
    return row


def control(**over):
    row = dict(host=AG2, mode="draining", automatic=True, claims_open=False,
               return_requested_ts=None, return_ts=None)
    row.update(over)
    return row


class FrozenGateRuleTest(unittest.TestCase):
    """Le prédicat pur : porte humaine, échéance échue, plafond, médié."""

    def test_owner_hold_and_pending_decision_freeze_a_due_wake(self):
        due = NOW - 600
        hold = {"human:owner": {"note": "hold: attente owner : login web",
                                "by": "human:owner", "since": NOW - 7200}}
        gate = planned_waits.wake_frozen_gate(
            lot(due), hold, (), now=NOW)
        self.assertEqual(gate, GATE_OWNER)
        request = {"id": 9, "lot": 5465, "owner": "human:owner", "due_ts": NOW + 60}
        gate = planned_waits.wake_frozen_gate(lot(due), {}, [request], now=NOW)
        self.assertEqual(gate, GATE_DECISION)
        self.assertEqual(
            planned_waits.frozen_wake_gates(
                [lot(due)], {5465: hold}, (), now=NOW, executors=()),
            {5465: GATE_OWNER})

    def test_only_due_wakes_within_the_cap_are_frozen(self):
        hold = {"human:owner": {"note": "hold: attente owner : login web",
                                "by": "human:owner", "since": NOW - 7200}}
        # future wake: #9961 keeps the near deadline
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(NOW + 60), hold, (), now=NOW))
        # cap reached: the runner delivers, #9961 holds again
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S), hold, (), now=NOW))
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S - 1), hold, (), now=NOW))
        # just inside the cap is still frozen
        self.assertIsNotNone(planned_waits.wake_frozen_gate(
            lot(NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S + 1), hold, (), now=NOW))

    def test_other_gestures_and_mediated_paths_never_freeze(self):
        due = NOW - 600
        other = {"x": {"note": "hold: attente externe : revue Apple", "since": NOW - 60}}
        self.assertIsNone(planned_waits.wake_frozen_gate(lot(due), other, (), now=NOW))
        ordinary = {"cx1": {"note": "hold: pause locale", "since": NOW - 60}}
        self.assertIsNone(planned_waits.wake_frozen_gate(lot(due), ordinary, (), now=NOW))
        hold = {"human:owner": {"note": "hold: attente owner : login web",
                                "by": "human:owner", "since": NOW - 60}}
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(due), hold, (), now=NOW, mediated=True))
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(due, state="closed"), hold, (), now=NOW))

    def test_claimed_wakes_keep_9961(self):
        due = NOW - 600
        hold = {"human:owner": {"note": "hold: attente owner : login web",
                                "by": "human:owner", "since": NOW - 7200}}
        # bail de livraison vivant : le réveil est revendiqué, pas différé
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(due, wake_claim_ts=NOW - 60), hold, (), now=NOW))
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(due, wake_claim_ts=NOW - planned_waits.WAKE_CLAIM_LIVE_S),
            hold, (), now=NOW))
        self.assertEqual(
            planned_waits.frozen_wake_gates(
                [lot(due, wake_claim_ts=NOW - 60)], {5465: hold}, (),
                now=NOW, executors=()),
            {})
        # bail expiré : livraison abandonnée, pas un détenteur ; le gel reprend
        self.assertEqual(planned_waits.wake_frozen_gate(
            lot(due, wake_claim_ts=NOW - planned_waits.WAKE_CLAIM_LIVE_S - 1),
            hold, (), now=NOW), GATE_OWNER)
        # prise externe (`ameesh work claim`) : revendication en cours aussi
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(due, external_claim_session="BG"), hold, (), now=NOW))
        # timestamp illisible : doute, #9961 garde la retenue
        self.assertIsNone(planned_waits.wake_frozen_gate(
            lot(due, wake_claim_ts="illisible"), hold, (), now=NOW))

    def test_24h_constant_matches_the_runner(self):
        self.assertEqual(planned_waits.FROZEN_WAKE_MAX_DEFER_S,
                         AgentWorker.FROZEN_WAKE_MAX_DEFER_S)
        self.assertEqual(planned_waits.WAKE_CLAIM_LIVE_S,
                         AgentWorker.WAKE_CLAIM_TTL)

    def test_shared_backstop_rule_and_actionable_contribution(self):
        due = NOW - 60
        self.assertEqual(planned_waits.frozen_until(lot(due)),
                         due + planned_waits.FROZEN_WAKE_MAX_DEFER_S)
        self.assertIsNone(planned_waits.frozen_until(lot(None)))
        self.assertFalse(planned_waits.frozen_beyond(
            lot(due), due + planned_waits.FROZEN_WAKE_MAX_DEFER_S))
        self.assertTrue(planned_waits.frozen_beyond(
            lot(due), due + planned_waits.FROZEN_WAKE_MAX_DEFER_S - 1))
        self.assertIsNone(planned_waits.frozen_until(lot("illisible")))
        # Same reading as the `ac` lateral of operations.listing, conservative
        # on anything it cannot prove contributes.
        self.assertTrue(planned_waits.actionable_contribution(lot(due), now=NOW))
        self.assertTrue(planned_waits.actionable_contribution(lot(None), now=NOW))
        self.assertFalse(planned_waits.actionable_contribution(
            lot(NOW + 60), now=NOW))
        self.assertFalse(planned_waits.actionable_contribution(
            lot(due, type="follow-up"), now=NOW))
        self.assertFalse(planned_waits.actionable_contribution(
            lot(due, state="qa"), now=NOW))
        self.assertFalse(planned_waits.actionable_contribution(
            lot(due, planned_start="2999-01-01"), now=NOW))
        self.assertFalse(planned_waits.actionable_contribution(
            lot(due, planned_start="illisible"), now=NOW))
        self.assertFalse(planned_waits.actionable_contribution(
            lot("illisible"), now=NOW))
        # #56207 : un champ absent de la projection est un doute, jamais une
        # preuve de contribution (l'ancienne réduction qa/planifiée masquait
        # une autre action).
        for missing in ("type", "planned_start", "wake_ts"):
            with self.subTest(missing=missing):
                partial = lot(due)
                partial.pop(missing)
                self.assertFalse(planned_waits.actionable_contribution(
                    partial, now=NOW))


class ProjectionTest(unittest.TestCase):
    """`host_idle.project` et la lecture `snapshot` (période calme)."""

    def project(self, lots, *, agents=None, **kw):
        return host_idle.project(
            reading(), quiet_history(),
            [agent()] if agents is None else agents, lots, now=NOW, **kw)

    def test_frozen_wakes_no_longer_hold_the_host(self):
        frozen_lot = lot(NOW - 3600, ident=5465)
        # crowded aggregate: the frozen lot contributed 1 to actionable_lots
        out = self.project([frozen_lot], agents=[agent(actionable_lots=1)],
                           frozen_lots={5465})
        self.assertEqual(out["state"], "idle", out)
        self.assertEqual(out["idle_since"], int(NOW) - 2400)
        # without the positive gate reading (#9961 / doubt), it still holds
        self.assertEqual(self.project([frozen_lot],
                                      agents=[agent(actionable_lots=1)])["state"],
                         "busy")
        # an extra real actionable lot still holds the host
        self.assertEqual(self.project([frozen_lot],
                                      agents=[agent(actionable_lots=2)],
                                      frozen_lots={5465})["state"], "busy")
        # a future wake on the same lot is not covered by frozen_lots
        future = lot(NOW + 60, ident=5465)
        self.assertEqual(self.project([future], agents=[agent()],
                                      frozen_lots={5465})["state"], "busy")

    def test_frozen_session_lease_and_other_work(self):
        frozen_lot = lot(NOW - 3600, ident=5465)
        row = agent(lease_live=True, session_work_item="5465",
                    session_lot_state="build", actionable_lots=1)
        out = self.project([frozen_lot], agents=[row], frozen_lots={5465})
        self.assertEqual(out["state"], "idle")
        self.assertEqual(out["leases"], 0)
        # a running turn or active mail is real work, gate or not
        self.assertEqual(self.project([frozen_lot],
                                      agents=[dict(row, status="running")],
                                      frozen_lots={5465})["state"], "busy")
        self.assertEqual(self.project([frozen_lot],
                                      agents=[dict(row, unread=1)],
                                      frozen_lots={5465})["state"], "busy")
        # #10763 supersedes the old _hold_blocks reading for an active hold:
        # within the 24 h backstop an expired wake is a poll and the lot stays
        # parked (idle); only a live claim or the backstop inside the horizon
        # turns it back into real work (#10759 keeps that rule).
        hold = {5465: {"by": "cx1", "since": NOW - 7200}}
        self.assertEqual(self.project([frozen_lot], agents=[row], holds=hold)["state"],
                         "idle")
        claimed = lot(NOW - 3600, ident=5465, wake_claim_ts=NOW - 60)
        self.assertEqual(self.project([claimed], agents=[row], holds=hold)["state"],
                         "busy")
        beyond = lot(NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S - 60, ident=5465)
        self.assertEqual(self.project([beyond], agents=[row], holds=hold)["state"],
                         "busy")

    def test_frozen_wake_backstop_inside_horizon_keeps_9961(self):
        for remaining, expected in ((60, "busy"), (1800, "busy"),
                                    (1801, "idle"), (3600, "idle"),
                                    (20000, "idle")):
            with self.subTest(remaining=remaining):
                frozen_lot = lot(
                    NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S + remaining)
                out = self.project([frozen_lot],
                                   agents=[agent(actionable_lots=1)],
                                   frozen_lots={5465})
                self.assertEqual(out["state"], expected, out)

    def test_non_contributing_frozen_lot_keeps_other_work_visible(self):
        # A frozen follow-up, a QA lot or a future-planned lot does not
        # contribute to actionable_lots (operations.listing `ac`); it must not
        # subtract the 1 that corresponds to another due lot or a due review.
        cases = (lot(NOW - 3600, ident=5465, type="follow-up"),
                 lot(NOW - 3600, ident=5465, state="qa"),
                 lot(NOW - 3600, ident=5465, planned_start="2999-01-01"))
        for frozen_lot in cases:
            with self.subTest(lot=frozen_lot):
                out = self.project([frozen_lot],
                                   agents=[agent(actionable_lots=1)],
                                   frozen_lots={5465})
                self.assertEqual(out["state"], "busy", out)
                out = self.project([frozen_lot],
                                   agents=[agent(actionable_lots=0)],
                                   frozen_lots={5465})
                self.assertEqual(out["state"], "idle", out)

    def test_10672_session_only_lot_still_never_holds(self):
        session = lot(NOW - 3600, ident=10664, state="validated", assignee="other")
        out = self.project([session], session_lots={10664})
        self.assertEqual(out["state"], "idle")


class ReleaseCheckTest(unittest.TestCase):
    """`release_check` : la garde de vidange alignée sur la même porte."""

    def check(self, lots, *, frozen=None, due=None, listing=None):
        listing = [agent(actionable_lots=1)] if listing is None else listing
        if due is None:
            due = {"cx1": set()}
        return host_release.release_check(
            AG2, listing, lots, controls={}, holds={}, due=due,
            wake_until=host_release.drain_wake_until(NOW, 7200, IDLE),
            frozen=frozen, now=NOW)

    def test_frozen_wake_is_waiting_not_a_blocker(self):
        out = self.check([lot(NOW - 3600)], frozen={5465: GATE_OWNER})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["blockers"], [])
        [entry] = out["waiting"]
        self.assertEqual(entry["id"], 5465)
        self.assertEqual(entry["frozen_gate"], GATE_OWNER)
        self.assertEqual(out["return_targets"], [])
        text = host_release.release_check_text(out)
        self.assertIn("#5465", text)
        self.assertIn("réveil différé par une porte humaine", text)
        self.assertNotIn("sans retenue", text)

    def test_other_past_or_near_wakes_keep_9961(self):
        out = self.check([lot(NOW - 3600)])
        self.assertFalse(out["ok"])
        self.assertEqual([b["id"] for b in out["blockers"]], [5465])
        out = self.check([lot(NOW + 600, ident=10729)], frozen={})
        self.assertFalse(out["ok"])
        self.assertEqual([b["id"] for b in out["blockers"]], [10729])
        # a frozen dictionary only exempts the ids it names
        out = self.check([lot(NOW - 3600, ident=5466)],
                         frozen={5465: GATE_OWNER})
        self.assertFalse(out["ok"])

    def test_frozen_wake_backstop_inside_the_window_still_holds(self):
        for remaining in (60, 3600):
            with self.subTest(remaining=remaining):
                wake = NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S + remaining
                out = self.check([lot(wake)], frozen={5465: GATE_OWNER})
                self.assertFalse(out["ok"], out)
                self.assertEqual([b["id"] for b in out["blockers"]], [5465])
                self.assertNotIn("frozen_gate", out["blockers"][0])
        wake = NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S + 20000
        out = self.check([lot(wake)], frozen={5465: GATE_OWNER})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["waiting"][0]["frozen_gate"], GATE_OWNER)

    def test_non_contributing_frozen_lot_keeps_fallback_return_target(self):
        # Fallback `return_targets` (no per-agent due entry) subtracts only
        # proven contributions: a frozen follow-up or QA lot contributes zero
        # to actionable_lots=1 (another due lot or a due review) and must not
        # hide the agent that still has to be woken.
        for frozen_lot in (lot(NOW - 3600, type="follow-up"),
                           lot(NOW - 3600, state="qa"),
                           lot(NOW - 3600, planned_start="2999-01-01")):
            with self.subTest(lot=frozen_lot):
                out = self.check([frozen_lot], frozen={5465: GATE_OWNER},
                                 due={})
                self.assertFalse(out["ok"], out)
                self.assertEqual(out["return_targets"], ["cx1"])
        # A contributing frozen lot is still subtracted from the fallback.
        out = self.check([lot(NOW - 3600)], frozen={5465: GATE_OWNER}, due={})
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["return_targets"], [])

    def test_doubt_and_real_work_still_hold_the_drain(self):
        # no due map: every open lot holds, even a frozen wake (doubt)
        out = self.check([lot(NOW - 3600)], frozen={5465: GATE_OWNER}, due={})
        self.assertFalse(out["ok"])
        # the author is working now: real work holds despite the gate
        busy = [agent(actionable_lots=1, status="running")]
        out = self.check([lot(NOW - 3600)], frozen={5465: GATE_OWNER},
                         listing=busy)
        self.assertFalse(out["ok"])


class CentralWakeTest(unittest.TestCase):
    """Le rappel central : `wake_due` et le rôle élu."""

    def test_wake_due_honours_frozen_gate_and_the_backstop(self):
        row = agent()
        lots = [lot(NOW - 3600)]
        args = dict(now=NOW, horizon=900, target={})
        frozen = {5465: GATE_OWNER}
        # deferred before the cap while the gate is open
        self.assertFalse(vm_adapter.wake_due(
            AG2, control(), [row], lots, {AG2: control()}, {}, frozen=frozen,
            **args))
        # future wake inside the horizon keeps #9961 (not frozen: not due yet)
        future = [lot(NOW + 300)]
        self.assertTrue(vm_adapter.wake_due(
            AG2, control(), [row], future, {AG2: control()}, {}, frozen=frozen,
            **args))
        # cap reached: the backstop delivers, the host must come back
        late = NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S + 60
        self.assertTrue(vm_adapter.wake_due(
            AG2, control(), [row], [lot(late)], {AG2: control()}, {},
            frozen=frozen, **args))
        # gate lifted/answered: past wake is un-frozen and wakes the stopped host
        self.assertTrue(vm_adapter.wake_due(
            AG2, control(), [row], lots, {AG2: control()}, {}, frozen={},
            **args))
        # legacy callers without the frozen reading keep their old behaviour
        self.assertFalse(vm_adapter.wake_due(
            AG2, control(), [row], lots, {AG2: control()}, {}, **args))

    def test_elected_role_wake_aligns_with_the_same_rule(self):
        role = {"name": "orchestrateur", "releve": "election",
                "admitted_hosts": [AG2], "status": "idle",
                "lease_live": False, "mode": "execute", "retired_ts": None}
        lots = [lot(NOW - 3600, ident=10729, state="intake",
                    assignee="orchestrateur")]
        frozen = {10729: GATE_DECISION}
        self.assertFalse(vm_adapter.elected_wake_due(
            role, lots, now=NOW, horizon=900, frozen=frozen))
        self.assertTrue(vm_adapter.elected_wake_due(
            role, lots, now=NOW, horizon=900, frozen={}))
        late = [lot(NOW - planned_waits.FROZEN_WAKE_MAX_DEFER_S + 60,
                    ident=10729, state="intake", assignee="orchestrateur")]
        self.assertTrue(vm_adapter.elected_wake_due(
            role, late, now=NOW, horizon=900, frozen=frozen))
        # legacy call without frozen keeps its historical broad reading
        self.assertTrue(vm_adapter.elected_wake_due(
            role, lots, now=NOW, horizon=900))
        # an agent outside the gate is not woken by the frozen role lot
        other = [lot(NOW - 3600, ident=10730, state="intake",
                     assignee="cx2")]
        self.assertFalse(vm_adapter.elected_wake_due(
            role, other, now=NOW, horizon=900, frozen=frozen))


class FrozenWakesDbTest(PgTestCase):
    """La lecture groupée en base : holds, décisions, plafond, médié."""

    def setUp(self):
        super().setUp()
        self.cfg = dataclasses.replace(
            self.cfg, idle_after_s=1800, baseline_hosts=0,
            resource_interval=60, lifecycle_hooks={})
        self.db.cfg = self.cfg
        self.now = time.time()
        self._agent("cx1", host=AG2)
        self._agent("orchestrateur", host=AG2)
        self.host = AG2
        self._readings()

    def _agent(self, name, *, host):
        registry.upsert(self.db, name, harness="claude", host=host)
        self.db.execute(
            "UPDATE agent_registry SET status='idle', lease_owner=NULL,"
            " lease_expires_at=NULL, responsible=%s, team='ameesh',"
            " status_since=now()-interval '1 hour',"
            " last_turn_at=now()-interval '1 hour' WHERE name=%s",
            ("human:proprio", name))
        self.db.execute(
            "UPDATE agent_registry SET capabilities=%s::text[], roles=%s::text[]"
            " WHERE name=%s", ("{propose}", "{implementation}", name))

    def _readings(self):
        hosts = storage.of(self.db).hosts
        rows = []
        for i in range(41):
            row = hosts.record(dict(
                host=self.host, cpu_count=8, mem_total_bytes=16000,
                mem_available_bytes=12000, app_cpu=0.25,
                turns_in_progress=0,
                cgroup={"container": False, "limits_readable": True}))
            rows.append(row)
        # espace les relevés sur les 40 dernières minutes, le plus récent à now
        for i, row in enumerate(rows):
            self.db.execute(
                "UPDATE host_resources SET sampled_at = now()"
                " - make_interval(secs => %s) WHERE id = %s",
                ((len(rows) - 1 - i) * 60.0, row["id"]))

    def _lot(self, title, *, assignee="cx1", state="build",
             lot_type="evolution", planned_start=None):
        item = work.add(
            self.db, title=title, type=lot_type,
            assignee=(assignee if lot_type == "follow-up" else None),
            force="test: frozen wakes #10759")
        lot_id = item["id"]
        self.db.execute(
            "UPDATE work_items SET assignee=%s, state=%s, planned_start=%s"
            " WHERE id=%s", (assignee, state, planned_start, lot_id))
        return lot_id

    def _hold(self, lot_id, note="hold: attente owner : login web",
              actor="human:owner"):
        work.note(self.db, lot_id, note, actor=actor)

    def _wake(self, lot_id, due):
        work.schedule_wake(self.db, lot_id, due, text="relire",
                           actor="human:owner")

    def _frozen(self, lots, *, now=None, cfg=None, host=None):
        return planned_waits.frozen_wakes(
            self.db, lots, host=self.host if host is None else host,
            cfg=self.cfg if cfg is None else cfg,
            now=self.now if now is None else now,
            agents=storage.of(self.db).operations.listing())

    def _open_lot(self, lot_id):
        rows = storage.of(self.db).operations.open_lots_activity(None)
        return next(row for row in rows if int(row["id"]) == int(lot_id))

    def test_owner_hold_and_decision_freeze_due_wakes_until_released(self):
        due = self.now - 3600.0
        a = self._lot("attente owner")
        self._hold(a)
        self._wake(a, due)
        b = self._lot("décision en attente", assignee="orchestrateur",
                      state="intake")
        view = decisions.ask(self.cfg, self.db, requester="orchestrateur",
                             lot=str(b), question="C1 ?", options=["a=oui", "b=non"],
                             due_ts=self.now + 3600)
        self._wake(b, due)
        lots = [self._open_lot(a), self._open_lot(b)]
        frozen = self._frozen(lots)
        self.assertEqual(set(frozen), {a, b})
        self.assertEqual(frozen[a]["executor"], "owner")
        self.assertEqual(frozen[b]["what"], "decision")
        # the stored wake is untouched by the frozen reading
        before = self.db.query("SELECT wake_at FROM work_items WHERE id = %s", (a,))[0]
        self._frozen(lots)
        after = self.db.query("SELECT wake_at FROM work_items WHERE id = %s", (a,))[0]
        self.assertEqual(before, after)
        # early answer: lifting the owner hold releases the first wake only
        self._hold(a, "unhold: login fait")
        frozen = self._frozen(lots)
        self.assertNotIn(a, frozen)
        self.assertIn(b, frozen)
        # withdrawing the decision releases the second
        decisions.withdraw(self.cfg, self.db, view["id"],
                           requester="orchestrateur")
        self.assertEqual(self._frozen(lots), {})

    def test_other_gesture_future_wake_cap_and_mediated_keep_9961(self):
        due = self.now - 3600.0
        external = self._lot("attente externe")
        self._hold(external, "hold: attente externe : revue Apple")
        self._wake(external, due)
        self.assertEqual(self._frozen([self._open_lot(external)]), {})
        owner = self._lot("owner futur")
        self._hold(owner)
        self._wake(owner, self.now + 3600)
        self.assertEqual(self._frozen([self._open_lot(owner)]), {})
        # cap reached: #9961 takes over
        capped = self._lot("owner plafond")
        self._hold(capped)
        self._wake(capped, self.now - planned_waits.FROZEN_WAKE_MAX_DEFER_S - 1)
        self.assertEqual(self._frozen([self._open_lot(capped)]), {})
        # mediated config never freezes
        dated = self._lot("owner daté")
        self._hold(dated)
        self._wake(dated, due)
        mediated = dataclasses.replace(self.cfg, host_mediated=True)
        self.assertEqual(
            planned_waits.frozen_wakes(
                self.db, [self._open_lot(dated)], host=self.host, cfg=mediated,
                now=self.now, agents=storage.of(self.db).operations.listing()),
            {})
        # doubt: an unreadable gate read freezes nothing
        with mock.patch.object(planned_waits, "active_holds",
                               side_effect=RuntimeError("unreadable")):
            self.assertEqual(self._frozen([self._open_lot(dated)]), {})

    def _age_activity(self):
        """La période calme : plus aucun geste/activité depuis une heure."""
        self.db.execute("UPDATE work_items SET updated_at = now() - interval '1 hour'")
        self.db.execute("UPDATE work_item_events SET created_at = now() - interval '1 hour'")
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval '1 hour'")

    def _snapshot(self, *, now=None):
        now = time.time() if now is None else now
        latest = storage.of(self.db).hosts.latest(self.host)
        return host_idle.snapshot(
            self.cfg, self.db, [], {self.host: latest}, now=now,
            hosts=[self.host])[self.host]

    def _check(self, *, now=None):
        now = time.time() if now is None else now
        store = storage.of(self.db)
        listing = store.operations.listing()
        lots = store.operations.open_lots_activity(None)
        return host_release.release_check(
            self.host, listing, lots, controls={}, holds={},
            due=host_release.author_due_lots(store, listing, self.host),
            wake_until=host_release.drain_wake_until(now, 7200, IDLE),
            frozen=planned_waits.frozen_wakes(
                self.db, lots, host=self.host, cfg=self.cfg, now=now,
                agents=listing))

    def test_snapshot_rests_on_the_calm_period_then_wakes_on_early_answer(self):
        due = self.now - 3600.0
        a = self._lot("attente owner")
        self._hold(a)
        self._wake(a, due)
        b = self._lot("décision en attente", assignee="orchestrateur",
                      state="intake")
        view = decisions.ask(self.cfg, self.db, requester="orchestrateur",
                             lot=str(b), question="C1 ?", options=["a=oui", "b=non"],
                             due_ts=self.now + 3600)
        self._wake(b, due)
        self._age_activity()
        # calm period: the three #10759 wakes (here two shapes: owner hold,
        # pending decision) no longer hold the host, and its rest is computed
        fp = self._snapshot()
        self.assertEqual(fp["state"], "idle", fp)
        self.assertIsNotNone(fp["idle_since"])
        self.assertEqual(fp["unknown"], [])
        check = self._check()
        self.assertTrue(check["ok"], check)
        self.assertEqual({x["id"] for x in check["waiting"]}, {a, b})
        self.assertEqual(check["blockers"], [])
        # early answer: withdrawing the decision releases its past wake; the
        # host is held again and release_check names it, the owner hold still
        # being frozen
        decisions.withdraw(self.cfg, self.db, view["id"],
                           requester="orchestrateur")
        self._age_activity()
        fp = self._snapshot()
        self.assertEqual(fp["state"], "busy", fp)
        check = self._check()
        self.assertFalse(check["ok"])
        self.assertEqual([x["id"] for x in check["blockers"]], [b])
        # lifting the owner hold releases the last freeze: the host stays held
        # by its real past wake (#9961), and both are blockers
        self._hold(a, "unhold: login fait")
        self._age_activity()
        fp = self._snapshot()
        self.assertEqual(fp["state"], "busy", fp)
        check = self._check()
        self.assertEqual({x["id"] for x in check["blockers"]}, {a, b})

    def test_snapshot_and_release_check_keep_9961_after_the_24h_cap(self):
        a = self._lot("attente owner plafonnée")
        self._hold(a)
        self._wake(a, self.now - planned_waits.FROZEN_WAKE_MAX_DEFER_S - 60)
        self._age_activity()
        fp = self._snapshot()
        self.assertEqual(fp["state"], "busy", fp)
        check = self._check()
        self.assertFalse(check["ok"])
        self.assertEqual([x["id"] for x in check["blockers"]], [a])
        self.assertIn("réveil programmé", host_release.release_check_text(check))
        # the wake stored is untouched
        row = self.db.query("SELECT wake_at FROM work_items WHERE id = %s", (a,))[0]
        self.assertIsNotNone(row["wake_at"])

    def test_claims_keep_9961_while_live_or_external(self):
        a = self._lot("attente owner revendiquée")
        self._hold(a)
        self._wake(a, self.now - 3600.0)
        self._age_activity()
        self.assertEqual(set(self._frozen([self._open_lot(a)])), {a})
        # bail de livraison vivant : le réveil est revendiqué, l'hôte reste tenu
        # (horodatage sur `self.now`, horloge de lecture de `_frozen`, pas
        # `now()` de la base : l'écart de durée rendait le test instable)
        self.db.execute(
            "UPDATE work_items SET wake_claim_at = to_timestamp(%s)"
            " WHERE id = %s", (self.now, a))
        self.assertEqual(self._frozen([self._open_lot(a)]), {})
        self.assertEqual(self._snapshot()["state"], "busy")
        self.assertFalse(self._check()["ok"])
        # bail expiré : livraison abandonnée, le gel et le repos reprennent
        self.db.execute(
            "UPDATE work_items SET wake_claim_at = to_timestamp(%s)"
            " WHERE id = %s",
            (self.now - planned_waits.WAKE_CLAIM_LIVE_S - 5, a))
        self._age_activity()
        self.assertEqual(set(self._frozen([self._open_lot(a)])), {a})
        self.assertEqual(self._snapshot()["state"], "idle")
        self.assertTrue(self._check()["ok"])
        # prise externe (`ameesh work claim`) : revendication en cours aussi
        self.db.execute(
            "UPDATE work_items SET wake_claim_at = NULL,"
            " external_claim_session = 'BG', external_claimed_at = now(),"
            " external_claim_actor = 'bureau' WHERE id = %s", (a,))
        self.assertEqual(self._frozen([self._open_lot(a)]), {})
        self.assertEqual(self._snapshot()["state"], "busy")
        self.assertFalse(self._check()["ok"])
        # l'échéance stockée n'est jamais touchée
        row = self.db.query("SELECT wake_at FROM work_items WHERE id = %s", (a,))[0]
        self.assertIsNotNone(row["wake_at"])

    def _activity_row(self, lot_id):
        rows = storage.of(self.db).work.activity(["cx1"], limit=1000)["cx1"]["open"]
        return next(row for row in rows if int(row["id"]) == int(lot_id))

    def test_snapshot_frozen_follow_up_does_not_mask_another_actionable_lot(self):
        """#56207 : le chemin réel `work.activity` → `snapshot`.

        Un suivi actif gelé n'entre pas dans `actionable_lots` (`ac`) : sa
        projection doit porter `type` et ne jamais être soustrait d'un autre
        lot dû (actionable_lots=1), sinon l'hôte serait déclaré au repos à
        tort. Un lot planifié plus tard suit la même règle avec sa vraie
        `planned_start`.
        """
        due = self.now - 3600.0
        follow = self._lot("suivi gelé", state="intake", lot_type="follow-up")
        self._hold(follow)
        self._wake(follow, due)
        self._age_activity()
        row = self._activity_row(follow)
        self.assertEqual(row["type"], "follow-up")
        self.assertIsNone(row["planned_start"])
        self.assertIn("planned_start", row)
        # seul le suivi gelé : il ne contribue pas, l'hôte peut se reposer
        self.assertEqual(self._snapshot()["state"], "idle")
        # un autre lot dû (actionable_lots=1) : le suivi ne masque pas l'action
        self._lot("autre lot dû")
        self._age_activity()
        listing = storage.of(self.db).operations.listing()
        cx1 = next(a for a in listing if a["name"] == "cx1")
        self.assertEqual(int(cx1["actionable_lots"]), 1, cx1)
        self.assertEqual(self._snapshot()["state"], "busy")

    def test_snapshot_frozen_future_planned_lot_does_not_mask_another_actionable_lot(self):
        """#56207 : la date planifiée réelle est projetée par `work.activity`.

        Un lot actif planifié plus tard est exclu d'`actionable_lots`
        (`start_defers`) ; la réduction qui mettait `planned_start` à NULL le
        comptait comme commencé et masquait l'autre lot dû.
        """
        due = self.now - 3600.0
        planned = self._lot("planifié plus tard", planned_start="2999-01-01")
        self._hold(planned)
        self._wake(planned, due)
        self._age_activity()
        row = self._activity_row(planned)
        self.assertEqual(row["type"], "evolution")
        self.assertEqual(row["planned_start"], "2999-01-01")
        self.assertEqual(self._snapshot()["state"], "idle")
        self._lot("autre lot dû")
        self._age_activity()
        listing = storage.of(self.db).operations.listing()
        cx1 = next(a for a in listing if a["name"] == "cx1")
        self.assertEqual(int(cx1["actionable_lots"]), 1, cx1)
        self.assertEqual(self._snapshot()["state"], "busy")


if __name__ == "__main__":
    unittest.main()
