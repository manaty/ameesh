# SPDX-License-Identifier: AGPL-3.0-only
"""#11709 — un lot d'intake attribué à un agent au repos depuis 2 h est rendu
à la file et ne retient plus l'hôte."""
from __future__ import annotations

import inspect
import threading
import time
import unittest
from unittest import mock

from ameesh import host_idle, mail, notify, registry, storage, take_refusals
from ameesh import unstarted, work
from ameesh.storage import interface

from .support import PgTestCase


def _lot(**kw):
    base = {
        "id": 1, "state": "intake", "assignee": "a1", "type": "evolution",
        "branch": None, "external_executor": None, "planned_start": None,
        "wake_ts": None, "started_ts": None, "assigned_ts": None,
        "holder_ts": None, "updated_ts": 1000.0,
    }
    base.update(kw)
    return base


def _agent(**kw):
    base = {"status": "idle", "turn_started_ts": None,
            "has_pending_prompt": False}
    base.update(kw)
    return base


class DormantPredicateTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def dormant(self, lot=None, agent=None, **kw):
        return unstarted.dormant(
            _lot() if lot is None else lot,
            _agent() if agent is None else agent,
            now=self.NOW, **kw)

    def test_assigned_without_any_proof_of_work_for_two_hours_is_dormant(self):
        self.assertTrue(self.dormant())
        self.assertTrue(self.dormant(_lot(assigned_ts=self.NOW - 7200)))
        self.assertFalse(self.dormant(_lot(assigned_ts=self.NOW - 7199)))
        self.assertTrue(self.dormant(_lot(updated_ts=self.NOW - 8000)))

    def test_recent_proof_of_start_assignment_note_or_turn_protects(self):
        # #10532 witness: an old start survives a reassignment and must not
        # protect the new holder.
        old_start = _lot(started_ts=self.NOW - 200000,
                         assigned_ts=self.NOW - 7200)
        self.assertTrue(self.dormant(old_start))
        recent = [
            {"started_ts": self.NOW - 60},
            {"assigned_ts": self.NOW - 60},
            {"holder_ts": self.NOW - 60},
        ]
        for change in recent:
            with self.subTest(change=change):
                values = {"assigned_ts": self.NOW - 7200}
                values.update(change)
                self.assertFalse(self.dormant(_lot(**values)))
        # Any one recent piece of evidence among older ones protects.
        self.assertFalse(self.dormant(_lot(
            started_ts=self.NOW - 9000, assigned_ts=self.NOW - 8000,
            holder_ts=self.NOW - 60)))

    def test_start_by_current_holder_is_not_dormant(self):
        # #11709 B impl-11 : un début postérieur à l'attribution courante est
        # celui de l'assigné courant : le lot est commencé, pas « non
        # commencé » (§4), même sans autre preuve depuis plus de deux heures.
        self.assertFalse(self.dormant(_lot(
            started_ts=self.NOW - 20000, assigned_ts=self.NOW - 21000)))
        self.assertFalse(self.dormant(_lot(
            started_ts=self.NOW - 10000, assigned_ts=self.NOW - 10000)))
        # Attribution non datée : doute, le début peut être celui du courant.
        self.assertFalse(self.dormant(_lot(
            started_ts=self.NOW - 20000, assigned_ts=None)))
        # Après une réattribution, le début antérieur ne protège plus.
        self.assertTrue(self.dormant(_lot(
            started_ts=self.NOW - 20000, assigned_ts=self.NOW - 7200)))

    def test_hold_dependency_branch_wake_schedule_human_and_external_guard(self):
        self.assertFalse(self.dormant(holds={1: {"since": 1}}))
        self.assertFalse(self.dormant(holds={1: {}}))
        self.assertTrue(self.dormant(holds={2: {}}))
        self.assertFalse(self.dormant(waits={1: {"what": "dependency"}}))
        self.assertTrue(self.dormant(waits={2: {"what": "dependency"}}))
        self.assertFalse(self.dormant(_lot(branch="lot/x")))
        self.assertFalse(self.dormant(_lot(wake_ts=self.NOW + 1)))
        self.assertTrue(self.dormant(_lot(wake_ts=self.NOW)))
        self.assertFalse(self.dormant(_lot(planned_start="2099-01-01")))
        self.assertTrue(self.dormant(_lot(planned_start="2000-01-01")))
        self.assertFalse(self.dormant(_lot(assignee="human:proprio")))
        self.assertFalse(self.dormant(_lot(assignee="")))
        self.assertFalse(self.dormant(_lot(assignee=None)))
        self.assertFalse(self.dormant(_lot(type="follow-up")))
        self.assertFalse(self.dormant(_lot(external_executor="exec:<id>")))
        self.assertFalse(self.dormant(_lot(state="build")))
        self.assertFalse(self.dormant(_lot(state="qa")))

    def test_agent_must_be_at_rest_and_known(self):
        self.assertFalse(unstarted.dormant(_lot(), None, now=self.NOW))
        self.assertFalse(unstarted.dormant(_lot(), {}, now=self.NOW))
        self.assertTrue(self.dormant(agent=_agent(status=" IDLE ")))
        for change in ({"status": "running"}, {"status": "working"},
                       {"turn_started_ts": self.NOW - 10},
                       {"has_pending_prompt": True}):
            with self.subTest(change=change):
                self.assertFalse(self.dormant(agent=_agent(**change)))

    def test_missing_projection_is_doubt_and_never_returns(self):
        for key in ("branch", "started_ts", "assigned_ts", "holder_ts"):
            with self.subTest(key=key):
                lot = _lot()
                del lot[key]
                self.assertFalse(self.dormant(lot))
        self.assertFalse(self.dormant(_lot(assigned_ts="bad")))
        self.assertFalse(self.dormant(_lot(updated_ts="bad")))
        self.assertTrue(self.dormant(_lot(updated_ts=self.NOW - 8000)))

    def test_marks_and_note(self):
        lots = [_lot(id=1), _lot(id=2, holder_ts=self.NOW - 10),
                _lot(id=3, assignee="human:proprio"), {"id": 4}]
        self.assertEqual(
            unstarted.marks(lots, {"a1": _agent()}, now=self.NOW), {1})
        self.assertEqual(
            unstarted.marks(lots, [_agent(name="a1")], now=self.NOW), {1})
        note = unstarted.return_note("a1")
        self.assertTrue(note.startswith(interface.RETURNED_NOTE))
        self.assertIn("(before: a1)", note)
        self.assertIn("#11709", note)


class HostIdleDormantTest(unittest.TestCase):
    NOW = 10000

    def reading(self, **extra):
        return dict(dict(
            sampled_ts=self.NOW, turns_in_progress=0, cpu_count=8,
            mem_total_bytes=16000, mem_available_bytes=12000, app_cpu=0.25,
            cgroup={"container": False, "limits_readable": True}), **extra)

    def agent(self, **extra):
        return dict(dict(
            name="worker", host="vm", status="idle", lease_live=True,
            session_lot_state=None, actionable_lots=0, unread=0,
            passive_unread=0, status_since_ts=7000, last_turn_ts=7000), **extra)

    def project(self, *, agents=None, lots=(), **kw):
        return host_idle.project(
            self.reading(),
            [self.reading(sampled_ts=t) for t in range(7600, self.NOW + 1, 60)],
            [self.agent()] if agents is None else agents, lots,
            now=self.NOW, **kw)

    def test_dormant_lot_is_exposed_and_no_longer_holds_the_host(self):
        lot = {"id": 42, "state": "intake", "assignee": "worker",
               "type": "evolution", "planned_start": None, "wake_ts": None,
               "updated_ts": self.NOW - 60}
        agent = self.agent(session_work_item="42", session_lot_state="intake",
                           actionable_lots=1)
        self.assertEqual(self.project(agents=[agent], lots=[lot])["state"], "busy")
        out = self.project(agents=[agent], lots=[lot], dormant_marks={42})
        self.assertEqual(out["state"], "idle")
        self.assertEqual(out["leases"], 0)
        self.assertEqual(out["dormant_lots"], [42])
        # A second actionable lot still requires the host.
        self.assertEqual(
            self.project(agents=[dict(agent, actionable_lots=2)], lots=[lot],
                         dormant_marks={42})["state"], "busy")
        # A due wake of a dormant lot is no longer a wake cause.
        due = dict(lot, wake_ts=self.NOW - 1)
        self.assertEqual(
            self.project(agents=[self.agent()], lots=[due],
                         dormant_marks={42})["state"], "idle")
        # The quiet interval ignores a recent update of the dormant lot.
        recent = dict(lot, updated_ts=self.NOW - 60)
        self.assertEqual(
            self.project(agents=[self.agent()], lots=[recent],
                         dormant_marks={"42"})["state"], "idle")
        self.assertEqual(
            self.project(agents=[self.agent()], lots=[recent])["state"], "busy")


class SnapshotDormantWaitsTest(unittest.TestCase):
    """#11746 : `host_idle.snapshot` relit les attentes déclarées des lots
    dormants, comme le balayage ; une lecture en échec garde l'hôte."""

    NOW = 10000

    def snapshot(self, **waits_patch):
        from ameesh import config
        lot = {"id": 42, "state": "intake", "assignee": "worker",
               "type": "evolution", "planned_start": None, "wake_ts": None,
               "wake_claim_ts": None, "external_claim_session": None,
               "branch": None, "started_ts": None, "assigned_ts": 1000.0,
               "holder_ts": None, "updated_ts": 1000.0, "activity_ts": 1000.0}
        agent = dict(name="worker", host="vm", status="idle", lease_live=True,
                     session_work_item="42", session_lot_state="intake",
                     actionable_lots=1, unread=0, passive_unread=0,
                     status_since_ts=7000, last_turn_ts=7000,
                     turn_started_ts=None, has_pending_prompt=False)
        reading = lambda t=self.NOW: dict(  # noqa: E731
            sampled_ts=t, turns_in_progress=0, cpu_count=8,
            mem_total_bytes=16000, mem_available_bytes=12000, app_cpu=0.25,
            cgroup={"container": False, "limits_readable": True})
        store = mock.MagicMock()
        store.operations.listing.return_value = [agent]
        store.work.activity.side_effect = lambda names, limit=1000: {
            name: {"latest_updated_ts": 1000.0, "open": [dict(lot)]}
            for name in names}
        store.progress.lot_hold_events.return_value = []
        store.hosts.since.return_value = [reading(t) for t in
                                          range(7600, self.NOW + 1, 60)]
        cfg = config.Config(resource_interval=60)
        with mock.patch.object(storage, "of", return_value=store), \
                mock.patch("ameesh.host_lifecycle.critical_names",
                           return_value=set()), \
                mock.patch("ameesh.planned_waits.active_holds",
                           return_value={}), \
                mock.patch("ameesh.planned_waits.read", **waits_patch) as read:
            out = host_idle.snapshot(cfg, "db", [], {"vm": reading()},
                                     now=self.NOW)["vm"]
        return out, read

    def test_declared_wait_keeps_the_dormant_lot_holding_its_host(self):
        out, read = self.snapshot(return_value={})
        self.assertEqual(out["dormant_lots"], [42])
        self.assertEqual(out["state"], "idle")
        self.assertEqual([int(r["id"]) for r in read.call_args.args[1]], [42])
        out, _ = self.snapshot(return_value={42: {"kind": "dependency"}})
        self.assertEqual(out["dormant_lots"], [])
        self.assertEqual(out["state"], "busy")
        out, _ = self.snapshot(side_effect=RuntimeError("down"))
        self.assertEqual(out["dormant_lots"], [])
        self.assertEqual(out["state"], "busy")


class UnstartedStorageTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.store = storage.of(self.db).work

    def agent(self, name="a1", *, status="idle", pending=False):
        registry.upsert(self.db, name, harness="deepseek", host=self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET status = %s, pending_prompt = %s"
            " WHERE name = %s",
            (status, "brief" if pending else None, name))

    def lot(self, title="dormant", *, assignee="a1", state="intake",
            type="evolution", branch=None, planned_start=None, wake_ts=None,
            started_ts=None, external_executor=None, age_s=3 * 3600,
            assign_age_s=3 * 3600, assign_note=True, updated_age_s=None):
        updated_age = age_s if updated_age_s is None else updated_age_s
        cols = ("title", "type", "state", "assignee", "app", "branch",
                "planned_start", "wake_at", "started_at", "created_at",
                "updated_at", "external_executor")
        vals = [title, type, state, assignee, "ameesh", branch,
                planned_start, wake_ts, started_ts,
                self.now - age_s, self.now - updated_age, external_executor]
        placeholders = ["%s"] * len(cols)
        placeholders[6] = "%s::date"
        placeholders[7] = "to_timestamp(%s)"
        placeholders[8] = "to_timestamp(%s)"
        placeholders[9] = "to_timestamp(%s)"
        placeholders[10] = "to_timestamp(%s)"
        row = self.db.query(
            "INSERT INTO work_items (%s) VALUES (%s) RETURNING id"
            % (", ".join(cols), ", ".join(placeholders)), tuple(vals))
        ident = int(row[0]["id"])
        if assignee and assign_note:
            self.event(ident, "orch", note="created and assigned to %s" % assignee,
                       at=self.now - assign_age_s)
        return ident

    def event(self, ident, actor, *, note="note", state="intake", at=None):
        self.db.execute(
            "INSERT INTO work_item_events"
            " (work_item_id, state, note, actor, created_at)"
            " VALUES (%s, %s, %s, %s, coalesce(to_timestamp(%s), now()))",
            (ident, state, note, actor, at))

    def test_activity_proves_start_assignment_holder_and_turn_and_matches_fallback(self):
        self.agent("a1")
        ident = self.lot(title="preuve", started_ts=450.0, assign_note=False,
                         age_s=self.now - 450.0)
        self.event(ident, "orch", note="assigned to a1 (before: nobody)", at=500.0)
        self.event(ident, "a1", note="my note", at=600.0)
        self.event(ident, "", note="unknown author", at=700.0)
        self.event(ident, "mesh-design", note="third party", at=800.0)
        # A turn of the assignee counts as holder evidence; another agent's or
        # another lot's turn never does.
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, work_item_id, started_at,"
            " recorded_at) VALUES ('a1', 'deepseek', %s, to_timestamp(550),"
            " to_timestamp(900))", (ident,))
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, work_item_id, started_at,"
            " recorded_at) VALUES ('a2', 'deepseek', %s, to_timestamp(950),"
            " to_timestamp(960))", (ident,))

        aggregate = self.store.activity(["a1"])
        fallback = interface.WorkItems.activity(self.store, ["a1"])
        self.assertEqual(aggregate, fallback)
        row = aggregate["a1"]["open"][0]
        self.assertEqual(row["started_ts"], 450.0)
        self.assertEqual(row["assigned_ts"], 500.0)
        # #11746 : le tour (550 -> 900) est daté par son instant le plus
        # récent, pas par son début.
        self.assertEqual(row["holder_ts"], 900.0)
        self.assertIsNone(row["branch"])

        # The dedicated read returns the same evidence and honours the age.
        rows = self.store.unstarted_lots(now=self.now, threshold_s=3600)
        found = next(r for r in rows if int(r["id"]) == ident)
        self.assertEqual(found["started_ts"], 450.0)
        self.assertEqual(found["assigned_ts"], 500.0)
        self.assertEqual(found["holder_ts"], 900.0)
        self.assertIsNone(found["branch"])
        self.assertEqual(
            [r for r in self.store.unstarted_lots(
                now=self.now, threshold_s=10 ** 12)], [])

        # The branch is projected too, in both reads.
        self.db.execute(
            "UPDATE work_items SET branch = 'lot/11709' WHERE id = %s", (ident,))
        aggregate = self.store.activity(["a1"])
        fallback = interface.WorkItems.activity(self.store, ["a1"])
        self.assertEqual(aggregate, fallback)
        self.assertEqual(aggregate["a1"]["open"][0]["branch"], "lot/11709")
        self.assertEqual(
            [r for r in self.store.unstarted_lots(
                now=self.now, threshold_s=3600) if int(r["id"]) == ident], [])

    def test_unstarted_lots_filters_and_age_dormant(self):
        self.agent("a1")
        stale = self.lot("stale")
        fresh = self.lot("fresh", assign_age_s=60)
        held_branch = self.lot("branche", branch="lot/x")
        future_wake = self.lot("reveil", wake_ts=self.now + 3600)
        future_start = self.lot("planifie", planned_start="2099-01-01")
        human = self.lot("humain", assignee="human:proprio", assign_note=False)
        follow = self.lot("suivi", type="follow-up")
        external = self.lot("externe", external_executor="exec:<id>")
        started = self.lot("commence", started_ts=self.now - 100)
        begun_current = self.lot("commence-courant",
                                 started_ts=self.now - 3 * 3600,
                                 assign_age_s=4 * 3600)
        reassigned_old_start = self.lot("commence-reattribue",
                                        started_ts=self.now - 5 * 3600)

        rows = self.store.unstarted_lots(now=self.now, threshold_s=7200)
        ids = {int(r["id"]) for r in rows}
        self.assertIn(stale, ids)
        self.assertIn(reassigned_old_start, ids)
        for ident in (fresh, held_branch, future_wake, future_start, human,
                      follow, external, started, begun_current):
            self.assertNotIn(ident, ids)
        self.assertEqual(
            self.store.unstarted_lots(now=self.now, threshold_s=100000), [])

    def test_sweep_returns_lot_with_note_and_passive_mail_then_is_idempotent(self):
        self.agent("a1")
        ident = self.lot("stuck")
        dry = unstarted.sweep(self.cfg, self.db, now=self.now, dry_run=True)
        self.assertEqual([int(r["item"]["id"]) for r in dry], [ident])
        self.assertTrue(dry[0]["dry_run"])
        self.assertIsNone(dry[0]["message_id"])
        self.assertEqual(
            (work.get(self.db, ident) or {}).get("assignee"), "a1")
        self.assertEqual(self.mail("a1"), [])

        returned = unstarted.sweep(self.cfg, self.db, now=self.now)
        self.assertEqual([int(r["item"]["id"]) for r in returned], [ident])
        self.assertFalse(returned[0]["dry_run"])
        self.assertEqual(returned[0]["agent"], "a1")
        item = work.get(self.db, ident)
        self.assertIsNone(item["assignee"])
        note = next(e["note"] for e in work.events(self.db, ident)
                    if e["note"].startswith(interface.RETURNED_NOTE))
        self.assertIn("(before: a1)", note)
        self.assertIn("#11709", note)
        self.assertIn("by ameesh", note)
        messages = self.mail("a1")
        self.assertEqual(len(messages), 1)
        self.assertEqual(str(messages[0]["work_item_id"]), str(ident))
        self.assertEqual(mail.passive_reason(messages[0]), "info")
        self.assertIn("reassigned", messages[0]["payload"] or {})
        self.assertEqual(unstarted.sweep(self.cfg, self.db, now=self.now), [])

    def test_sweep_guards_hold_dependency_busy_agent_and_recent_evidence(self):
        self.agent("a1")
        # An active hold parks the lot.
        held = self.lot("tenu")
        work.note(self.db, held, "hold: attente", actor="human:proprio")
        # An open blocking dependency is a declared wait.
        blocked = self.lot("bloque")
        blocker = self.lot("bloqueur", assignee="human:proprio",
                           assign_note=False)
        storage.of(self.db).work_dependencies.add(
            blocked, blocker, actor="test")
        # Recent evidence of the holder (note or turn) protects.
        recent_note = self.lot("note")
        self.event(recent_note, "a1", note="still here", at=self.now - 60)
        recent_turn = self.lot("tour")
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, work_item_id, started_at,"
            " recorded_at) VALUES ('a1', 'deepseek', %s, to_timestamp(%s),"
            " to_timestamp(%s))", (recent_turn, self.now - 60, self.now - 60))
        # A running agent or a pending prompt is not at rest.
        self.agent("a2", status="running")
        busy = self.lot("occupe-agent", assignee="a2")
        self.agent("a3", pending=True)
        pending = self.lot("prompt-agent", assignee="a3")
        # Un lot démarré par son assigné courant n'est pas « non commencé ».
        begun = self.lot("commence-courant", started_ts=self.now - 3 * 3600,
                         assign_age_s=4 * 3600)

        out = unstarted.sweep(self.cfg, self.db, now=self.now)
        ids = {int(r["item"]["id"]) for r in out}
        self.assertEqual(ids, set())
        for ident in (held, blocked, recent_note, recent_turn, busy, pending,
                      begun):
            self.assertIsNotNone(work.get(self.db, ident)["assignee"],
                                 "lot #%d should keep its assignee" % ident)

    def test_unassign_unstarted_rechecks_under_lock(self):
        self.agent("a1")
        ident = self.lot("course")
        # A wrong holder writes nothing.
        self.assertIsNone(self.store.unassign_unstarted(
            ident, current="a2", note="x", actor="ameesh", now=self.now,
            threshold_s=7200))
        # A fresh note of the holder cancels the return.
        self.event(ident, "a1", note="worked", at=self.now - 10)
        self.assertIsNone(self.store.unassign_unstarted(
            ident, current="a1", note="x", actor="ameesh", now=self.now,
            threshold_s=7200))
        # A branch set in the meantime cancels it too.
        self.db.execute("UPDATE work_items SET branch = 'lot/race' WHERE id = %s",
                        (ident,))
        self.assertIsNone(self.store.unassign_unstarted(
            ident, current="a1", note="x", actor="ameesh", now=self.now,
            threshold_s=7200))
        self.db.execute("UPDATE work_items SET branch = NULL WHERE id = %s",
                        (ident,))
        self.db.execute("DELETE FROM work_item_events WHERE work_item_id = %s"
                        " AND note = 'worked'", (ident,))
        note = unstarted.return_note("a1")
        row = self.store.unassign_unstarted(
            ident, current="a1", note=note, actor="ameesh", now=self.now,
            threshold_s=7200)
        self.assertIsNotNone(row)
        self.assertIsNone(row["assignee"])
        self.assertEqual(row["state"], "intake")
        notes = [e["note"] for e in work.events(self.db, ident)]
        self.assertIn(note, notes)

    def test_long_turn_is_dated_by_its_latest_instant(self):
        """#11746 : un tour commencé il y a 3 h et écrit il y a une minute est
        une preuve récente, dans les deux lectures et sous le verrou."""
        self.agent("a1")
        ident = self.lot("tour-long")
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, work_item_id, started_at,"
            " recorded_at) VALUES ('a1', 'deepseek', %s, to_timestamp(%s),"
            " to_timestamp(%s))", (ident, self.now - 3 * 3600, self.now - 60))
        self.assertEqual(
            [r for r in self.store.unstarted_lots(now=self.now, threshold_s=7200)
             if int(r["id"]) == ident], [])
        self.assertIsNone(self.store.unassign_unstarted(
            ident, current="a1", note="x", actor="ameesh", now=self.now,
            threshold_s=7200))
        self.assertEqual(unstarted.sweep(self.cfg, self.db, now=self.now), [])

    def test_unassign_unstarted_keeps_started_lot_and_returns_it_after_reassignment(self):
        """#11709 B impl-11 : la revalidation sous verrou distingue un début
        de l'assigné courant (lot commencé, jamais rendu) d'un début antérieur
        à une réattribution (le nouveau porteur n'a rien commencé)."""
        self.agent("s1")
        ident = self.lot("commence", assignee="s1",
                         started_ts=self.now - 20000,
                         assign_age_s=22000, age_s=22000)
        self.assertIsNone(self.store.unassign_unstarted(
            ident, current="s1", note="x", actor="ameesh",
            now=self.now, threshold_s=7200))
        self.assertEqual(work.get(self.db, ident)["assignee"], "s1")
        # Réattribution postérieure au début, sans autre preuve depuis 2 h.
        self.event(ident, "orch", note="assigned to s1 (before: nobody)",
                   at=self.now - 3 * 3600)
        row = self.store.unassign_unstarted(
            ident, current="s1", note=unstarted.return_note("s1"),
            actor="ameesh", now=self.now, threshold_s=7200)
        self.assertIsNotNone(row)
        self.assertIsNone(row["assignee"])

    def test_unassign_unstarted_revalidates_agent_holds_and_waits_in_transaction(self):
        # Agent started a turn, got a pending prompt or a turn marker between
        # the sweep read and the write: nothing is written.
        for name, status, pending, marker in (
                ("r1", "running", False, False),
                ("r2", "idle", True, False),
                ("r3", "idle", False, True)):
            with self.subTest(name=name):
                self.agent(name, status=status, pending=pending)
                ident = self.lot("course-" + name, assignee=name)
                if marker:
                    self.db.execute(
                        "INSERT INTO spend_pending (agent, start_index, turn)"
                        " VALUES (%s, 1, 'tour')", (name,))
                self.assertIsNone(self.store.unassign_unstarted(
                    ident, current=name, note="x", actor="ameesh",
                    now=self.now, threshold_s=7200))
                self.assertEqual(work.get(self.db, ident)["assignee"], name)

        # An active hold or a blocking dependency present in the DB at write
        # time cancels the return, even though the caller read the lot before.
        self.agent("r4")
        held = self.lot("course-hold", assignee="r4")
        work.note(self.db, held, "hold: attente", actor="human:proprio")
        self.assertIsNone(self.store.unassign_unstarted(
            held, current="r4", note="x", actor="ameesh", now=self.now,
            threshold_s=7200))
        self.assertEqual(work.get(self.db, held)["assignee"], "r4")

        self.agent("r5")
        blocked = self.lot("course-dep", assignee="r5")
        blocker = self.lot("bloqueur-dep", assignee="human:proprio",
                           assign_note=False)
        storage.of(self.db).work_dependencies.add(
            blocked, blocker, actor="test")
        self.assertIsNone(self.store.unassign_unstarted(
            blocked, current="r5", note="x", actor="ameesh", now=self.now,
            threshold_s=7200))
        self.assertEqual(work.get(self.db, blocked)["assignee"], "r5")

    def _wait_blocked(self, *patterns, timeout=10.0):
        """Attend une session qui attend un verrou (sans pid : le pilote psql
        ouvre une session par requête)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            clauses = ["wait_event_type = 'Lock'", "pid <> pg_backend_pid()",
                       "datname = current_database()"]
            params = []
            for pattern in patterns:
                clauses.append("query LIKE %s")
                params.append("%" + pattern + "%")
            row = self.db.query(
                "SELECT count(*)::int AS waiting FROM pg_stat_activity"
                " WHERE " + " AND ".join(clauses), tuple(params))[0]
            if int(row["waiting"]):
                return
            time.sleep(0.02)
        self.fail("no session waited on a lock for %r" % (patterns,))

    def test_put_get_and_unassign_unstarted_serialize_on_the_agent_lock(self):
        """B impl-11 : un marqueur posé sous le verrou FOR UPDATE de l'agent
        fait attendre le retour (FOR SHARE) puis le fait refuser."""
        self.agent("m1")
        ident = self.lot("course-marqueur", assignee="m1")
        holder, reader = self.connect(), self.connect()
        self.addCleanup(holder.close)
        self.addCleanup(reader.close)
        out, ready = {}, threading.Event()

        def unassign():
            ready.set()
            out["row"] = storage.of(reader).work.unassign_unstarted(
                ident, current="m1", note="x", actor="ameesh",
                now=self.now, threshold_s=7200)

        thread = threading.Thread(target=unassign)
        try:
            with holder.transaction() as tx:
                marker = storage.of(tx).pending_spend.put_get(
                    "m1", 0, "tour", "m")
                self.assertIsNotNone(marker)
                thread.start()
                self.assertTrue(ready.wait(5), "the reader did not start")
                self._wait_blocked("has_pending_prompt", "FOR SHARE")
                self.assertTrue(thread.is_alive(),
                                "the unassignment must wait on the agent lock")
            thread.join(30)
            self.assertFalse(thread.is_alive(),
                             "the unassignment stayed blocked")
            self.assertIsNone(out.get("row"))
            self.assertEqual(work.get(self.db, ident)["assignee"], "m1")
            self.assertEqual(
                [r["agent"] for r in self.db.query(
                    "SELECT agent FROM spend_pending WHERE agent = 'm1'")],
                ["m1"])
        finally:
            if thread.is_alive():
                thread.join(30)

    def test_put_get_waits_for_unassign_unstarted_holding_the_agent_lock(self):
        """Le retour tient le verrou FOR SHARE de l'agent pendant toute sa
        transaction : put_get (FOR UPDATE) ne peut pas poser son marqueur entre
        la relecture de son absence et la désattribution."""
        self.agent("m2")
        ident = self.lot("course-retour", assignee="m2")
        holder, reader, writer = self.connect(), self.connect(), self.connect()
        for conn in (holder, reader, writer):
            self.addCleanup(conn.close)
        out, reader_ready, writer_ready = {}, threading.Event(), threading.Event()

        def unassign():
            reader_ready.set()
            out["row"] = storage.of(reader).work.unassign_unstarted(
                ident, current="m2", note="x", actor="ameesh",
                now=self.now, threshold_s=7200)

        def put_marker():
            writer_ready.set()
            out["marker"] = storage.of(writer).pending_spend.put_get(
                "m2", 0, "tour", "m")

        reader_thread = threading.Thread(target=unassign)
        writer_thread = threading.Thread(target=put_marker)
        try:
            with holder.transaction() as tx:
                # Retient le lot : le retour a déjà pris FOR SHARE sur l'agent
                # et relu l'absence de marqueur quand il attend ce verrou.
                tx.query("SELECT id FROM work_items WHERE id = %s FOR UPDATE",
                         (ident,))
                reader_thread.start()
                self.assertTrue(reader_ready.wait(5), "the reader did not start")
                self._wait_blocked("FROM work_items w WHERE w.id =", "FOR UPDATE")
                writer_thread.start()
                self.assertTrue(writer_ready.wait(5), "the writer did not start")
                self._wait_blocked("SELECT 1 AS locked FROM agent_registry",
                                   "FOR UPDATE")
                self.assertTrue(reader_thread.is_alive())
                self.assertTrue(writer_thread.is_alive(),
                                "put_get must wait on the agent lock")
            reader_thread.join(30)
            writer_thread.join(30)
            self.assertFalse(reader_thread.is_alive(),
                             "the unassignment stayed blocked")
            self.assertFalse(writer_thread.is_alive(),
                             "put_get stayed blocked")
            self.assertIsNotNone(out.get("row"))
            self.assertIsNone(work.get(self.db, ident)["assignee"])
            self.assertIsNotNone(out.get("marker"))
            self.assertEqual(
                [r["agent"] for r in self.db.query(
                    "SELECT agent FROM spend_pending WHERE agent = 'm2'")],
                ["m2"])
        finally:
            for thread in (reader_thread, writer_thread):
                if thread.is_alive():
                    thread.join(30)
    def test_lock_reread_of_waits_matches_the_sweep_prefilter(self):
        # #11748 : décisions et paquet ne sont ni tus (`decisions=()`) ni
        # interdits (`packets=False`) sous le verrou : la relecture passe à
        # `planned_waits.read` les mêmes options que le préfiltre.
        from ameesh import planned_waits
        self.agent("a1")
        ident = self.lot("options")
        calls = []
        original = planned_waits.read

        def spy(db, rows, **kw):
            calls.append(dict(kw, now=None))
            return original(db, rows, **kw)

        with mock.patch.object(planned_waits, "read", spy):
            out = unstarted.sweep(self.cfg, self.db, now=self.now)
        self.assertEqual({int(r["item"]["id"]) for r in out}, {ident})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

    def test_sweep_revalidates_agent_hold_and_dependency_after_its_read(self):
        original_get = work.get

        def race(name, prepare, inject):
            self.agent(name)
            ident = self.lot("course-" + name, assignee=name)
            prepared = prepare() if prepare else None
            injected = []

            def patched_get(db, item_id):
                item = original_get(db, item_id)
                if int(item_id) == ident and not injected:
                    injected.append(True)
                    inject(ident, prepared)
                return item

            with mock.patch.object(work, "get", side_effect=patched_get):
                out = unstarted.sweep(self.cfg, self.db, now=self.now)
            self.assertEqual(out, [])
            self.assertTrue(injected)
            self.assertEqual(
                original_get(self.db, ident)["assignee"], name)

        race(
            "r6", None,
            lambda ident, _: self.db.execute(
                "UPDATE agent_registry SET status = 'running'"
                " WHERE name = %s", ("r6",)))
        race(
            "r7", None,
            lambda ident, _: work.note(
                self.db, ident, "hold: attente", actor="human:proprio"))
        race(
            "r8",
            lambda: self.lot("bloqueur-race", assignee="human:proprio",
                             assign_note=False),
            lambda ident, blocker: storage.of(self.db).work_dependencies.add(
                ident, blocker, actor="test"))

    def test_deadline_and_refusal_thresholds_are_distinct(self):
        self.assertEqual(take_refusals.TAKE_DEADLINE_S, 600.0)
        self.assertEqual(take_refusals.REFUSAL_MIN_AGE_S, 3600.0)
        self.assertEqual(
            inspect.signature(take_refusals.journal).parameters["min_age"].default,
            3600.0)
        self.assertEqual(
            inspect.signature(take_refusals.history).parameters["min_wait"].default,
            3600.0)
        self.assertEqual(
            inspect.signature(take_refusals.journal_history)
            .parameters["min_wait"].default, 3600.0)
        self.assertEqual(
            inspect.signature(take_refusals.wake_deadline)
            .parameters["min_age"].default, 600.0)

    def test_notify_records_the_return(self):
        self.agent("a1")
        ident = self.lot("stuck")

        cfg = self.cfg

        class FakeNotifier:
            dry_run = False

            def __init__(self):
                self.cfg = cfg
                self.records = []

            def _hold_tripped(self):
                return False

            def log(self, message):
                pass

            def _record(self, event, entry, delivery, channels):
                self.records.append((event, entry, delivery, channels))

        fake = FakeNotifier()
        notify.Notifier._unstarted_sweep(fake, self.db, self.now)
        self.assertEqual(len(fake.records), 1)
        event, entry, delivery, _ = fake.records[0]
        self.assertEqual(event, "unstarted_return")
        self.assertEqual(delivery, "rendu")
        self.assertEqual(entry["alert"]["type"], "unstarted_return")
        self.assertEqual(entry["alert"]["agent"], "a1")
        self.assertEqual(entry["alert"]["lot"], ident)
        self.assertEqual(entry["source"], "lot attribué non démarré (2 h)")
        self.assertIsNone(work.get(self.db, ident)["assignee"])

    def mail(self, name):
        return self.db.query(
            "SELECT id, body, payload, work_item_id FROM agent_mailbox"
            " WHERE recipient = %s ORDER BY id", (name,))


if __name__ == "__main__":
    unittest.main()
