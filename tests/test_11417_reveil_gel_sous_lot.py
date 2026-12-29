# SPDX-License-Identifier: AGPL-3.0-only
"""#11417 (#11407 a) : au gel d'un sous-lot, sous le réglage `chained_sublots`,
le même agent est réveillé sur le sous-lot suivant de la fonctionnalité, avec
la tête gelée et la commande de branche empilée.

Témoins : réveil émis sous réglage, aucun sans réglage, aucun pour une autre
fonctionnalité."""
from __future__ import annotations

import os
import subprocess
import tempfile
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
                          "head": head, "branch": branch, "reserved": False})
        for command in feature_chain.branch_commands(suite, base["id"], head):
            self.assertIn(command, body)
        self.assertIn("ameesh work branch %d %s" % (suite["id"], branch), body)
        # revue B de mty-amh-docs-01 : le réveil prend le sous-lot par la prise
        # gardée, aucune commande `work assign` (sans exemption) n'est prescrite
        self.assertEqual(self.assignee(suite), "claude1")
        self.assertNotIn("work assign", body)
        self.assertIn("is yours", body)
        self.assertNotIn("`", body)
        # un regel de la même tête ne redépose rien
        self.frozen(base)
        self.assertEqual(len(self.wakes()), 1)

    def assignee(self, item):
        return work.get(self.db, item["id"]).get("assignee")

    def test_empreinte_chevauchee_prise_au_gel(self):
        """Revue B de mty-amh-docs-01 (#272378) : empreintes chevauchées avec
        la base gelée en `qa` — la prise du réveil passe, comme la passe."""
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.footprint(base, "src/ameesh/backlog.py")
        self.footprint(suite, "src/ameesh")
        self.dependency(suite, base)

        self.assertEqual([s["lot"] for s in self.frozen(base)], [suite["id"]])
        self.assertEqual(self.assignee(suite), "claude1")
        [(_, body, payload)] = self.wakes()
        self.assertFalse(payload["chained_sublot"]["reserved"])
        self.assertNotIn("work assign", body)

    def test_prise_refusee_reste_reservee_sans_commande_de_prise(self):
        """Prise refusée sous verrou (plafond §4) : le courrier dit la
        réservation, sans prescrire de geste qui échouerait."""
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        from ameesh import backlog
        with mock.patch.object(backlog, "_assign_ready", return_value=None):
            self.assertEqual([s["lot"] for s in self.frozen(base)], [suite["id"]])
        self.assertIsNone(self.assignee(suite))
        [(_, body, payload)] = self.wakes()
        self.assertTrue(payload["chained_sublot"]["reserved"])
        self.assertIn("reserved to you", body)
        self.assertNotIn("work assign", body)

    def test_regel_donne_l_ancienne_base(self):
        """Le regel sur une tête nouvelle nomme l'ancienne tête gelée comme
        base du `rebase --onto` (jalons `frozen` du prérequis)."""
        from ameesh import storage
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.frozen(base)
        ancienne = "%040x" % int(base["id"])
        nouvelle = "%040x" % (int(base["id"]) + 4096)
        storage.of(self.db).work.add_milestone(
            int(base["id"]), "frozen", sha=nouvelle, actor="test", verdict=None, note="")
        with mock.patch.object(self.db, "cfg", self.cfg, create=True):
            feature_chain.wake_at_freeze(self.db, work.get(self.db, base["id"]), nouvelle)
        bodies = [body for _, body, _ in self.wakes()]
        self.assertEqual(len(bodies), 2)
        self.assertIn("git rebase --onto %s %s" % (nouvelle, ancienne), bodies[1])
        self.assertNotIn("git rebase --onto 0", bodies[0])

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


class CommandesDeBrancheTest(unittest.TestCase):
    """Les commandes du réveil jouées dans un vrai clone : branche absente,
    puis branche déjà présente avec du travail (regel sur une tête nouvelle)."""

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name):
        with open(os.path.join(self.repo, name), "w") as f:
            f.write(name)
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def play(self, lot, blocker, head, previous=(), check=True):
        commands = feature_chain.branch_commands(lot, blocker, head, previous)
        self.assertTrue(commands)
        for command in commands:
            done = subprocess.run(["sh", "-c", command], cwd=self.repo, check=check,
                                  capture_output=True, text=True)
        return done

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.git("init", "-q", "-b", "lot/1")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")

    def test_branche_absente_puis_existante(self):
        lot = {"id": 2}
        head = self.commit("base")
        self.play(lot, 1, head)
        self.assertEqual(self.git("branch", "--show-current"), "lot/2-sur-1")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        travail = self.commit("travail")
        # le prérequis est regelé sur une tête nouvelle
        self.git("switch", "-q", "lot/1")
        nouvelle = self.commit("correctif")
        self.play(lot, 1, nouvelle, previous=[head])
        self.assertEqual(self.git("branch", "--show-current"), "lot/2-sur-1")
        self.git("merge-base", "--is-ancestor", nouvelle, "HEAD")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "travail")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), travail)

    def test_branche_declaree_deja_presente(self):
        head = self.commit("base")
        self.git("switch", "-q", "-c", "lot/2-suite")
        self.commit("travail")
        self.git("switch", "-q", "lot/1")
        self.play({"id": 2, "branch": "lot/2-suite"}, 1, head)
        self.assertEqual(self.git("branch", "--show-current"), "lot/2-suite")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "travail")

    def test_regel_non_descendant_ne_rejoue_pas_l_ancienne_base(self):
        """Revues B #272400 et docs-01 (29965a6688f1) : A amendé en B ; seul
        le travail du sous-lot est transplanté sur B, A n'est pas rejoué."""
        lot = {"id": 2}
        self.commit("socle")
        ancienne = self.commit("defaut")
        self.play(lot, 1, ancienne)
        self.commit("travail")
        self.git("switch", "-q", "lot/1")
        os.remove(os.path.join(self.repo, "defaut"))
        with open(os.path.join(self.repo, "corrige"), "w") as f:
            f.write("corrige")
        self.git("add", "-A")
        self.git("commit", "-q", "--amend", "-m", "corrige")
        nouvelle = self.git("rev-parse", "HEAD")
        self.assertNotEqual(
            subprocess.run(["git", "merge-base", "--is-ancestor", ancienne, nouvelle],
                           cwd=self.repo).returncode, 0)
        # l'ancienne base est la plus récente des têtes gelées antérieures
        self.play(lot, 1, nouvelle, previous=["%040x" % 7, ancienne])
        self.assertEqual(self.git("branch", "--show-current"), "lot/2-sur-1")
        self.assertEqual(self.git("rev-parse", "HEAD~1"), nouvelle)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "travail")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "defaut")))
        # rejouée, la commande reprend la branche déjà posée sur la tête
        tip = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "lot/1")
        self.play(lot, 1, nouvelle, previous=[ancienne])
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)

    def test_base_inconnue_arret_explicite(self):
        """Branche présente, empilée sur aucun gel connu : arrêt, rien touché."""
        self.commit("socle")
        self.git("switch", "-q", "-c", "lot/2-suite")
        travail = self.commit("travail")
        self.git("switch", "-q", "lot/1")
        head = self.commit("autre")
        done = self.play({"id": 2, "branch": "lot/2-suite"}, 1, head, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("stop: lot/2-suite is not stacked", done.stderr)
        self.assertEqual(self.git("branch", "--show-current"), "lot/1")
        self.assertEqual(self.git("rev-parse", "lot/2-suite"), travail)

    def test_valeurs_douteuses_sans_commande(self):
        self.assertEqual(feature_chain.branch_commands({"id": 2}, 1, "HEAD"), [])
        self.assertEqual(feature_chain.branch_commands(
            {"id": 2, "branch": "x;rm -rf /"}, 1, "%040x" % 1), [])


if __name__ == "__main__":
    unittest.main()
