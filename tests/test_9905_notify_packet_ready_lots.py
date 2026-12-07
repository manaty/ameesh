# SPDX-License-Identifier: AGPL-3.0-only
"""#9905 : l'alerte `packet_ready_waiting` est remise au pilote.

`exploitation._packet_ready_waiting` (#7759) pose `lots=[{"lot": id, …}]` ;
`Notifier._brief_agents` lisait les titres par `int(lot)` : l'entrée dict
levait, l'alerte était journalisée « mail to agents not prepared » et aucun
brief ne partait (journal ameesh-role-alerts AG2, 06/12).

Témoins :
* une alerte à entrées dict prépare le courrier, avec les titres des lots, et
  le pilote le reçoit ;
* les entrées entières (contrat historique) restent lues ;
* une entrée illisible est sautée sans faire tomber le courrier.
"""
from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import alert_briefs, mail, notify, storage


class PacketReadyLotsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = SimpleNamespace(canon=(), state_dir=self.tmp.name)
        self.store = mock.Mock()
        self.listing = [dict(name=n, team="ameesh", mode="execute")
                        for n in ("dev", "pilot", "auditeur")]
        self.store.operations.listing.side_effect = lambda: self.listing
        self.store.work.get.side_effect = lambda ident: {"title": "lot %d" % ident}
        for target, attr, value in ((storage, "of", self.store),
                                    (mail, "send", 1),
                                    (notify.fil, "record", "thread-id")):
            patch = mock.patch.object(target, attr, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.send = mail.send
        patch = mock.patch.object(alert_briefs, "briefs",
                                  side_effect=lambda alert, *a, **k: {"pilot": alert["detail"]})
        self.briefs = patch.start()
        self.addCleanup(patch.stop)
        self.logs = []
        self.notifier = notify.Notifier(self.cfg, notify.parse_config({"default": []}),
                                        sender=object(), log=self.logs.append)

    def alert(self, lots):
        return dict(type="packet_ready_waiting", agent=None, since=1000.0,
                    value=1, threshold=0, project="ameesh", lots=lots,
                    next_slot=2000.0, orchestrators=["pilot"],
                    detail="2 ready packet candidate(s) of ameesh wait for a packet")

    def titles(self):
        return self.briefs.call_args.args[2]

    def test_entrees_dict_remises_au_pilote(self):
        lots = [{"lot": 9001, "next_slot": 2000.0, "missed": {"count": 1}},
                {"lot": 9002, "next_slot": 2000.0}]
        self.notifier._brief_agents(object(), [self.alert(lots)], None, 10000)
        self.assertFalse([line for line in self.logs if "not prepared" in line], self.logs)
        self.assertEqual(self.titles(), {9001: "lot 9001", 9002: "lot 9002"})
        self.assertEqual(sorted(call.args[2] for call in self.send.call_args_list), ["pilot"])
        self.assertEqual(self.send.call_args.kwargs["payload"]["lots"], [9001, 9002])

    def test_entrees_entieres_et_illisibles(self):
        self.assertEqual(
            notify._alert_lot_ids({"lots": [7, "8", {"lot": 9}, {"x": 1}, None, "a", 7]}),
            [7, 8, 9])
        self.assertEqual(notify._alert_lot_ids({}), [])


if __name__ == "__main__":
    unittest.main()
