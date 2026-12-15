# SPDX-License-Identifier: AGPL-3.0-only
"""#10609 : « Lot #N prêt pour le paquet » d'un auteur à son pilote, pendant
que `paquet-auto` compose, part en info.

Mesure de l'auditeur (#10453, 15/12) : environ 5 tours de mesh-design par jour
ouverts par ces avis, sans geste. Un urgent, une question, une réponse, un lot
non `validated` ou un projet sans porteur automatique récent gardent le réveil.
"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import mail


CARRIER = "Paquet horaire h-20261215-10 — composition automatique (§11 bis, §12)"


class FakeWork:
    def __init__(self, lot, pilot_rows):
        self.lot = lot
        self.pilot_rows = pilot_rows

    def get_brief(self, item_id):
        return self.lot

    def items(self, *, state, assignee, limit):
        return self.pilot_rows if assignee == "pilot" else []


class PacketReadyNoticeTest(unittest.TestCase):
    def setUp(self):
        self.lot = {"id": 42, "state": "validated", "assignee": "author",
                    "app": "ameesh", "branch": "lot/42-x", "title": "x"}
        self.rows = [{"title": CARRIER, "app": "ameesh",
                      "created_ts": time.time() - 600}]

    def notice(self, *, kind="notify", payload=None, lot="42",
               body="Lot #42 prêt pour le paquet, gel abc.", sender="author",
               recipient="pilot"):
        fake = SimpleNamespace(work=FakeWork(self.lot, self.rows))
        with mock.patch.object(mail.storage, "of", return_value=fake), \
                mock.patch.object(mail.storage, "is_remote", return_value=False):
            return mail._packet_ready_notice(object(), sender, recipient, kind,
                                             payload, lot, body)

    def test_ready_notice_during_paquet_auto_is_passive(self):
        self.assertTrue(self.notice())

    def test_gesture_signals_keep_the_wake(self):
        for kwargs in ({"payload": {"urgent": True}}, {"payload": {"human": True}},
                       {"body": "Lot #42 prêt : tu peux le prendre ?"},
                       {"kind": "request"}, {"lot": None}, {"sender": "human:x"},
                       {"sender": "other"}, {"recipient": "someone"}):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.notice(**kwargs))

    def test_lot_not_validated_keeps_the_wake(self):
        for state in ("qa", "build", "blocked"):
            with self.subTest(state=state):
                self.lot["state"] = state
                self.assertFalse(self.notice())

    def test_no_recent_automatic_carrier_keeps_the_wake(self):
        for rows in ([], [dict(self.rows[0], created_ts=time.time() - 4 * 3600)],
                     [dict(self.rows[0], app="nexlink")],
                     [dict(self.rows[0], title="Paquet horaire h-20261215-10")]):
            with self.subTest(rows=rows):
                self.rows[:] = rows
                self.assertFalse(self.notice())

    def test_unreadable_lot_keeps_the_wake(self):
        fake = SimpleNamespace(work=mock.Mock(get_brief=mock.Mock(side_effect=RuntimeError)))
        with mock.patch.object(mail.storage, "of", return_value=fake), \
                mock.patch.object(mail.storage, "is_remote", return_value=False):
            self.assertFalse(mail._packet_ready_notice(
                object(), "author", "pilot", "notify", None, "42", "prêt"))

    def test_send_marks_the_notice_info(self):
        box = mock.Mock()
        box.send.return_value = {"id": 9}
        fake = SimpleNamespace(work=FakeWork(self.lot, self.rows), mailbox=box)
        with mock.patch.object(mail.storage, "of", return_value=fake), \
                mock.patch.object(mail.storage, "is_remote", return_value=False), \
                mock.patch.object(mail, "_recipient_primary", side_effect=lambda db, r: r), \
                mock.patch("ameesh.agent_names.resolve", side_effect=lambda n, **_: n), \
                mock.patch.object(mail, "_review_notice_head", return_value=""), \
                mock.patch.object(mail, "_block_verdict_heads", return_value=[]):
            mail.send(object(), "author", "pilot", "Lot #42 prêt pour le paquet.",
                      work_item_id="42", thread=False)
            payload = box.send.call_args.kwargs["payload"]
            self.assertEqual(payload, {"info": True, "packet_auto": True})
            mail.send(object(), "author", "pilot", "Lot #42 prêt pour le paquet.",
                      work_item_id="42", thread=False, payload={"urgent": True})
            self.assertEqual(box.send.call_args.kwargs["payload"], {"urgent": True})


if __name__ == "__main__":
    unittest.main()
