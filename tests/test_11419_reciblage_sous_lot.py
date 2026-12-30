# SPDX-License-Identifier: AGPL-3.0-only
"""#11419 (#11407 c) : base fusionnée — sous le réglage `chained_sublots`, le
sous-lot suivant de la fonctionnalité est reciblé sans geste du pilote quand
son rebase sur la cible est à arbre identique ; sinon son agent est réveillé
avec les commandes.

Témoins : reciblage à arbre identique, réveil sinon (conflit, base écrasée),
réservation de migration laissée au pilote, rien sans réglage."""
from __future__ import annotations

import os
import subprocess
import tempfile
from unittest import mock

from ameesh import chain_retarget, stacked_delivery, work

from .test_11407_sous_lots_enchaines import _Chaine


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


class ReciblageTest(_Chaine):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.origin = os.path.join(self.tmp.name, "origin.git")
        self.repo = os.path.join(self.tmp.name, "clone")
        git(self.tmp.name, "init", "--bare", "-q", "-b", "main", self.origin)
        git(self.tmp.name, "clone", "-q", self.origin, self.repo)
        for key, value in (("user.name", "t"), ("user.email", "t@t")):
            git(self.repo, "config", key, value)
        self.commit("a.txt", "un\n", "init")
        git(self.repo, "push", "-q", "origin", "main")
        self.gh = mock.patch.object(chain_retarget, "_gh", side_effect=self.fake_gh)
        self.gh.start()
        self.addCleanup(self.gh.stop)
        self.gh_calls = []
        target = mock.patch.object(work, "_project_target", return_value="main")
        target.start()
        self.addCleanup(target.stop)
        pilots = mock.patch.object(stacked_delivery.alert_briefs, "project_pilots",
                                   return_value=["pilote"])
        pilots.start()
        self.addCleanup(pilots.stop)
        cfg = mock.patch.object(self.db, "cfg", self.cfg, create=True)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.agent("claude1", team="nexlink")

    def fake_gh(self, args):
        self.gh_calls.append(args)
        return subprocess.CompletedProcess(["gh", *args], 0, "", "")

    def commit(self, path, text, message):
        with open(os.path.join(self.repo, path), "w") as handle:
            handle.write(text)
        git(self.repo, "add", path)
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def chain(self, *, sub_file="b.txt"):
        """Base `lot/a` gelée, sous-lot `lot/b` empilé dessus, poussés."""
        git(self.repo, "switch", "-q", "-c", "lot/a", "main")
        head_a = self.commit("a.txt", "un\ndeux\n", "base")
        git(self.repo, "switch", "-q", "-c", "lot/b")
        self.commit(sub_file, "suite\n", "sous-lot")
        git(self.repo, "push", "-q", "origin", "lot/a", "lot/b")
        base = self.lot("sous-lot 1", branch="lot/a", branch_target="main")
        suite = self.lot("sous-lot 2", branch="lot/b", branch_target="lot/a")
        self.dependency(suite, base)
        from ameesh import storage
        storage.of(self.db).work.add_milestone(int(base["id"]), "frozen", sha=head_a,
                                              actor="test", verdict=None, note="")
        self.db.execute("UPDATE work_items SET assignee = 'claude1', state = 'build',"
                        " pr_ref = 'acme/demo#12' WHERE id = %s", (suite["id"],))
        return base, suite

    def land(self, *, squash=False, also=None):
        """La base atterrit sur `main` (fusion, ou écrasée), `also` en plus."""
        git(self.repo, "switch", "-q", "main")
        if also:
            self.commit(*also)
        if squash:
            git(self.repo, "merge", "-q", "--squash", "lot/a")
            git(self.repo, "commit", "-q", "-m", "squash")
        else:
            git(self.repo, "merge", "-q", "--no-ff", "-m", "paquet", "lot/a")
        git(self.repo, "push", "-q", "origin", "main")

    def deliver(self, base):
        return stacked_delivery.after_merge(self.db, work.get(self.db, base["id"]),
                                            repo=self.repo)

    def mails(self, recipient):
        return [r["body"] for r in self.db.query(
            "SELECT body FROM agent_mailbox WHERE recipient = %s ORDER BY id", (recipient,))]

    def test_reciblage_a_arbre_identique(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.land()
        self.assertEqual(self.deliver(base), "")
        row = work.get(self.db, suite["id"])
        self.assertEqual(row["branch_target"], "main")
        self.assertEqual(row["branch"], "lot/b")
        self.assertEqual(self.gh_calls,
                         [["pr", "edit", "12", "--repo", "acme/demo", "--base", "main"]])
        self.assertEqual(self.mails("pilote"), [])
        self.assertEqual(self.mails("claude1"), [])
        # la branche n'est pas réécrite : la tête publiée reste celle d'avant
        self.assertEqual(git(self.repo, "ls-remote", "origin", "refs/heads/lot/b").split()[0],
                         git(self.repo, "rev-parse", "lot/b"))
        self.assertTrue(any("without a pilot gesture" in e["note"]
                            for e in work.events(self.db, suite["id"])))

    def test_commit_independant_reveille_l_agent(self):
        # la cible porte un autre lot : l'arbre rejoué n'est plus l'arbre relu
        self.chained("nexlink")
        base, suite = self.chain()
        self.land(also=("c.txt", "autre lot\n", "autre lot"))
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.mails("pilote"), [])
        [body] = self.mails("claude1")
        self.assertIn("differs from the sub-lot's reviewed tree", body)
        self.assertIn("git rebase --onto origin/main", body)

    def freeze(self, lot, sha):
        from ameesh import storage
        storage.of(self.db).work.add_milestone(int(lot["id"]), "frozen", sha=sha,
                                              actor="test", verdict=None, note="")

    def test_reciblage_garde_le_gel(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.freeze(suite, git(self.repo, "rev-parse", "lot/b"))
        self.land()
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "main")
        self.assertTrue(any("freeze and reviews kept" in e["note"]
                            for e in work.events(self.db, suite["id"])))

    def test_branche_avancee_apres_gel_reveille_l_agent(self):
        # contenu non relu : ni reciblage ni avis conservés
        self.chained("nexlink")
        base, suite = self.chain()
        self.freeze(suite, git(self.repo, "rev-parse", "lot/b"))
        git(self.repo, "switch", "-q", "lot/b")
        self.commit("d.txt", "non relu\n", "après gel")
        git(self.repo, "push", "-q", "origin", "lot/b")
        self.land()
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        self.assertEqual(self.gh_calls, [])
        [body] = self.mails("claude1")
        self.assertIn("is not the sub-lot's frozen head", body)

    def test_conflit_reveille_l_agent(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.land(also=("b.txt", "autre contenu\n", "conflit"))
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.mails("pilote"), [])
        [body] = self.mails("claude1")
        self.assertIn("conflicts with the target", body)
        self.assertIn("git rebase --onto origin/main", body)
        self.assertIn("gh pr edit 12 --repo acme/demo --base main", body)
        self.assertIn("ameesh work branch %d lot/b --target main" % suite["id"], body)
        self.assertNotIn("`", body)

    def test_base_ecrasee_reveille_l_agent(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.land(squash=True)
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        [body] = self.mails("claude1")
        self.assertIn("not in the target", body)

    def test_reservation_de_migration_garde_le_pilote(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.db.execute("UPDATE work_items SET migration = 582, migration_repo = 'acme/demo'"
                        " WHERE id = %s", (suite["id"],))
        self.land()
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        self.assertEqual(len(self.mails("claude1")), 1)
        self.assertEqual(len(self.mails("pilote")), 1)

    def test_assigne_humain_reste_au_pilote(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.db.execute("UPDATE work_items SET assignee = 'human:smichea' WHERE id = %s",
                        (suite["id"],))
        self.land()
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(len(self.mails("pilote")), 1)

    def test_rien_sans_reglage(self):
        base, suite = self.chain()
        self.land()
        self.deliver(base)
        self.assertEqual(work.get(self.db, suite["id"])["branch_target"], "lot/a")
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(self.mails("claude1"), [])
        self.assertEqual(len(self.mails("pilote")), 1)

    def test_autre_fonctionnalite_reste_au_pilote(self):
        self.chained("nexlink")
        base, suite = self.chain()
        self.db.execute("DELETE FROM work_item_links WHERE work_item_id = %s", (suite["id"],))
        self.land()
        self.deliver(base)
        self.assertEqual(self.gh_calls, [])
        self.assertEqual(len(self.mails("pilote")), 1)
