# SPDX-License-Identifier: AGPL-3.0-only
"""#11417 (#11407 a) : au gel d'un sous-lot, sous le réglage `chained_sublots`,
le même agent est réveillé sur le sous-lot suivant de la fonctionnalité, avec
la tête gelée et la commande de branche empilée.

Témoins : réveil émis sous réglage, aucun sans réglage, aucun pour une autre
fonctionnalité."""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import feature_chain, work

from .test_11407_sous_lots_enchaines import _Chaine


class ReveilAuGelTest(_Chaine):
    def wakes(self, agent="claude1"):
        return [(int(r["work_item_id"]), r["body"], r["payload"])
                for r in self.db.query(
                    "SELECT work_item_id, body, payload FROM agent_mailbox"
                    " WHERE recipient = %s AND payload ? 'chained_sublot'"
                    " ORDER BY id", (agent,))]

    def frozen(self, item, agent="claude1"):
        """Le gel du stockage (`freeze`), puis le réveil du chemin de gel."""
        self.freeze(item, agent)
        head = "%040x" % int(item["id"])
        with mock.patch.object(self.db, "cfg", self.cfg, create=True):
            return feature_chain.wake_at_freeze(self.db, work.get(self.db, item["id"]), head)

    def test_reveil_sous_reglage(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)

        sent = self.frozen(base)
        head = "%040x" % int(base["id"])
        self.assertEqual([(s["lot"], s["to"]) for s in sent], [(suite["id"], "claude1")])
        [(lot, body, payload)] = self.wakes()
        self.assertEqual(lot, suite["id"])
        branch = "lot/%d-sur-%d" % (suite["id"], base["id"])
        self.assertEqual(payload["chained_sublot"],
                         {"dependent": suite["id"], "blocker": base["id"],
                          "head": head, "branch": branch})
        self.assertIn("git switch -c %s %s" % (branch, head), body)
        self.assertIn("ameesh work branch %d %s" % (suite["id"], branch), body)
        self.assertIn("ameesh work assign %d claude1" % suite["id"], body)
        self.assertNotIn("`", body)
        # un regel de la même tête ne redépose rien
        self.frozen(base)
        self.assertEqual(len(self.wakes()), 1)

    def test_suite_deja_assignee_garde_sa_branche(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.db.execute("UPDATE work_items SET assignee = 'claude1',"
                        " branch = 'lot/%s-suite' WHERE id = %%s" % suite["id"],
                        (suite["id"],))

        self.frozen(base)
        [(lot, body, payload)] = self.wakes()
        self.assertEqual(payload["chained_sublot"]["branch"], "lot/%d-suite" % suite["id"])
        self.assertNotIn("work assign", body)

    def test_aucun_reveil_sans_reglage(self):
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.assertEqual(self.frozen(base), [])
        # un autre projet porte le réglage : celui-ci reste muet
        self.chained("ailleurs")
        self.assertEqual(self.frozen(base), [])
        self.assertEqual(self.wakes(), [])

    def test_aucun_reveil_pour_une_autre_fonctionnalite(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        ailleurs = self.lot("autre fonctionnalité")
        self.dependency(ailleurs, base, feature=False)
        self.part_of(base, self.feature("A"))
        self.part_of(ailleurs, self.feature("B"))
        self.assertEqual(self.frozen(base), [])
        self.assertEqual(self.wakes(), [])

    def test_aucun_reveil_si_un_autre_prerequis_retient(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        self.agent("claude2", team="nexlink")
        base = self.lot("sous-lot 1")
        autre = self.lot("sous-lot 1 bis")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.dependency(suite, autre)
        self.db.execute("UPDATE work_items SET state = 'build', assignee = 'claude2',"
                        " started_at = now() WHERE id = %s", (autre["id"],))
        self.assertEqual(self.frozen(base), [])

    def test_suite_d_un_autre_agent_ou_porteur_humain(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        self.agent("claude2", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.db.execute("UPDATE work_items SET assignee = 'claude2' WHERE id = %s",
                        (suite["id"],))
        self.assertEqual(self.frozen(base), [])
        self.db.execute("UPDATE work_items SET assignee = NULL WHERE id = %s",
                        (suite["id"],))
        self.assertEqual(self.frozen(base, agent="human:proprio"), [])


if __name__ == "__main__":
    unittest.main()
