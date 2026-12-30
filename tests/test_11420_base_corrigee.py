# SPDX-License-Identifier: AGPL-3.0-only
"""#11420 (#11407 d) : base corrigée après un bloquant — sous le réglage
`chained_sublots`, le verdict bloquant d'une base réveille son agent sur la
base d'abord ; son regel sur une tête nouvelle donne à chaque sous-lot déjà
démarré sa commande `git rebase --onto <nouvelle> <ancienne> <branche>`.

Acceptation de #11407 : chaîne de trois sous-lots jouée de bout en bout dans
un vrai dépôt (prise sans attendre, bloquant sur le premier, commandes jouées,
fusion du premier, reciblage des deux autres) ; projet sans réglage : rien.
Relevé de coût des premiers lots enchaînés contre 7,88 $ et 18,6 tours."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from unittest import mock

from ameesh import chain_retarget, feature_chain, stacked_delivery, storage, work

from .test_11407_sous_lots_enchaines import _Chaine

A1, A2 = "a" * 40, "b" * 40


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


class _Base(_Chaine):
    def setUp(self):
        super().setUp()
        cfg = mock.patch.object(self.db, "cfg", self.cfg, create=True)
        cfg.start()
        self.addCleanup(cfg.stop)

    def mails(self, key, agent="claude1"):
        return [(int(r["work_item_id"]), r["body"], r["payload"])
                for r in self.db.query(
                    "SELECT work_item_id, body, payload FROM agent_mailbox"
                    " WHERE recipient = %s AND payload ? %s ORDER BY id", (agent, key))]

    def frozen(self, item, sha, agent="claude1"):
        storage.of(self.db).work.add_milestone(int(item["id"]), "frozen", sha=sha,
                                              actor="test", verdict=None, note="")
        self.db.execute("UPDATE work_items SET assignee = %s, state = 'qa',"
                        " started_at = coalesce(started_at, now()),"
                        " branch = coalesce(branch, %s) WHERE id = %s",
                        (agent, "lot/%d" % item["id"], item["id"]))
        return feature_chain.wake_at_freeze(self.db, work.get(self.db, item["id"]), sha)

    def started(self, item, branch, agent="claude1", state="build"):
        self.db.execute("UPDATE work_items SET assignee = %s, state = %s, branch = %s,"
                        " started_at = coalesce(started_at, now()) WHERE id = %s",
                        (agent, state, branch, item["id"]))

    def blocked(self, item, sha):
        return feature_chain.wake_on_blocking(self.db, work.get(self.db, item["id"]), sha)


class RegelTest(_Base):
    def pair(self, state="build"):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.frozen(base, A1)
        self.started(suite, "lot/%d-suite" % suite["id"], state=state)
        return base, suite

    def test_regel_donne_la_commande_rebase_onto(self):
        base, suite = self.pair()
        self.assertEqual(self.mails("chained_rebase"), [])
        sent = self.frozen(base, A2)
        self.assertEqual([(s["lot"], s["to"]) for s in sent], [(suite["id"], "claude1")])
        [(lot, body, payload)] = self.mails("chained_rebase")
        branch = "lot/%d-suite" % suite["id"]
        self.assertEqual(lot, suite["id"])
        self.assertEqual(payload["chained_rebase"],
                         {"dependent": suite["id"], "blocker": base["id"], "head": A2,
                          "previous": A1, "branch": branch})
        self.assertIn("git rebase --onto %s %s %s" % (A2, A1, branch), body)
        self.assertIn("git push --force-with-lease origin %s" % branch, body)
        self.assertIn("ameesh work milestone %d frozen" % suite["id"], body)
        self.assertNotIn("`", body)
        # un regel de la même tête ne redépose rien
        self.frozen(base, A2)
        self.assertEqual(len(self.mails("chained_rebase")), 1)

    def test_suite_gelee_ou_validee_aussi(self):
        for state in ("qa", "validated"):
            with self.subTest(state=state):
                self.db.execute("DELETE FROM agent_mailbox")
                base, suite = self.pair(state=state)
                self.frozen(base, A2)
                self.assertEqual([m[0] for m in self.mails("chained_rebase")], [suite["id"]])

    def test_premier_gel_ne_donne_pas_de_rebase(self):
        self.pair()
        self.assertEqual(self.mails("chained_rebase"), [])

    def test_rien_sans_reglage(self):
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.frozen(base, A1)
        self.started(suite, "lot/x")
        self.assertEqual(self.frozen(base, A2), [])
        self.assertEqual(self.blocked(base, A1), [])
        self.assertEqual(self.db.query("SELECT id FROM agent_mailbox"), [])

    def test_autre_fonctionnalite_ou_autre_agent(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        self.agent("claude2", team="nexlink")
        base = self.lot("sous-lot 1")
        ailleurs = self.lot("autre fonctionnalité")
        autre = self.lot("sous-lot 2, autre agent")
        self.dependency(ailleurs, base, feature=False)
        self.dependency(autre, base)
        self.frozen(base, A1)
        self.started(ailleurs, "lot/ailleurs")
        self.started(autre, "lot/autre", agent="claude2")
        self.assertEqual(self.frozen(base, A2), [])
        self.assertEqual(self.blocked(base, A1), [])
        self.assertEqual(self.mails("chained_rebase", "claude2"), [])


class BloquantTest(_Base):
    def test_bloquant_reveille_l_agent_sur_la_base_d_abord(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        deux = self.lot("sous-lot 2")
        trois = self.lot("sous-lot 3")
        self.dependency(deux, base)
        self.dependency(trois, base)
        self.frozen(base, A1)
        self.started(deux, "lot/deux")
        self.started(trois, "lot/trois", state="qa")
        sent = self.blocked(base, A1)
        self.assertEqual([(s["lot"], s["to"]) for s in sent], [(base["id"], "claude1")])
        [(lot, body, payload)] = self.mails("chained_blocking")
        self.assertEqual(lot, base["id"])
        self.assertTrue(payload["urgent"])
        self.assertEqual(payload["chained_blocking"]["followers"], [deux["id"], trois["id"]])
        self.assertIn("Fix it first", body)
        self.assertIn("#%d, #%d" % (deux["id"], trois["id"]), body)
        self.assertNotIn("`", body)
        # même tête relue : un seul courrier
        self.blocked(base, A1)
        self.assertEqual(len(self.mails("chained_blocking")), 1)

    def test_bloquant_sans_suite_demarree(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.frozen(base, A1)
        self.assertEqual(self.blocked(base, A1), [])

    def test_verdict_bloquant_du_chemin_de_jalon(self):
        """Le jalon `verdict blocked` appelle le réveil, sans échec possible."""
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        base = self.lot("sous-lot 1")
        suite = self.lot("sous-lot 2")
        self.dependency(suite, base)
        self.frozen(base, A1)
        self.started(suite, "lot/suite")
        work.milestone(self.db, base["id"], "verdict", verdict="blocked", sha=A1,
                       actor="relecteur")
        self.assertEqual([m[0] for m in self.mails("chained_blocking")], [base["id"]])
        with mock.patch.object(feature_chain, "wake_on_blocking", side_effect=RuntimeError):
            work.milestone(self.db, base["id"], "verdict", verdict="blocked", sha=A1,
                           actor="relecteur")


class CommandesTest(unittest.TestCase):
    def test_valeurs_douteuses_sans_commande(self):
        lot = {"id": 7, "branch": "lot/7"}
        self.assertEqual(feature_chain.rebase_commands(lot, 3, A2, []), [])
        self.assertEqual(feature_chain.rebase_commands(lot, 3, A2, [A2]), [])
        self.assertEqual(feature_chain.rebase_commands(lot, 3, "HEAD", [A1]), [])
        self.assertEqual(feature_chain.rebase_commands(
            {"id": 7, "branch": "lot/$(x)"}, 3, A2, [A1]), [])
        [script, push, refreeze] = feature_chain.rebase_commands(lot, 3, A2, [A1])
        self.assertIn("git rebase --onto %s %s lot/7" % (A2, A1), script)
        self.assertEqual(push, "git push --force-with-lease origin lot/7")
        self.assertIn("ameesh work milestone 7 frozen", refreeze)


class ChaineDeTroisTest(_Base):
    """Acceptation de #11407, dans un vrai dépôt : les commandes des
    courriers sont jouées telles quelles."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        origin = os.path.join(self.tmp.name, "origin.git")
        self.repo = os.path.join(self.tmp.name, "clone")
        git(self.tmp.name, "init", "--bare", "-q", "-b", "main", origin)
        git(self.tmp.name, "clone", "-q", origin, self.repo)
        for key, value in (("user.name", "t"), ("user.email", "t@t")):
            git(self.repo, "config", key, value)
        self.commit("a.txt", "un\n", "init")
        git(self.repo, "push", "-q", "origin", "main")
        for patcher in (mock.patch.object(chain_retarget, "_gh", side_effect=self.fake_gh),
                        mock.patch.object(work, "_project_target", return_value="main"),
                        mock.patch.object(stacked_delivery.alert_briefs, "project_pilots",
                                          return_value=["pilote"])):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.gh_calls = []

    def fake_gh(self, args):
        self.gh_calls.append(args)
        return subprocess.CompletedProcess(["gh", *args], 0, "", "")

    def commit(self, path, text, message, *, amend=False):
        with open(os.path.join(self.repo, path), "w") as handle:
            handle.write(text)
        git(self.repo, "add", path)
        git(self.repo, "commit", "-q", "-m", message, *(["--amend"] if amend else []))
        return git(self.repo, "rev-parse", "HEAD")

    def play(self, body_commands):
        for command in body_commands[:2]:
            subprocess.run(["bash", "-c", command], cwd=self.repo, check=True,
                           capture_output=True)

    def land(self, branch):
        git(self.repo, "switch", "-q", "main")
        git(self.repo, "merge", "-q", "--no-ff", "-m", "paquet " + branch, branch)
        git(self.repo, "push", "-q", "origin", "main")

    def test_chaine_de_trois_de_bout_en_bout(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        un = self.lot("sous-lot 1", branch="lot/a", branch_target="main")
        deux = self.lot("sous-lot 2")
        trois = self.lot("sous-lot 3")
        self.dependency(deux, un)
        self.dependency(trois, deux)
        self.db.execute("UPDATE work_items SET pr_ref = 'acme/demo#' || id::text"
                        " WHERE id = ANY(%s)", ([deux["id"], trois["id"]],))

        # 1. prise sans attendre : le gel de chaque sous-lot donne le suivant
        git(self.repo, "switch", "-q", "-c", "lot/a", "main")
        a1 = self.commit("a.txt", "un\ndeux\n", "base")
        git(self.repo, "push", "-q", "origin", "lot/a")
        self.assertEqual([s["lot"] for s in self.frozen(un, a1)], [deux["id"]])
        self.assertEqual(work.get(self.db, deux["id"])["assignee"], "claude1")
        git(self.repo, "switch", "-q", "-c", "lot/b")
        b1 = self.commit("b.txt", "suite\n", "sous-lot 2")
        git(self.repo, "push", "-q", "origin", "lot/b")
        self.started(deux, "lot/b")
        self.db.execute("UPDATE work_items SET branch_target = 'lot/a' WHERE id = %s",
                        (deux["id"],))
        self.assertEqual([s["lot"] for s in self.frozen(deux, b1)], [trois["id"]])
        git(self.repo, "switch", "-q", "-c", "lot/c")
        c1 = self.commit("c.txt", "fin\n", "sous-lot 3")
        git(self.repo, "push", "-q", "origin", "lot/c")
        self.started(trois, "lot/c")
        self.db.execute("UPDATE work_items SET branch_target = 'lot/b' WHERE id = %s",
                        (trois["id"],))
        self.frozen(trois, c1)

        # 2. bloquant sur le premier : la base d'abord
        self.blocked(un, a1)
        [(lot, _, payload)] = self.mails("chained_blocking")
        self.assertEqual((lot, payload["chained_blocking"]["followers"]),
                         (un["id"], [deux["id"]]))

        # 3. correctif réécrit (amend : la nouvelle tête ne descend pas de
        # l'ancienne), regel, commande jouée ; puis le suivant, en cascade
        git(self.repo, "switch", "-q", "lot/a")
        a2 = self.commit("a.txt", "un\ndeux corrigé\n", "base", amend=True)
        git(self.repo, "push", "-q", "-f", "origin", "lot/a")
        self.frozen(un, a2)
        [(lot, body, payload)] = self.mails("chained_rebase")
        self.assertEqual((lot, payload["chained_rebase"]["previous"]), (deux["id"], a1))
        self.assertIn("git rebase --onto %s %s lot/b" % (a2, a1), body)
        self.play(feature_chain.rebase_commands(work.get(self.db, deux["id"]),
                                                un["id"], a2, [a1]))
        b2 = git(self.repo, "rev-parse", "lot/b")
        self.assertEqual(git(self.repo, "rev-parse", "lot/b^"), a2)
        self.assertEqual(git(self.repo, "show", "lot/b:a.txt"), "un\ndeux corrigé")
        self.assertEqual(git(self.repo, "rev-list", "--count", "main..lot/b"), "2")
        self.frozen(deux, b2)
        self.assertEqual([m[0] for m in self.mails("chained_rebase")],
                         [deux["id"], trois["id"]])
        self.play(feature_chain.rebase_commands(work.get(self.db, trois["id"]),
                                                deux["id"], b2, [b1]))
        c2 = git(self.repo, "rev-parse", "lot/c")
        self.assertEqual(git(self.repo, "rev-parse", "lot/c^"), b2)
        self.frozen(trois, c2)
        # la commande déjà jouée se rejoue sans dommage
        self.play(feature_chain.rebase_commands(work.get(self.db, trois["id"]),
                                                deux["id"], b2, [b1]))
        self.assertEqual(git(self.repo, "rev-parse", "lot/c"), c2)

        # 4. fusion du premier, reciblage des deux autres sans geste du pilote
        self.land("lot/a")
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s", (un["id"],))
        self.assertEqual(stacked_delivery.after_merge(
            self.db, work.get(self.db, un["id"]), repo=self.repo), "")
        self.assertEqual(work.get(self.db, deux["id"])["branch_target"], "main")
        self.land("lot/b")
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = %s", (deux["id"],))
        self.assertEqual(stacked_delivery.after_merge(
            self.db, work.get(self.db, deux["id"]), repo=self.repo), "")
        self.assertEqual(work.get(self.db, trois["id"])["branch_target"], "main")
        self.assertEqual([call[-1] for call in self.gh_calls], ["main", "main"])
        self.assertEqual(self.db.query(
            "SELECT id FROM agent_mailbox WHERE recipient = 'pilote'"), [])


class CoutTest(_Base):
    def cost(self, lot, usd, *, void=None):
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, turn, usd, work_item_id, void_reason)"
            " VALUES ('claude1', 'claude', 1, %s, %s, %s)", (usd, lot["id"], void))

    def test_releve_partiel_puis_complet(self):
        self.chained("nexlink")
        self.agent("claude1", team="nexlink")
        self.assertEqual(feature_chain.cost_report(self.db)["sample"], 0)
        base = self.lot("sous-lot 1")
        suites = [self.lot("sous-lot %d" % i) for i in (2, 3)]
        for suite in suites:
            self.dependency(suite, base)
        self.frozen(base, A1)
        self.cost(suites[0], 2.0)
        self.cost(suites[0], 1.0)
        self.cost(suites[0], 50.0, void="duplicate")
        self.cost(suites[1], 3.0)
        # non livrés : hors relevé
        self.assertEqual(feature_chain.cost_report(self.db)["sample"], 0)
        self.db.execute("UPDATE work_items SET state = 'merged' WHERE id = ANY(%s)",
                        ([s["id"] for s in suites],))
        report = feature_chain.cost_report(self.db)
        self.assertEqual((report["sample"], report["complete"], report["within_reference"]),
                         (2, False, None))
        self.assertEqual([(r["lot"], r["usd"], r["turns"]) for r in report["lots"]],
                         [(suites[0]["id"], 3.0, 2), (suites[1]["id"], 3.0, 1)])
        self.assertEqual((report["usd_per_lot"], report["turns_per_lot"]), (3.0, 1.5))
        report = feature_chain.cost_report(self.db, limit=2)
        self.assertEqual((report["complete"], report["within_reference"]), (True, True))
        self.assertEqual(report["reference"], {"usd_per_lot": 7.88, "turns_per_lot": 18.6})


if __name__ == "__main__":
    unittest.main()
