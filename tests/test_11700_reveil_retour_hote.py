# SPDX-License-Identifier: AGPL-3.0-only
"""#11700 : réveiller les lots au retour de leur hôte drainé.

#11699 range en fenêtre datée un hold qui nomme un hôte aux prises fermées,
avec pour échéance « le retour de l'hôte ». Au retour (prises rouvertes), le
balayage de libération arme le réveil échu des lots dont un hold actif nomme
exactement l'hôte et a été posé pendant la fermeture, une fois par vague.
Non concernés : alias, hold posé hôte ouvert ou après le retour, hôte encore
fermé, hold levé, lot sans assigné, retour ancien.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from ameesh import host_release, host_return_wake as hrw, registry, storage, work

from .support import PgTestCase

HOST = "h-ret-11700"
NOW = 1798800000.0


def control(**extra):
    row = dict(host=HOST, mode="returning", claims_open=True, generation=7,
               requested_ts=NOW - 5 * 3600, updated_ts=NOW - 60)
    row.update(extra)
    return row


class PureTest(unittest.TestCase):
    def test_names_host_exact_only(self):
        self.assertTrue(hrw.names_host("hold: ameesh-agents-1 idle-drained",
                                       "ameesh-agents-1"))
        self.assertTrue(hrw.names_host("attendre ameesh-agents-1.", "ameesh-agents-1"))
        for text in ("hold: AG1 idle-drained", "hold: ameesh-agents-10 down",
                     "hold: ameesh-agents-1.example down", "hold: x-ameesh-agents-1"):
            self.assertFalse(hrw.names_host(text, "ameesh-agents-1"), text)

    def test_returned_only_when_claims_reopened_recently(self):
        self.assertIsNotNone(hrw.returned(control(), now=NOW))
        self.assertIsNotNone(hrw.returned(control(mode="available"), now=NOW))
        for row in (control(claims_open=False), control(mode="draining"),
                    control(mode="lost"), control(requested_ts=None),
                    control(updated_ts=NOW - hrw.RETURN_WAKE_WINDOW_S - 1), None):
            self.assertIsNone(hrw.returned(row, now=NOW), row)

    def test_concerned_holds(self):
        episode = hrw.returned(control(), now=NOW)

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

    def lot(self, title="ménage propre à l'hôte", assignee="dev5"):
        ident = work.add(self.db, title=title, app="ameesh", assignee=assignee,
                         force="test: #11700", actor="test")["id"]
        self.db.execute("UPDATE work_items SET state='build' WHERE id=%s", (ident,))
        return ident

    def drain(self):
        self.api.drain(HOST, actor="human:proprio", duration=3600, close_claims=True)
        self.db.execute("UPDATE host_lifecycle SET requested_at=requested_at"
                        " - interval '2 hours' WHERE host=%s", (HOST,))

    def hold(self, lot, text, actor="pilote"):
        work.note(self.db, lot, text, actor=actor)

    def wake_ts(self, lot):
        return work.get(self.db, lot).get("wake_ts")

    def wakes(self, lot):
        return [e["note"] for e in work.events(self.db, lot, 50)
                if str(e.get("note") or "").startswith("wake:")]

    def test_return_wakes_the_holding_lot_once(self):
        lot, alias = self.lot(), self.lot("alias")
        self.drain()
        self.hold(lot, "hold: %s idle-drained, ménage propre à l'hôte" % HOST)
        self.hold(alias, "hold: AG1 idle-drained")
        # Encore fermé : rien.
        self.assertEqual(hrw.wake_for_host(self.db, HOST), [])
        self.assertIsNone(self.wake_ts(lot))
        self.api.undrain(HOST, actor="human:proprio")
        woken = hrw.wake_for_host(self.db, HOST, actor="runner-test")
        self.assertEqual([row["lot"] for row in woken], [lot])
        self.assertLessEqual(float(self.wake_ts(lot)), time.time())
        self.assertIsNone(self.wake_ts(alias))
        note, = self.wakes(lot)
        generation = self.api.get(HOST)["generation"]
        self.assertIn(hrw.MARK % (HOST, generation), note)
        self.assertIn("pilote", note)
        # Idempotent pour la même vague.
        self.assertEqual(hrw.wake_for_host(self.db, HOST), [])
        self.assertEqual(len(self.wakes(lot)), 1)

    def test_hold_posed_before_the_drain_or_lifted_is_not_woken(self):
        before, lifted = self.lot("avant"), self.lot("levé")
        self.hold(before, "hold: attendre %s" % HOST)
        self.db.execute("UPDATE work_item_events SET created_at=created_at"
                        " - interval '3 hours' WHERE work_item_id=%s", (before,))
        self.drain()
        self.hold(lifted, "hold: attendre %s" % HOST, actor="human:proprio")
        self.hold(lifted, "unhold: repris", actor="human:proprio")
        self.api.undrain(HOST, actor="human:proprio")
        self.assertEqual(hrw.wake_for_host(self.db, HOST), [])

    def test_scanner_pass_arms_the_wake(self):
        lot = self.lot()
        self.drain()
        self.hold(lot, "hold: %s idle-drained" % HOST)
        self.api.undrain(HOST, actor="human:proprio")
        with mock.patch.object(host_release, "_advance"), \
                mock.patch.object(host_release, "_canon_read",
                                  return_value=((), False)):
            host_release.once(self.cfg, self.db, local_host=None,
                              actor="runner-test")
        self.assertIsNotNone(self.wake_ts(lot))
        self.assertEqual(len(self.wakes(lot)), 1)

    def test_a_failing_wake_never_stops_the_scanner(self):
        self.drain()
        self.api.undrain(HOST, actor="human:proprio")
        with mock.patch.object(host_release, "_advance"), \
                mock.patch.object(host_release, "_canon_read",
                                  return_value=((), False)), \
                mock.patch.object(hrw, "wake_for_host", side_effect=RuntimeError):
            result = host_release.once(self.cfg, self.db, local_host=None,
                                       actor="runner-test")
        self.assertEqual(result["hosts"], [HOST])


if __name__ == "__main__":
    unittest.main()
