# SPDX-License-Identifier: AGPL-3.0-only
"""#11700 : réveiller les lots au retour de leur hôte drainé.

#11699 range en fenêtre datée un hold qui nomme un hôte aux prises fermées,
avec pour échéance « le retour de l'hôte ». Au retour (prises rouvertes), le
balayage de libération arme le réveil échu des lots dont un hold actif nomme
exactement l'hôte et a été posé pendant la fermeture, une fois par vague :
un courrier `event` à l'assigné, le réveil programmé du lot restant intact.
La réouverture est datée par `host.claims_reopened`, écrit par le stockage,
jamais par `updated_ts`. Non concernés : alias, hold posé hôte ouvert ou
après le retour, hôte encore fermé, hold levé, lot sans assigné, retour
ancien.
"""
from __future__ import annotations

import time
import unittest
import uuid
from unittest import mock

from ameesh import db as db_mod, host_release, host_return_wake as hrw, registry, storage, work

from .support import PgTestCase

HOST = "h-ret-11700"
NOW = 1798800000.0


def control(**extra):
    row = dict(host=HOST, mode="returning", claims_open=True, generation=7,
               requested_ts=NOW - 5 * 3600, updated_ts=NOW - 60)
    row.update(extra)
    return row


def reopened(ts=NOW - 120, generation=7):
    return [{"ts": ts, "data": {"generation": generation}}]


class PureTest(unittest.TestCase):
    def test_names_host_exact_only(self):
        self.assertTrue(hrw.names_host("hold: ameesh-agents-1 idle-drained",
                                       "ameesh-agents-1"))
        self.assertTrue(hrw.names_host("attendre ameesh-agents-1.", "ameesh-agents-1"))
        for text in ("hold: AG1 idle-drained", "hold: ameesh-agents-10 down",
                     "hold: ameesh-agents-1.example down", "hold: x-ameesh-agents-1"):
            self.assertFalse(hrw.names_host(text, "ameesh-agents-1"), text)

    def test_returned_only_when_claims_reopened_recently(self):
        episode = hrw.returned(control(), reopened(), now=NOW)
        self.assertEqual(episode["reopened_ts"], NOW - 120)
        self.assertIsNotNone(hrw.returned(control(mode="available"),
                                          reopened(), now=NOW))
        for row in (control(claims_open=False), control(mode="draining"),
                    control(mode="lost"), control(requested_ts=None), None):
            self.assertIsNone(hrw.returned(row, reopened(), now=NOW), row)
        # Sans événement de la génération courante, ou trop ancien : rien.
        for events in ([], reopened(generation=6),
                       reopened(ts=NOW - 6 * 3600),
                       reopened(ts=NOW - hrw.RETURN_WAKE_WINDOW_S - 1)):
            self.assertIsNone(hrw.returned(control(), events, now=NOW), events)

    def test_reopening_is_dated_by_the_event_not_updated_ts(self):
        # Une écriture ultérieure du cycle de vie déplace `updated_ts` : la
        # réouverture reste la première de la génération.
        events = reopened(ts=NOW - 300) + reopened(ts=NOW - 100)
        episode = hrw.returned(control(updated_ts=NOW), events, now=NOW)
        self.assertEqual(episode["reopened_ts"], NOW - 300)

    def test_concerned_holds(self):
        episode = hrw.returned(control(), reopened(ts=NOW - 60), now=NOW)

        def hold(note, since, by="pilote"):
            return {by: {"by": by, "note": note, "since": since}}
        lots = [{"id": i, "state": "build", "assignee": "dev"} for i in range(1, 7)]
        lots.append({"id": 7, "state": "build", "assignee": None})
        lots.append({"id": 8, "state": "delivered", "assignee": "dev"})
        during = NOW - 3600
        holds = {
            1: hold("hold: %s idle-drained, ménage" % HOST, during),
            2: hold("hold: AG1 idle-drained", during),                    # alias
            3: hold("hold: %s lent" % HOST, NOW - 6 * 3600),               # avant
            4: hold("hold: %s lent" % HOST, NOW - 10),                     # après
            5: hold("hold: autre chose", during),
            7: hold("hold: %s" % HOST, during),                            # sans assigné
            8: hold("hold: %s" % HOST, during),                            # livré
        }
        holds[6] = {**hold("hold: rien", during, by="a"),
                    **hold("hold: attendre %s" % HOST, during + 5, by="b")}
        got = hrw.concerned(episode, lots, holds)
        self.assertEqual([(row["lot"], row["hold_by"]) for row in got],
                         [(1, "pilote"), (6, "b")])


class WakeForHostPgTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE host_lifecycle, host_lifecycle_agents,"
                        " work_items, agent_registry CASCADE")
        registry.upsert(self.db, "dev5", harness="deepseek", host="h-other-11700")
        self.api = storage.of(self.db).host_lifecycle
        # `ameesh_events` est en ajout seul : un hôte neuf par test, sans
        # réouverture héritée d'un autre test.
        self.host = "h-ret-11700-%s" % uuid.uuid4().hex[:8]

    def lot(self, title="ménage propre à l'hôte", assignee="dev5"):
        ident = work.add(self.db, title=title, app="ameesh", assignee=assignee,
                         force="test: #11700", actor="test")["id"]
        self.db.execute("UPDATE work_items SET state='build' WHERE id=%s", (ident,))
        return ident

    def drain(self):
        self.api.drain(self.host, actor="human:proprio", duration=3600, close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET requested_at=requested_at"
                        " - interval '2 hours' WHERE host=%s", (self.host,))

    def hold(self, lot, text, actor="pilote"):
        work.note(self.db, lot, text, actor=actor)

    def wake_ts(self, lot):
        return work.get(self.db, lot).get("wake_ts")

    def wakes(self, lot):
        return [e["note"] for e in work.events(self.db, lot, 50)
                if str(e.get("note") or "").startswith("host return:")]

    def mails(self, lot):
        return self.db.query(
            "SELECT recipient, body, kind FROM agent_mailbox WHERE work_item_id=%s"
            " AND payload ? 'host_return_wake' ORDER BY id", (str(lot),))

    def reopen_events(self):
        return self.db.query(
            "SELECT data FROM ameesh_events WHERE type='host.claims_reopened'"
            " AND object=%s ORDER BY id", ("host:" + self.host,))

    def test_return_wakes_the_holding_lot_once(self):
        lot, alias = self.lot(), self.lot("alias")
        self.drain()
        self.hold(lot, "hold: %s idle-drained, ménage propre à l'hôte" % self.host)
        self.hold(alias, "hold: AG1 idle-drained")
        # Encore fermé : rien.
        self.assertEqual(hrw.wake_for_host(self.db, self.host), [])
        self.api.undrain(self.host, actor="human:proprio")
        generation = self.api.get(self.host)["generation"]
        self.assertEqual([row["data"]["via"] for row in self.reopen_events()],
                         ["undrain"])
        woken = hrw.wake_for_host(self.db, self.host, actor="runner-test")
        self.assertEqual([row["lot"] for row in woken], [lot])
        mail, = self.mails(lot)
        self.assertEqual((mail["recipient"], mail["kind"]), ("dev5", "event"))
        self.assertIn(self.host, mail["body"])
        self.assertEqual(self.mails(alias), [])
        note, = self.wakes(lot)
        self.assertIn(hrw.MARK % (self.host, generation), note)
        self.assertIn("pilote", note)
        # Le réveil programmé n'est pas touché.
        self.assertIsNone(self.wake_ts(lot))
        # Idempotent pour la même vague.
        self.assertEqual(hrw.wake_for_host(self.db, self.host), [])
        self.assertEqual((len(self.wakes(lot)), len(self.mails(lot))), (1, 1))

    def test_a_future_scheduled_wake_is_kept(self):
        lot = self.lot()
        self.drain()
        self.hold(lot, "hold: %s idle-drained" % self.host)
        due = time.time() + 6 * 3600
        work.schedule_wake(self.db, lot, due, text="rendez-vous", actor="pilote")
        self.api.undrain(self.host, actor="human:proprio")
        self.assertEqual(len(hrw.wake_for_host(self.db, self.host)), 1)
        self.assertAlmostEqual(float(self.wake_ts(lot)), due, places=2)
        self.assertEqual(len(self.mails(lot)), 1)

    def test_hold_posed_after_the_reopening_is_not_woken(self):
        lot = self.lot()
        self.drain()
        self.api.undrain(self.host, actor="human:proprio")
        self.hold(lot, "hold: attendre %s" % self.host)
        # Une écriture ultérieure du cycle de vie (ici `updated_at`) ne
        # repousse pas la réouverture.
        self.db.execute("UPDATE host_lifecycle SET updated_at=clock_timestamp()"
                        " WHERE host=%s", (self.host,))
        self.assertEqual(hrw.wake_for_host(self.db, self.host), [])

    def test_a_closed_return_emits_no_reopening(self):
        self.drain()
        self.api.undrain(self.host, actor="human:proprio", claims_open=False)
        self.assertEqual(self.reopen_events(), [])
        row = self.api.get(self.host)
        self.assertTrue(self.api.open_claims(self.host, row["generation"],
                                             require_busy=False))
        self.assertEqual([r["data"]["via"] for r in self.reopen_events()],
                         ["open_claims"])

    def test_hold_posed_before_the_drain_or_lifted_is_not_woken(self):
        before, lifted = self.lot("avant"), self.lot("levé")
        self.hold(before, "hold: attendre %s" % self.host)
        self.db.execute("UPDATE work_item_events SET created_at=created_at"
                        " - interval '3 hours' WHERE work_item_id=%s", (before,))
        self.drain()
        self.hold(lifted, "hold: attendre %s" % self.host, actor="human:proprio")
        self.hold(lifted, "unhold: repris", actor="human:proprio")
        self.api.undrain(self.host, actor="human:proprio")
        self.assertEqual(hrw.wake_for_host(self.db, self.host), [])

    def test_scanner_pass_arms_the_wake(self):
        lot = self.lot()
        self.drain()
        self.hold(lot, "hold: %s idle-drained" % self.host)
        self.api.undrain(self.host, actor="human:proprio")
        with mock.patch.object(host_release, "_advance"), \
                mock.patch.object(host_release, "_canon_read",
                                  return_value=((), False)):
            host_release.once(self.cfg, self.db, local_host=None,
                              actor="runner-test")
        self.assertEqual(len(self.mails(lot)), 1)
        self.assertEqual(len(self.wakes(lot)), 1)

    def reconciled(self):
        """Ce que fait `reconcile_loss` : l'hôte perdu repasse directement
        `available` prises ouvertes, et la réouverture est journalisée."""
        from ameesh.storage.postgres import host_lifecycle as pg
        with self.db.transaction() as tx:
            row = tx.query(
                "UPDATE host_lifecycle SET mode='available', claims_open=true,"
                " release_state='busy', updated_at=clock_timestamp()"
                " WHERE host=%s RETURNING generation", (self.host,))[0]
            pg._claims_reopened(tx, self.host, row["generation"], None,
                                "reconcile")

    def test_mediated_reconciled_host_is_served_by_the_server_pass(self):
        """Revue B : un hôte médié rouvert directement `available` n'est ni
        `draining`/`returning` ni l'hôte local du serveur ; la passe du
        serveur médié le sert quand même."""
        from ameesh.mediated_executor import server
        lot = self.lot()
        self.drain()
        self.hold(lot, "hold: %s perdu, ménage propre à l'hôte" % self.host)
        self.reconciled()
        with mock.patch.object(server, "mediated_hosts",
                               return_value=[self.host]), \
                mock.patch.object(host_release, "_canon_read",
                                  return_value=((), False)):
            server.release_once(self.cfg, self.db)
        self.assertEqual(len(self.mails(lot)), 1)
        self.assertEqual(len(self.wakes(lot)), 1)

    def test_an_available_host_of_another_runner_keeps_its_scan_slot(self):
        lot = self.lot()
        self.drain()
        self.hold(lot, "hold: attendre %s" % self.host)
        self.reconciled()
        with mock.patch.object(host_release, "_canon_read",
                               return_value=((), False)):
            result = host_release.once(self.cfg, self.db, local_host=None,
                                       actor="runner-test")
        self.assertEqual(result["hosts"], [])
        self.assertEqual(len(self.mails(lot)), 1)
        self.assertEqual(self.db.query(
            "SELECT host FROM host_release_locks WHERE host=%s",
            (self.host,)), [])

    def test_a_served_wave_is_not_read_again(self):
        lot = self.lot()
        self.drain()
        self.hold(lot, "hold: attendre %s" % self.host)
        self.reconciled()
        # Aucune transaction antérieure ouverte (un autre banc sur la même
        # base en garderait une) : la vague se clôt à cette passe.
        settled = mock.patch.object(
            storage.of(self.db).host_lifecycle.__class__,
            "transactions_open_since", return_value=False)
        with settled:
            self.assertEqual(len(hrw.wake_for_host(self.db, self.host)), 1)
        with mock.patch.object(storage.of(self.db).operations.__class__,
                               "open_lots_activity",
                               side_effect=AssertionError("relu")):
            self.assertEqual(hrw.wake_for_host(self.db, self.host), [])

    def test_a_hold_committed_after_the_pass_is_still_woken(self):
        """Revue B : un hold posé dans une transaction commencée avant la
        réouverture, commité après une passe, n'est pas perdu : la passe qui
        ne le voit pas ne clôt pas la vague, la suivante le réveille."""
        lot = self.lot()
        self.drain()
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        with other.transaction() as tx:
            work.note(tx, lot, "hold: attendre %s" % self.host, actor="pilote")
            self.reconciled()
            self.assertEqual(hrw.wake_for_host(self.db, self.host), [])
            self.assertEqual(self.db.query(
                "SELECT id FROM ameesh_events WHERE type=%s AND object=%s",
                (hrw.DONE_EVENT, "host:" + self.host)), [])
        woken = hrw.wake_for_host(self.db, self.host)
        self.assertEqual([row["lot"] for row in woken], [lot])
        self.assertEqual(len(self.mails(lot)), 1)
        self.assertEqual(hrw.wake_for_host(self.db, self.host), [])

    def unprivileged_reader(self):
        """Lecture de `pg_stat_activity` par un rôle sans pg_read_all_stats
        (rôle d'exécuteur par hôte) : les sessions des autres rôles y sont
        masquées."""
        q = db_mod.quote_ident
        role = "t_ret_11700_%s" % uuid.uuid4().hex[:8]
        self.db.execute("CREATE ROLE %s NOLOGIN" % q(role))
        self.addCleanup(self.db.execute, "DROP ROLE %s" % q(role))
        db = self.db

        class Reader:
            def query(self, sql, params=()):
                with db.transaction() as tx:
                    tx.execute("SET LOCAL ROLE %s" % q(role))
                    return tx.query(sql, params)
        return type(self.api)(Reader())

    def test_a_masked_session_is_unknown_not_settled(self):
        """Revue B : une transaction d'un autre rôle, masquée au lecteur,
        n'est jamais lue comme close."""
        reader = self.unprivileged_reader()
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        with other.transaction() as tx:
            tx.query("SELECT 1")
            self.assertIsNone(reader.transactions_open_since(time.time()))
            self.assertTrue(self.api.transactions_open_since(time.time()))

    def test_a_hold_of_another_role_committed_after_the_pass_is_woken(self):
        """Revue B : l'écrivain d'un autre rôle ouvre sa transaction avant la
        réouverture et y pose le hold ; le lecteur sans pg_read_all_stats ne
        clôt pas la vague, la passe après le commit réveille le lot."""
        reader = self.unprivileged_reader()
        lot = self.lot()
        self.drain()
        other = db_mod.connect(self.__class__.cfg)
        self.addCleanup(other.close)
        masked = mock.patch.object(
            type(self.api), "transactions_open_since",
            new=lambda _self, ts, read=reader.transactions_open_since: read(ts))
        with masked:
            with other.transaction() as tx:
                work.note(tx, lot, "hold: attendre %s" % self.host, actor="pilote")
                self.reconciled()
                self.assertEqual(hrw.wake_for_host(self.db, self.host), [])
                self.assertEqual(self.db.query(
                    "SELECT id FROM ameesh_events WHERE type=%s AND object=%s",
                    (hrw.DONE_EVENT, "host:" + self.host)), [])
            woken = hrw.wake_for_host(self.db, self.host)
        self.assertEqual([row["lot"] for row in woken], [lot])
        self.assertEqual(len(self.mails(lot)), 1)

    def test_a_failing_wake_never_stops_the_scanner(self):
        self.drain()
        self.api.undrain(self.host, actor="human:proprio")
        with mock.patch.object(host_release, "_advance"), \
                mock.patch.object(host_release, "_canon_read",
                                  return_value=((), False)), \
                mock.patch.object(hrw, "wake_for_host", side_effect=RuntimeError):
            result = host_release.once(self.cfg, self.db, local_host=None,
                                       actor="runner-test")
        self.assertEqual(result["hosts"], [self.host])



class ReopenedTimestampPgTest(PgTestCase):
    def test_the_event_dates_the_reopening_not_the_transaction_start(self):
        """Revue B : une transaction de retour commencée avant un hold (ou
        le drain), qui attend le verrou de l'hôte, date la réouverture au
        moment où elle a lieu, pas au début de la transaction."""
        from ameesh.storage.postgres import host_lifecycle as pg
        host = "h-ts-11700-%s" % uuid.uuid4().hex[:8]
        with self.db.transaction() as tx:
            started = float(tx.query(
                "SELECT extract(epoch from now())::float8 AS started_ts")[0]["started_ts"])
            tx.query("SELECT pg_sleep(0.3)")
            pg._claims_reopened(tx, host, 1, 1, "test")
        event, = storage.of(self.db).events.recent_type(
            hrw.REOPENED_EVENT, 1, 5, object="host:" + host)
        self.assertGreaterEqual(float(event["ts"]) - started, 0.25)


if __name__ == "__main__":
    unittest.main()
