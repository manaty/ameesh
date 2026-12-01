# SPDX-License-Identifier: AGPL-3.0-only
"""#9618 — le quorum `validated` du journal dispense la relecture après fusion.

Les verdicts d'un lot peuvent manquer (restauration #9565) alors que la porte
des avis l'a bien passé `validated` sur sa tête gelée avant la fusion. Le
repos des jalons `merged` (#9587) rouvrait alors des `REVUE #N` sans objet.
La preuve vaut si le gel validé est **entré tel quel** dans le commit
fusionné — commit égal, ou même delta net (`_entered`) : une simple
ascendance ne suffit jamais (B1/P1 #2585, une tête C poussée après le gel a
A pour ancêtre sans l'avoir fait relire). Le journal du mesh
(`ameesh_events`, append-only) garde la transition quand le journal du lot a
été réécrit par une restauration.

Témoins : `catch_up` n'ouvre rien sur un lot validé avant sa fusion sans
verdict ; la preuve survit au vidage du journal du lot ; un `validated` écrit
après la fusion, une tête poussée après le gel sans regel, un regel
postérieur et une relecture à deux avis (#2374) ne sont pas dispensés.
"""
from __future__ import annotations

import os
import subprocess
import unittest
from unittest import mock

from ameesh import registry, review_lot, storage, work, work_footprints

from .support import PgTestCase

#: un chemin de la porte de fusion : un diff classé `light` qui le touche
#: ouvre deux avis (#2374).
CRITICAL_FILE = "src/ameesh/review_lot.py"


class ValidatedQuorumDbTest(PgTestCase):
    """Un dépôt réel, un lot gelé puis validé au journal, puis fusionné."""

    def _git(self, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="t",
                   GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        proc = subprocess.run(["git", "-C", self.repo, *args],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def write(self, name, text):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def commit(self, name):
        self.write(name, name + "\n")
        self._git("add", name)
        self._git("commit", "-q", "-m", "ajoute " + name)
        return self._git("rev-parse", "HEAD")

    def setUp(self):
        super().setUp()
        # le gel rafraîchit l'empreinte depuis la forge : ce banc n'en a pas
        # besoin et un `gh` muet ne doit pas retenir la classe.
        refresh = mock.patch.object(work_footprints, "refresh", return_value={})
        refresh.start()
        self.addCleanup(refresh.stop)
        self.repo = os.path.join(self.tmp, "depot")
        os.makedirs(self.repo)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.name", "t")
        self._git("config", "user.email", "t@example.invalid")
        self.commit("socle")
        self._git("checkout", "-q", "-b", "lot/9618-A")
        self.frozen = self.commit("A")
        self._git("checkout", "-q", "main")
        registry.upsert(self.db, "a1", harness="deepseek", host=self.cfg.host,
                        cwd=self.repo)
        registry.upsert(self.db, "codex1", harness="codex", host=self.cfg.host)
        self.lot = work.add(self.db, title="un lot léger validé avant fusion",
                            app="ameesh", assignee="a1")["id"]
        self.db.execute("INSERT INTO turn_costs (agent, harness, recorded_at)"
                        " VALUES (%s, %s, now() - interval '1 minute')",
                        ("a1", "deepseek"))
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen, actor="a1",
                       repo=self.repo)
        self.merged = ""

    def merge_branch(self, *, journal=True):
        """Fusionne la branche du lot dans `main` et enregistre le jalon."""
        self._git("merge", "-q", "--no-ff", "-m", "merge 9618",
                  "lot/9618-A")
        self.merged = self._git("rev-parse", "HEAD")
        self.record_merged(self.merged, journal=journal)
        return self.merged

    def record_merged(self, sha, *, journal=True):
        """Le lot entre `merged` et son jalon porte `sha` (reposé, #9587).

        La transition réelle est écrite au journal avant le jalon : c'est
        elle qui date la fusion, pas la pose du jalon. `journal=False` simule
        les journaux de fusion absents ou illisibles."""
        self.db.execute("UPDATE work_items SET state = 'merged', updated_at = now()"
                        " WHERE id = %s", (self.lot,))
        if journal:
            self.db.execute(
                "INSERT INTO work_item_events (work_item_id, state, note, actor)"
                " VALUES (%s, 'merged', 'transition', 'ameesh')",
                (self.lot,))
        self.db.execute("UPDATE work_item_milestones SET sha = %s, actor = 'restauration',"
                        " note = '#9587 : jalon reposé sur preuve'"
                        " WHERE work_item_id = %s AND kind = 'merged'",
                        (sha, self.lot))

    def repose_merged(self, seconds=5.0):
        """Le jalon `merged` est reposé plus tard (#9587) : sa date de pose
        n'est plus celle de la fusion."""
        self.db.execute(
            "UPDATE work_item_milestones"
            "   SET at = now() + make_interval(secs => %s),"
            "       note = '#9587 : jalon reposé tardivement'"
            " WHERE work_item_id = %s AND kind = 'merged'",
            (float(seconds), self.lot))

    def validated_note(self, seconds=0.0, note=(
            "review-canon-refresh:9618:49616:90d92e5206cd39adae1b9a95bfd9e1082e"
            "346a5d80dd9acab34a977900878278:checked: canon policy rechecked")):
        """Une **note** portant `state=validated`, jamais une transition."""
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            "                              created_at)"
            " VALUES (%s, 'validated', %s, 'ameesh',"
            "         now() + make_interval(secs => %s))",
            (self.lot, note, float(seconds)))

    def validated(self):
        """Un passage `validated` au journal du lot (la porte a le quorum)."""
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor)"
            " VALUES (%s, 'validated', 'qa → validated', 'ameesh')",
            (self.lot,))

    def reviews(self):
        return storage.of(self.db).work.by_issue_ref(review_lot.ref_of(self.lot))

    def catch_up(self, klass=None):
        klass = klass or {"class": "light", "why": "policy of ameesh"}
        with mock.patch.object(review_lot, "class_at_merge", return_value=klass):
            return review_lot.catch_up(self.db)

    def terminal_marks(self):
        return [event for event in storage.of(self.db).work.events(self.lot, 50)
                if str(event.get("note") or "").startswith(
                    review_lot.TERMINAL_PREFIX + str(self.lot))]

    def test_validated_avant_la_fusion_n_ouvre_aucune_revue(self):
        """Le témoin du lot : gel ancêtre du commit fusionné, aucun verdict."""
        self.validated()
        self.merge_branch()
        out = self.catch_up()
        self.assertEqual((out["examined"], out["missing"], out["reviewed"],
                          out["terminal"], out["opened"]),
                         (1, 1, 1, 1, 0), out)
        self.assertEqual(self.reviews(), [])
        self.assertTrue(self.terminal_marks())

    def test_un_gel_egal_au_commit_fusionne_dispense(self):
        """Fusion en avance rapide : le gel EST le commit fusionné."""
        self._git("checkout", "-q", "main")
        self._git("merge", "-q", "--ff-only", "lot/9618-A")
        self.merged = self._git("rev-parse", "HEAD")
        # le passage est écrit avant la transition `merged`, daté entre le
        # gel et la fusion : l'égalité seule fait la preuve, sans dépôt à
        # interroger. Le trigger du journal du mesh l'écrit à l'instant
        # présent, après le jalon : c'est le journal du lot qui tranche.
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor, created_at)"
            " SELECT %s, 'validated', 'qa → validated', 'ameesh',"
            "        at + interval '1 millisecond'"
            "   FROM work_item_milestones"
            "  WHERE work_item_id = %s AND kind = 'frozen'"
            "  ORDER BY at DESC LIMIT 1", (self.lot, self.lot))
        self.record_merged(self.merged)
        out = self.catch_up()
        self.assertEqual(out["opened"], 0, out)
        self.assertEqual(self.reviews(), [])

    def test_la_preuve_survit_au_vidage_du_journal_du_lot(self):
        """#9565 : `work_item_events` réécrit, `ameesh_events` intact."""
        self.validated()
        self.merge_branch()
        self.db.execute("DELETE FROM work_item_events"
                        " WHERE work_item_id = %s AND state = 'validated'",
                        (self.lot,))
        out = self.catch_up()
        self.assertEqual((out["reviewed"], out["opened"]), (1, 0), out)
        self.assertEqual(self.reviews(), [])

    def test_un_validated_ecrit_apres_la_fusion_ne_dispense_pas(self):
        """#8396 : une note d'entretien post-fusion écrit `validated`."""
        self.merge_branch()
        self.validated()
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_une_note_validated_ne_prouve_pas_le_quorum(self):
        """B cx2 : une note `validated` n'est pas une transition de porte.

        Elle porte l'état lu avant la fusion (#8396) ; même avant le jalon
        `merged` reposé plus tard, elle ne prouve aucun quorum."""
        self.validated_note()
        self.merge_branch()
        self.repose_merged()
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_une_note_validated_apres_la_fusion_ne_dispense_pas_malgre_le_repos(self):
        """B cx2 : fusion, note `validated`, jalon `merged` reposé plus tard.

        Le jalon est daté de sa pose tardive (#9587) ; la note tombe entre la
        fusion réelle et ce repos. La date réelle est la transition du
        journal, pas la pose du jalon."""
        self.merge_branch()
        self.validated_note(seconds=1)
        self.repose_merged(seconds=5)
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_une_transition_validated_apres_la_fusion_reste_due(self):
        """B cx2 : même une transition `qa → validated` post-fusion ne
        dispense pas quand le jalon `merged` a été reposé plus tard."""
        self.merge_branch()
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            "                              created_at)"
            " VALUES (%s, 'qa', 'correction: merged → qa', 'ameesh',"
            "         now() + interval '1 second')", (self.lot,))
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            "                              created_at)"
            " VALUES (%s, 'validated',"
            "         'qa → validated — review quorum (#4423)', 'ameesh',"
            "         now() + interval '2 seconds')", (self.lot,))
        self.repose_merged(seconds=5)
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_une_tete_poussee_apres_le_gel_ne_dispense_pas(self):
        """B1/P1 #2585 : A validé, C = A + X poussé sans regel puis fusionné.

        A est ancêtre du commit fusionné, jamais son delta : `_entered` est
        faux et la relecture reste due. C'est le témoin refusé à la revue du
        premier gel (#9618)."""
        self.validated()
        self._git("checkout", "-q", "lot/9618-A")
        self.commit("X")                    # poussé, PAS regelé
        self._git("checkout", "-q", "main")
        self.merge_branch()
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_un_regel_entered_rend_la_preuve_caduque(self):
        """Un gel postérieur à la validation change la tête qui entre."""
        self.validated()
        self._git("checkout", "-q", "lot/9618-A")
        frozen_again = self.commit("X")
        work.milestone(self.db, self.lot, "frozen", sha=frozen_again,
                       actor="a1", repo=self.repo)
        self._git("checkout", "-q", "main")
        self.merge_branch()
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_sans_evenement_merged_le_jalon_repose_ne_date_pas_la_fusion(self):
        """B cx2 : sans passage daté à `merged`, la pose du jalon ne prouve rien.

        La fusion réelle n'est pas journalisée (les deux journaux manquent) ;
        une transition `validated` post-fusion, puis le jalon `merged` reposé
        plus tard, ne doivent pas dispenser la relecture."""
        self.merge_branch(journal=False)
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            "                              created_at)"
            " VALUES (%s, 'validated',"
            "         'qa → validated — review quorum (#4423)', 'ameesh',"
            "         now() + interval '1 second')", (self.lot,))
        self.repose_merged(seconds=5)
        out = self.catch_up()
        self.assertEqual(out["opened"], 1, out)
        self.assertEqual(len(self.reviews()), 1)

    def test_deux_avis_dus_ne_sont_pas_dispenses_par_validated(self):
        """#2374 : la preuve `validated` ne nomme pas deux familles."""
        self.validated()
        self.merge_branch()
        out = self.catch_up({"class": "light", "why": "policy",
                             "files": [{"path": CRITICAL_FILE,
                                        "class": "light"}]})
        self.assertEqual(out["opened"], 1, out)
        review = self.reviews()[0]
        self.assertEqual(review["source"], review_lot.ref_of(self.lot))


if __name__ == "__main__":
    unittest.main()
