# SPDX-License-Identifier: AGPL-3.0-only
"""#10683 : un `build` rendu à la file par un drainage (#10392) ou un arrêt
(#753) porte le marqueur `RETURNED_NOTE` que lit `requeued_sql` ; la file et
le diagnostic de prise (`take_refusals`) concordent après un vrai drainage.

Témoin Nexlink #10664 : la note du drainage commençait par `host …` et non par
`returned to the queue`, si bien que le lot rendu restait `not_queued` et
imprenable. Les protections existantes (tour actif, hold, exclusion après une
nouvelle attribution) restent tenues ; aucun journal historique n'est réécrit.
"""
from __future__ import annotations

import time
import unittest

from ameesh import (backlog, registry, storage, take_refusals, work,
                    work_dependencies)
from ameesh.storage import interface

from .support import PgTestCase

HOST = "h-drain-10683"


class ReturnDrainTakeableTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute(
            "TRUNCATE host_lifecycle, host_lifecycle_agents, agent_lot_sessions,"
            " work_items, agent_registry CASCADE")

    def agent(self, name="dev1", *, host=HOST, status="idle", project="ameesh"):
        registry.upsert(self.db, name, harness="deepseek", host=host)
        self.db.execute(
            "UPDATE agent_registry SET status = %s, team = %s,"
            " lease_owner = %s, lease_expires_at = now() + interval '1 hour',"
            " responsible = 'human:proprio',"
            " capabilities = ARRAY['read', 'report-drift', 'propose']::text[],"
            " roles = ARRAY['implementation']::text[],"
            " status_since = now() - interval '2 hours',"
            " last_turn_at = now() - interval '2 hours'"
            " WHERE name = %s",
            (status, project, "runner-%s@h" % name, name))
        return name

    def lot(self, title, *, assignee=None, state="build"):
        ident = work.add(self.db, title=title, app="ameesh", assignee=assignee,
                         force="test: #10683 fixtures", actor="test")["id"]
        if state != "intake":
            self.db.execute("UPDATE work_items SET state = %s WHERE id = %s",
                            (state, ident))
        return ident

    def drain(self, host=HOST, *, ago_s=41 * 60.0, close_claims=True):
        storage.of(self.db).host_lifecycle.drain(
            host, actor="human:proprio", duration=3600,
            close_claims=close_claims)
        if ago_s:
            self.db.execute(
                "UPDATE host_lifecycle SET requested_at = requested_at"
                " - make_interval(secs => %s) WHERE host = %s",
                (float(ago_s), host))

    def release(self, **kw):
        kw.setdefault("actor", "runner test")
        return work.release_closed_host_lots(self.db, **kw)

    def only_event(self, ident):
        return self.db.query(
            "SELECT note, actor FROM work_item_events WHERE work_item_id = %s"
            " ORDER BY id DESC LIMIT 1", (int(ident),))[0]

    def explain_row(self, ident):
        rows = take_refusals.explain(self.cfg, self.db, now=time.time())
        return next(row for row in rows if int(row["id"]) == int(ident))

    def test_real_drain_returns_build_to_queue_and_diagnostic_agrees(self):
        agent = self.agent()
        self.agent("dev2", host="h-open-10683")
        ident = self.lot("build drainé", assignee=agent, state="build")
        self.drain()

        done = self.release()

        self.assertEqual([row["id"] for row in done], [ident])
        self.assertIsNone(work.get(self.db, ident)["assignee"])
        event = self.only_event(ident)
        self.assertTrue(event["note"].startswith(interface.RETURNED_NOTE),
                        event["note"])
        self.assertIn("#10392", event["note"])
        self.assertIn(HOST, event["note"])
        row = next(row for row in storage.of(self.db).work.unassigned_lots(50)
                   if int(row["id"]) == ident)
        self.assertTrue(row["returned_to_queue"])
        self.assertTrue(backlog.lot_takeable(row))
        refusal = self.explain_row(ident)
        self.assertEqual(refusal["reason"], "ready")
        self.assertTrue(refusal["startable"])

    def test_active_turn_keeps_its_lot_then_a_later_drain_returns_it(self):
        agent = self.agent(status="running")
        ident = self.lot("tour actif", assignee=agent, state="build")
        self.drain()

        self.assertEqual(self.release(), [])
        self.assertEqual(work.get(self.db, ident)["assignee"], agent)
        notes = [event["note"] for event in work.events(self.db, ident)]
        self.assertFalse(any(note.startswith(interface.RETURNED_NOTE)
                             for note in notes))

        self.db.execute("UPDATE agent_registry SET status = 'idle'"
                        " WHERE name = %s", (agent,))
        self.assertEqual([row["id"] for row in self.release()], [ident])
        self.assertIsNone(work.get(self.db, ident)["assignee"])
        self.assertTrue(self.only_event(ident)["note"].startswith(
            interface.RETURNED_NOTE))

    def test_hold_keeps_the_lot_on_a_closed_host(self):
        agent = self.agent()
        ident = self.lot("retenu", assignee=agent, state="build")
        work.note(self.db, ident, "hold: attente d'un geste humain",
                  actor="human:proprio")
        self.drain()

        self.assertEqual(self.release(), [])
        self.assertEqual(work.get(self.db, ident)["assignee"], agent)

    def test_old_return_marker_is_excluded_after_a_new_assignment(self):
        agent = self.agent("dev1")
        other = self.agent("dev2", host="h-other-10683")
        ident = self.lot("rendu puis réattribué", assignee=agent, state="build")
        self.drain()
        self.assertEqual([row["id"] for row in self.release()], [ident])
        self.assertIn(ident, [int(row["id"]) for row in
                              storage.of(self.db).work.unassigned_lots(50)])

        work.assign(self.db, ident, other, actor="human:proprio",
                    cfg=self.cfg, force="test: #10683 reassignment")

        row = next(row for row in
                   storage.of(self.db).operations.open_lots_activity(50)
                   if int(row["id"]) == ident)
        self.assertFalse(row["returned_to_queue"], row)
        # Une levée d'assignation sans nouvelle note de retour ne réactive
        # pas l'ancien marqueur : le lot reste exclu de la file.
        self.db.execute("UPDATE work_items SET assignee = NULL WHERE id = %s",
                        (ident,))
        self.assertNotIn(ident, [int(row["id"]) for row in
                                 storage.of(self.db).work.unassigned_lots(50)])
        self.assertEqual(self.explain_row(ident)["reason"], "not_queued")

        # Une nouvelle attribution puis un nouveau retour rendent le lot
        # prenable à nouveau (le marqueur postérieur l'emporte).
        work.assign(self.db, ident, other, actor="human:proprio",
                    cfg=self.cfg, force="test: #10683 reassignment")
        work.return_to_queue(self.db, ident, actor="human:proprio", cfg=self.cfg)
        row = next(row for row in storage.of(self.db).work.unassigned_lots(50)
                   if int(row["id"]) == ident)
        self.assertTrue(row["returned_to_queue"])
        self.assertTrue(backlog.lot_takeable(row))

    def test_release_lots_marks_stop_reason_and_does_not_double_prefix(self):
        agent = self.agent("dev1")
        first = self.lot("arrêt", assignee=agent, state="build")
        work.release_lots(
            self.db, agent,
            reason="agent stopped: returned to the team queue (#753)",
            actor="runner test")
        event = self.only_event(first)
        self.assertTrue(event["note"].startswith(interface.RETURNED_NOTE),
                        event["note"])
        self.assertIn("#753", event["note"])
        second = self.lot("arrêt déjà marqué", assignee=agent, state="build")
        already = "%s by ameesh (§4: test)" % interface.RETURNED_NOTE
        work.release_lots(self.db, agent, reason=already, actor="ameesh")
        # #11222 : le détenteur rendu est nommé, le préfixe n'est pas doublé
        self.assertEqual(self.only_event(second)["note"],
                         "%s by ameesh (before: %s) (§4: test)"
                         % (interface.RETURNED_NOTE, agent))
        ids = [int(row["id"]) for row in
               storage.of(self.db).work.unassigned_lots(50)]
        self.assertIn(first, ids)
        self.assertIn(second, ids)

    def test_returned_build_blocked_by_prerequisite_is_not_not_queued(self):
        agent = self.agent()
        parent = self.lot("parent ouvert", state="intake")
        ident = self.lot("rendu bloqué", assignee=agent, state="build")
        work.return_to_queue(self.db, ident, actor="human:proprio", cfg=self.cfg)
        work_dependencies.add(self.db, int(ident), int(parent), actor="test")

        self.assertNotIn(ident, [int(row["id"]) for row in
                                 storage.of(self.db).work.unassigned_lots(50)])
        refusal = self.explain_row(ident)
        self.assertEqual(refusal["reason"], "prerequisite")
        self.assertFalse(refusal["startable"])
        self.assertIn("#%d" % int(parent), refusal["detail"])


if __name__ == "__main__":
    unittest.main()
