# SPDX-License-Identifier: AGPL-3.0-only
"""#9718 : une vidange acceptée ne s'efface plus sur un lot qui n'attend rien
de son auteur, et son annulation laisse une trace nommée.

AG3 le 03/12 : `host drain` accepté, puis rendu `available` au premier passage
du scanneur, sans aucun travail dû. La garde de vidange lit le travail par lot
(`lot_sessions.actionable`, #9696) ; le réveil lisait encore l'agrégat
`actionable_lots`, qui compte un build en attente d'une dépendance ouverte, un
lot `validated` en attente de paquet, une décision ou un `hold:`. Le retour
automatique, le retour planifié et le `undrain` n'écrivaient aucun événement :
qui avait annulé la vidange, et pourquoi, n'était lisible nulle part.
"""
from __future__ import annotations

import dataclasses
import unittest

from ameesh import host_lifecycle, host_release, storage, vm_adapter

from .test_l165_prise_lots import _Lots

AG3 = 'ameesh-agents-3'
TARGET = dict(timezone="Europe/Paris", release_windows=["11:00", "23:00"])


def agent(name, **over):
    return dict(dict(name=name, host=AG3, admitted_hosts=[AG3], mode='execute',
                     status='idle', actionable_lots=0, unread=0,
                     has_pending_prompt=False, restart_requested_ts=None),
                **over)


def control(**over):
    row = dict(host=AG3, mode='draining', automatic=True, actor='vm-adapter',
               return_ts=None)
    row.update(over)
    return row


def targets(row, *, due):
    ctrl = control()
    return host_release.return_targets(
        ctrl, [row], {AG3: ctrl}, known_hosts={AG3}, holds={}, due=due)


def wake(row, *, due):
    ctrl = control()
    return vm_adapter.wake_due(AG3, ctrl, [row], [], {AG3: ctrl}, {},
                               now=1000.0, horizon=900.0, target=TARGET,
                               due=due)


class ReturnTargetsDueTest(unittest.TestCase):
    def test_a_lot_that_owes_nothing_does_not_wake_the_host(self):
        row = agent('impl-13', actionable_lots=1)
        self.assertEqual(targets(row, due={'impl-13': set()}), [])
        self.assertFalse(wake(row, due={'impl-13': set()}))

    def test_a_due_lot_wakes_the_host(self):
        row = agent('impl-13', actionable_lots=1)
        self.assertEqual(targets(row, due={'impl-13': {9700}}), ['impl-13'])
        self.assertTrue(wake(row, due={'impl-13': {9700}}))

    def test_an_unreadable_per_lot_reading_is_doubt_and_wakes(self):
        row = agent('impl-13', actionable_lots=1)
        self.assertEqual(targets(row, due={'impl-13': None}), ['impl-13'])

    def test_an_agent_absent_from_due_keeps_the_aggregate_reading(self):
        row = agent('impl-13', actionable_lots=1)
        self.assertEqual(targets(row, due={}), ['impl-13'])
        self.assertEqual(targets(row, due=None), ['impl-13'])

    def test_mail_and_prompt_still_wake_without_a_due_lot(self):
        due = {'impl-13': set()}
        self.assertEqual(targets(agent('impl-13', unread=1), due=due), ['impl-13'])
        self.assertEqual(targets(agent('impl-13', has_pending_prompt=True),
                                 due=due), ['impl-13'])

    def test_release_check_accepts_without_naming_a_wake(self):
        lot = dict(id=9700, state='build', assignee='impl-13', title='attend')
        listing = [agent('impl-13', actionable_lots=1)]
        out = host_release.release_check(AG3, listing, [lot], controls={},
                                         holds={}, due={'impl-13': set()})
        self.assertTrue(out['ok'])
        self.assertEqual(out['return_targets'], [])
        out = host_release.release_check(AG3, listing, [lot], controls={},
                                         holds={}, due={'impl-13': {9700}})
        self.assertFalse(out['ok'])
        self.assertEqual(out['return_targets'], ['impl-13'])


class DrainCancelTraceTest(_Lots):
    """La condition de fin et la trace, sur la vraie lecture (`host drain`)."""

    def setUp(self):
        super().setUp()
        self.cfg = dataclasses.replace(self.cfg, lifecycle_hooks={})

    def drain(self, host):
        return host_lifecycle.drain(self.cfg, self.db, host, duration=7200,
                                    actor="human:test")

    def events(self, host):
        return self.db.query(
            "SELECT type,object,data FROM ameesh_events"
            " WHERE type='host.return_requested' AND object=%s ORDER BY id",
            ("host:" + host,))

    def test_a_build_waiting_on_a_dependency_does_not_wake_the_drain(self):
        host = "vmdep"
        self.agent("worker", team="ameesh", host=host)
        self.db.execute("UPDATE agent_registry SET admitted_hosts=%s"
                        " WHERE name=%s", ("{" + host + "}", "worker"))
        amont = self.lot("amont", app="ameesh", assignee="human:proprio")
        lot = self.lot("attend amont", app="ameesh", assignee="worker")
        self.db.execute("UPDATE work_items SET state = 'build' WHERE id = %s",
                        (lot["id"],))
        storage.of(self.db).work_dependencies.add(lot["id"], amont["id"],
                                                  actor="test")
        # the per-lot guard accepts the drain (#9696) ...
        self.drain(host)
        store = storage.of(self.db)
        listing = store.operations.listing()
        due = host_release.author_due_lots(store, listing, host)
        self.assertEqual(due.get("worker"), set())
        ctrl = store.host_lifecycle.get(host)
        # ... and the return branch takes the same reading: no wake.
        self.assertEqual(host_release.return_targets(
            ctrl, listing, {host: ctrl}, known_hosts={host}, holds={}, due=due),
            [])
        # Witness of the bug: the aggregate alone calls the host back.
        self.assertIn("worker", host_release.return_targets(
            ctrl, listing, {host: ctrl}, known_hosts={host}, holds={}))

    def test_note_return_request_is_journaled_once(self):
        host = "vmnote"
        self.agent("worker", team="ameesh", host=host)
        self.drain(host)
        api = storage.of(self.db).host_lifecycle
        api.note_return_request(host, actor="human:test", reason="diagnostic")
        api.note_return_request(host, actor="other", reason="second")
        rows = self.events(host)
        self.assertEqual(len(rows), 1)
        data = rows[0]["data"]
        self.assertEqual((data["actor"], data["reason"], data["automatic"]),
                         ("human:test", "diagnostic", False))
        self.assertEqual(data["mode"], "draining")
        control = api.get(host)
        self.assertEqual(control["return_requested_by"], "human:test")

    def test_native_return_orders_ci_acquisition_and_halt(self):
        from ameesh.storage.postgres.vm_adapter import Queue
        host = "vmci"
        self.agent("worker", team="ameesh", host=host)
        self.drain(host)
        self.db.execute("UPDATE host_lifecycle SET claims_open=false WHERE host=%s", (host,))
        api = storage.of(self.db).host_lifecycle
        queue = Queue(self.db)
        epoch = queue.ci_transition_acquire(host, 60)
        self.assertIsNotNone(epoch)
        api.note_return_request(host, actor="human:test")
        self.assertTrue(queue.ci_transition_current()['return_requested'])
        self.assertFalse(queue.ci_transition_authorize(host, epoch, 'example/project', [], 7200))
        self.assertTrue(queue.ci_transition_phase(host, epoch, 'draining', 'resuming'))
        self.assertTrue(queue.ci_transition_phase(host, epoch, 'resuming', 'idle'))
        self.assertTrue(queue.ci_transition_release(host, epoch))
        self.assertIsNone(queue.ci_transition_acquire(host, 60))

    def test_open_claims_and_ci_slot_exclude_each_other(self):
        from ameesh.storage.postgres.vm_adapter import Queue
        host = "vmci-open"
        self.agent("worker", team="ameesh", host=host)
        self.drain(host)
        self.db.execute("UPDATE host_lifecycle SET claims_open=false WHERE host=%s", (host,))
        api = storage.of(self.db).host_lifecycle
        queue = Queue(self.db)
        generation = api.get(host)["generation"]
        epoch = queue.ci_transition_acquire(host, 60)
        self.assertIsNotNone(epoch)
        self.assertFalse(api.open_claims(host, generation, require_busy=False))
        self.assertTrue(queue.ci_transition_phase(host, epoch, 'draining', 'resuming'))
        self.assertTrue(queue.ci_transition_phase(host, epoch, 'resuming', 'idle'))
        self.assertTrue(queue.ci_transition_release(host, epoch))
        self.assertTrue(api.open_claims(host, generation, require_busy=False))
        self.assertIsNone(queue.ci_transition_acquire(host, 60))

    def test_return_does_not_open_claims_while_a_ci_resume_is_owed(self):
        from ameesh.storage.postgres.vm_adapter import Queue
        host = 'vmci-debt'
        self.agent('worker-' + host, team='ameesh', host=host)
        self.drain(host)
        self.db.execute('UPDATE host_lifecycle SET claims_open=false WHERE host=%s', (host,))
        api = storage.of(self.db).host_lifecycle
        queue = Queue(self.db)
        epoch = queue.ci_transition_acquire(host, 60)
        self.assertTrue(queue.ci_transition_authorize(host, epoch, 'example/project', [], 7200))
        self.assertTrue(queue.ci_transition_phase(host, epoch, 'halt_authorized', 'halted'))
        self.assertTrue(queue.ci_transition_release(host, epoch))
        result = api.undrain(host, actor='human:test')
        self.assertEqual(result['mode'], 'returning')
        self.assertFalse(result['claims_open'])
        self.assertFalse(api.open_claims(host, result['generation'], require_busy=False))
        guard = queue.ci_resume_acquire(host, epoch, 60)
        self.assertIsNotNone(guard)
        self.assertFalse(api.open_claims(host, result['generation'], require_busy=False))
        self.assertTrue(queue.ci_resume_complete(host, guard, epoch))
        self.assertTrue(api.open_claims(host, result['generation'], require_busy=False))

    def test_a_scheduled_return_is_journaled_once(self):
        host = "vmsched"
        self.agent("worker", team="ameesh", host=host)
        self.drain(host)
        self.db.execute(
            "UPDATE host_lifecycle SET return_at=clock_timestamp()"
            " - interval '1 second' WHERE host=%s", (host,))
        api = storage.of(self.db).host_lifecycle
        self.assertEqual(len(api.expire_returns(open_claims=False)), 1)
        self.assertEqual(api.expire_returns(open_claims=False), [])
        rows = self.events(host)
        self.assertEqual(len(rows), 1)
        data = rows[0]["data"]
        self.assertEqual((data["actor"], data["reason"]),
                         ("scheduler", "return_at reached"))
        self.assertFalse(data["automatic"])

    def test_return_paths_keep_claims_closed_and_cancel_ci_halt(self):
        from ameesh.storage.postgres.vm_adapter import Queue
        for scheduled in (False, True):
            host = 'vmci-scheduled' if scheduled else 'vmci-explicit'
            self.agent('worker-' + host, team='ameesh', host=host)
            self.drain(host)
            self.db.execute("UPDATE host_lifecycle SET claims_open=false, "
                            "return_at=clock_timestamp()-interval '1 second' WHERE host=%s", (host,))
            api = storage.of(self.db).host_lifecycle
            queue = Queue(self.db)
            epoch = queue.ci_transition_acquire(host, 60)
            self.assertIsNotNone(epoch)
            if scheduled:
                result = api.expire_returns(hosts=[host])[0]
            else:
                result = api.undrain(host, actor='human:test')
            self.assertEqual(result['mode'], 'returning')
            self.assertFalse(result['claims_open'])
            self.assertTrue(queue.ci_transition_current()['return_requested'])
            self.assertFalse(queue.ci_transition_authorize(host, epoch, 'example/project', [], 7200))
            self.db.execute("UPDATE host_lifecycle SET hook_state='busy' WHERE host=%s", (host,))
            reopen = dict(generation=result['generation'], release_epoch=result['release_epoch'],
                          actor='human:test')
            self.assertIsNone(api.reopen_return(host, **reopen))
            self.assertTrue(queue.ci_transition_phase(host, epoch, 'draining', 'resuming'))
            self.assertTrue(queue.ci_transition_phase(host, epoch, 'resuming', 'idle'))
            self.assertTrue(queue.ci_transition_release(host, epoch))
            self.assertTrue(api.reopen_return(host, **reopen)['claims_open'])


if __name__ == '__main__':
    unittest.main()
