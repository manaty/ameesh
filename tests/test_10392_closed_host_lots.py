# SPDX-License-Identifier: AGPL-3.0-only
"""#10392 : un agent dont l'hôte a les claims fermés ne garde pas ses lots.

#10352 est resté ~3 h chez dev5 : son hôte `ameesh-agents-1` était en vidange,
aucun tour ne pouvait s'y ouvrir, mais l'agent n'était pas `stopped` — #753 ne
rendait donc rien, et le débit lui disait « relancer le détenteur », un geste
sans effet. Le correctif rend à la file d'équipe les lots `intake`/`build`
actionnables après `CLOSED_HOST_LOT_GRACE_S` de fermeture durable, laisse
`qa`/`validated` à leur auteur, et fait dire « réaffecter » au débit et aux
alertes.

Les témoins couvrent la lecture `closed_hosts_since` (draining, returning
claims fermés / ouverts), le geste restreint (`states`/`item_ids`), le
recontrôle transactionnel quand l'hôte s'est rouvert, et les gestes du débit.
"""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from ameesh import alert_briefs, debit, exploitation, registry, storage, work
from ameesh.storage.postgres.hosts import Hosts

from .support import PgTestCase
from .test_3292_debit import H, T, event, item

HOST = "h-drain"


class _Base(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute(
            "TRUNCATE host_lifecycle, host_lifecycle_agents, agent_lot_sessions,"
            " work_items, agent_registry CASCADE")
        self.now = time.time()

    def agent(self, name="dev5", *, host=HOST, status="idle"):
        registry.upsert(self.db, name, harness="deepseek", host=host)
        self.db.execute(
            "UPDATE agent_registry SET status = %s, team = 'ameesh',"
            " responsible = 'human:proprio', status_since = now(),"
            " last_turn_at = now() - interval '2 hours' WHERE name = %s",
            (status, name))
        return name

    def lot(self, title, *, assignee=None, state="intake"):
        ident = work.add(self.db, title=title, app="ameesh", assignee=assignee,
                         force="test: #10392 fixtures", actor="test")["id"]
        if state != "intake":
            # Fixture brute : les préconditions de `work.move` (quorum de
            # validation, désignation) ne sont pas l'objet de ce lot.
            self.db.execute("UPDATE work_items SET state = %s WHERE id = %s",
                            (state, ident))
        return ident

    def drain(self, host=HOST, *, ago_s=31 * 60.0, close_claims=False):
        storage.of(self.db).host_lifecycle.drain(
            host, actor="human:proprio", duration=3600,
            close_claims=close_claims)
        if ago_s:
            self.db.execute(
                "UPDATE host_lifecycle SET requested_at = requested_at"
                " - make_interval(secs => %s) WHERE host = %s",
                (float(ago_s), host))

    def release(self, **kw):
        kw.setdefault("now", self.now)
        kw.setdefault("actor", "test")
        return work.release_closed_host_lots(self.db, **kw)

    def assignee(self, ident):
        return work.get(self.db, ident)["assignee"]


class ReleaseClosedHostTest(_Base):
    def test_draining_after_grace_returns_intake_and_build_only(self):
        agent = self.agent()
        ready = self.lot("prêt", assignee=agent)
        building = self.lot("en build", assignee=agent, state="build")
        reviewing = self.lot("en qa", assignee=agent, state="qa")
        validated = self.lot("validé", assignee=agent, state="validated")
        self.drain()

        done = self.release()

        self.assertEqual({row["id"] for row in done}, {ready, building})
        self.assertEqual({row["host_closed"] for row in done}, {HOST})
        self.assertIsNone(self.assignee(ready))
        self.assertIsNone(self.assignee(building))
        self.assertEqual(self.assignee(reviewing), agent)
        self.assertEqual(self.assignee(validated), agent)
        note = self.db.query(
            "SELECT note FROM work_item_events WHERE work_item_id = %s"
            " ORDER BY id DESC LIMIT 1", (ready,))[0]["note"]
        self.assertIn("#10392", note)
        self.assertIn(HOST, note)
        # Idempotent : les lots encore tenus (qa/validated) ne sont pas
        # actionnables pour ce geste, la passe ne réécrit rien.
        self.assertEqual(self.release(), [])

    def test_under_grace_keeps_the_lots(self):
        agent = self.agent()
        ident = self.lot("récent", assignee=agent)
        self.drain(ago_s=29 * 60.0)

        self.assertEqual(self.release(), [])
        self.assertEqual(self.assignee(ident), agent)

    def test_open_host_keeps_its_agent_lots(self):
        agent = self.agent(host="h-open")
        ident = self.lot("hôte ouvert", assignee=agent)
        self.drain(HOST)               # un autre hôte est fermé
        self.assertEqual(self.release(), [])
        self.assertEqual(self.assignee(ident), agent)

    def test_returning_with_claims_closed_counts_from_the_return_request(self):
        agent = self.agent()
        ident = self.lot("retour", assignee=agent)
        self.drain(ago_s=0)
        self.db.execute(
            "UPDATE host_lifecycle SET mode = 'returning', claims_open = false,"
            " return_requested_at = now() - interval '35 minutes',"
            " updated_at = now() - interval '35 minutes' WHERE host = %s", (HOST,))

        self.assertEqual([row["id"] for row in self.release()], [ident])
        self.assertIsNone(self.assignee(ident))

    def test_returning_with_claims_open_keeps_the_lots(self):
        agent = self.agent()
        ident = self.lot("retour ouvert", assignee=agent)
        self.drain(ago_s=0)
        self.db.execute(
            "UPDATE host_lifecycle SET mode = 'returning', claims_open = true,"
            " return_requested_at = now() - interval '35 minutes',"
            " updated_at = now() - interval '35 minutes' WHERE host = %s", (HOST,))

        self.assertEqual(self.release(), [])
        self.assertEqual(self.assignee(ident), agent)

    def test_future_wake_blocking_dependency_and_hold_stay(self):
        agent = self.agent()
        free = self.lot("libre", assignee=agent)
        woken = self.lot("réveil armé", assignee=agent)
        blocked = self.lot("dépendance", assignee=agent)
        held = self.lot("retenu", assignee=agent)
        self.db.execute("UPDATE work_items SET wake_at = now() + interval '1 hour'"
                        " WHERE id = %s", (woken,))
        blocker = self.lot("amont")
        storage.of(self.db).work_dependencies.add(blocked, blocker, actor="test")
        work.note(self.db, held, "hold: attente d'un geste humain",
                  actor="human:proprio")
        self.drain()

        done = self.release()
        self.assertEqual({row["id"] for row in done}, {free})
        for ident in (woken, blocked, held):
            self.assertEqual(self.assignee(ident), agent)

    def test_dry_run_writes_nothing(self):
        agent = self.agent()
        ident = self.lot("sec", assignee=agent)
        self.drain()

        done = self.release(dry_run=True)
        self.assertEqual([row["id"] for row in done], [ident])
        self.assertTrue(done[0]["dry_run"])
        self.assertEqual(self.assignee(ident), agent)

    def test_live_turn_keeps_its_lot(self):
        # Le drain ferme les nouveaux claims, pas le tour ouvert : le lot d'un
        # agent qui travaille encore ne se retire pas sous ses écritures.
        agent = self.agent(status="running")
        ident = self.lot("tour vivant", assignee=agent)
        self.db.execute(
            "UPDATE agent_registry SET lease_owner = 'runner-x',"
            " lease_expires_at = now() + interval '1 hour' WHERE name = %s",
            (agent,))
        self.drain(ago_s=60 * 60.0)

        self.assertEqual(self.release(), [])
        self.assertEqual(self.assignee(ident), agent)

    def test_stale_running_status_without_a_lease_is_released(self):
        # `running` au bail échu n'est plus un tour : le lot est rendu comme
        # celui d'un agent au repos, et `reap` tranchera le statut.
        agent = self.agent(status="running")
        ident = self.lot("statut périmé", assignee=agent)
        self.drain()

        self.assertEqual([row["id"] for row in self.release()], [ident])
        self.assertIsNone(self.assignee(ident))

    def test_runner_pass_returns_the_lot_and_respects_its_window(self):
        from ameesh import runner as runner_mod
        agent = self.agent()
        ident = self.lot("balayage", assignee=agent)
        self.drain()
        runner = runner_mod.Runner(self.cfg, self.db, once=True)
        runner._closed_host_lots_next = time.monotonic() + 60
        self.assertEqual(runner.release_closed_host_lots_once(), [])
        self.assertEqual(self.assignee(ident), agent)
        runner._closed_host_lots_next = 0.0

        self.assertEqual(
            [row["id"] for row in runner.release_closed_host_lots_once()],
            [ident])
        self.assertIsNone(self.assignee(ident))

    def test_mediated_runner_leaves_the_sweep_to_the_server(self):
        from ameesh import runner as runner_mod
        agent = self.agent()
        ident = self.lot("médiatisé", assignee=agent)
        self.drain()
        runner = runner_mod.Runner(self.cfg, self.db, once=True)
        runner.mediated = True

        self.assertEqual(runner.release_closed_host_lots_once(), [])
        self.assertEqual(self.assignee(ident), agent)

    def test_stopped_agent_is_left_to_753(self):
        agent = self.agent(status="stopped")
        ident = self.lot("arrêté", assignee=agent)
        self.drain()

        self.assertEqual(self.release(), [])
        self.assertEqual(self.assignee(ident), agent)


class RestrictedReleaseTest(_Base):
    def test_transaction_recheck_refuses_a_reopened_host(self):
        agent = self.agent()
        ident = self.lot("repris", assignee=agent)
        self.drain()
        self.db.execute("UPDATE host_lifecycle SET mode = 'available',"
                        " claims_open = true WHERE host = %s", (HOST,))

        done = work.release_lots(
            self.db, agent, reason="test #10392", actor="test",
            states=work.ACTIVE, item_ids=[ident],
            require_closed_host_s=work.CLOSED_HOST_LOT_GRACE_S)

        self.assertEqual(done, [])
        self.assertEqual(self.assignee(ident), agent)

    def test_states_filter_keeps_qa_even_without_item_ids(self):
        agent = self.agent()
        ready = self.lot("prêt", assignee=agent)
        reviewing = self.lot("en qa", assignee=agent, state="qa")
        self.drain()
        self.db.execute("UPDATE host_lifecycle SET mode = 'available',"
                        " claims_open = true WHERE host = %s", (HOST,))

        done = work.release_lots(self.db, agent, reason="test #10392",
                                 actor="test", states=work.ACTIVE)

        self.assertEqual([row["id"] for row in done], [ready])
        self.assertIsNone(self.assignee(ready))
        self.assertEqual(self.assignee(reviewing), agent)

    def test_item_ids_filter_releases_only_the_named_lot(self):
        agent = self.agent()
        named = self.lot("nommé", assignee=agent)
        other = self.lot("autre", assignee=agent)

        done = work.release_lots(self.db, agent, reason="test #10392",
                                 actor="test", states=work.ACTIVE,
                                 item_ids=[named])

        self.assertEqual([row["id"] for row in done], [named])
        self.assertIsNone(self.assignee(named))
        self.assertEqual(self.assignee(other), agent)


class GateSerializationTest(_Base):
    """B codex #54251/#54255 : la restitution prend la porte de l'hôte.

    Sans elle, une réouverture validée entre la lecture de `host_lifecycle` et
    l'écriture des lots laisse un tour reprendre pendant le dessaisissement.
    Le témoin tient la porte sur une connexion, ouvre les claims sans les
    committer, puis lance la restitution sur une autre : elle doit attendre la
    porte et, une fois la réouverture visible, garder le lot.
    """

    def test_release_waits_for_the_host_gate_and_sees_the_reopening(self):
        agent = self.agent()
        ident = self.lot("repris sous la porte", assignee=agent)
        self.drain()
        attempted, out = threading.Event(), []
        original = Hosts._lock_gate

        def spy(tx, host):
            attempted.set()
            return original(tx, host)

        def releaser():
            other = self.connect()
            try:
                out.append(work.release_closed_host_lots(other, actor="test"))
            finally:
                other.close()

        thread = threading.Thread(target=releaser, daemon=True)
        with mock.patch.object(Hosts, "_lock_gate", side_effect=spy):
            with self.db.transaction() as tx:
                tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                         ("host-gate:" + HOST,))
                tx.execute(
                    "UPDATE host_lifecycle SET mode = 'available',"
                    " claims_open = true, updated_at = clock_timestamp()"
                    " WHERE host = %s", (HOST,))
                thread.start()
                self.assertTrue(attempted.wait(5),
                                "the release must reach the host gate")
                thread.join(0.1)
                self.assertTrue(thread.is_alive(),
                                "the release must wait on the host gate")
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(out, [[]])
        self.assertEqual(self.assignee(ident), agent)


class DebitGestureTest(unittest.TestCase):
    CLOSED = {HOST: {"host": HOST, "mode": "draining", "since_ts": T - 3 * H,
                     "age_s": 3 * H, "reason": "host gate closed (draining)"}}

    def report(self, **extra):
        values = dict(
            items=[item(1, assignee="dev5")], milestones=[], events=[],
            agents=[{"name": "dev5", "host": HOST, "status": "idle",
                     "harness": "deepseek"}],
            now=T, hours=6, wait_s=2 * H, host_closed_since=self.CLOSED)
        values.update(extra)
        return debit.build(**values)

    def waited(self, report, kind):
        return [row for row in report["slow_waits"] if row["kind"] == kind]

    def test_hold_holder_on_closed_host_says_reassign(self):
        report = self.report(
            items=[item(1, assignee="other")],
            holds={1: {"dev5": {"by": "dev5", "since": T - 5 * H,
                                "note": "hold: en attente", "pilot": False}}})
        (row,) = self.waited(report, "hold")
        self.assertIn("réaffecter", row["gesture"])
        self.assertIn("relancer le détenteur est inopérant", row["gesture"])
        self.assertEqual(row["level"], 2)
        self.assertEqual(row["unwakeable"]["host"], HOST)
        self.assertEqual(row["unwakeable"]["age_s"], 3 * H)
        self.assertEqual(row["who"], "dev5")

    def test_hold_on_an_open_host_keeps_the_ordinary_gesture(self):
        report = self.report(
            items=[item(1, assignee="other")], host_closed_since={},
            holds={1: {"dev5": {"by": "dev5", "since": T - 5 * H,
                                "note": "hold: en attente", "pilot": False}}})
        (row,) = self.waited(report, "hold")
        self.assertNotIn("réaffecter", row["gesture"])
        self.assertNotIn("unwakeable", row)

    def test_gate_only_closure_without_an_age_still_says_reassign(self):
        # Porte de fichier / pause d'hôte : aucune preuve d'âge durable, mais
        # un tour ne peut pas plus s'y ouvrir — le geste reste « réaffecter ».
        report = self.report(
            items=[item(1, assignee="other")], host_closed_since={},
            closed_hosts=[HOST],
            holds={1: {"dev5": {"by": "dev5", "since": T - 5 * H,
                                "note": "hold: en attente", "pilot": False}}})
        (row,) = self.waited(report, "hold")
        self.assertIn("réaffecter", row["gesture"])
        self.assertIn("un temps inconnu", row["gesture"])
        self.assertIsNone(row["unwakeable"]["age_s"])

    def test_overdue_wake_on_closed_host_says_reassign(self):
        report = self.report(
            events=[event(1, 1, T - 5 * H,
                          "wake: reprise (due 2026-10-24 01:20 UTC)",
                          actor="dev5", state="build")])
        (row,) = self.waited(report, "wake_overdue")
        self.assertIn("réaffecter", row["gesture"])
        self.assertEqual(row["level"], 2)
        self.assertEqual(row["unwakeable"]["host"], HOST)

    def test_overdue_wake_on_an_open_host_keeps_the_wake_gesture(self):
        report = self.report(
            host_closed_since={},
            events=[event(1, 1, T - 5 * H,
                          "wake: reprise (due 2026-10-24 01:20 UTC)",
                          actor="dev5", state="build")])
        (row,) = self.waited(report, "wake_overdue")
        self.assertEqual(row["level"], 1)
        self.assertNotIn("unwakeable", row)


class IdleAlertTest(_Base):
    def test_idle_alert_names_the_closed_host_and_asks_to_reassign(self):
        agent = self.agent()
        ident = self.lot("immobile", assignee=agent, state="build")
        self.drain()
        st = storage.of(self.db).lot_sessions
        (actionable,) = st.actionable(agent)
        self.assertEqual(actionable["id"], ident)
        st.note_wake(agent, ident, actionable["activity_ts"])
        self.db.execute(
            "UPDATE agent_lot_sessions SET last_wake_at ="
            " now() - interval '2 hours', wake_pending_at = NULL"
            " WHERE agent = %s", (agent,))
        listing = [{"name": agent, "status": "idle", "host": HOST,
                    "mode": "execute", "last_turn_ts": 0.0,
                    "lease_live": False}]

        (alert,) = exploitation._idle_actionable_lots(self.db, listing, self.now)

        self.assertEqual(alert["host"], HOST)
        self.assertEqual(alert["host_closed"]["host"], HOST)
        text = alert_briefs._idle_actionable_lot(alert)
        self.assertIn("claims closed", text)
        self.assertIn("no turn can open", text)
        self.assertIn("inoperative", text)
        self.assertIn("reassigned", text)


if __name__ == "__main__":
    unittest.main()
