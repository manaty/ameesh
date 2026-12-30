# SPDX-License-Identifier: AGPL-3.0-only
"""#11489 — un regel mécanique à relecteurs inchangés ne remaille personne.

Constat de la nuit du 30/12 (H8) : 96 courriers « Review continued at
re-freeze » en 24 h, dont 62 tours sans travail : le siège était inchangé et le
delta d'auteur vide (rebase, message réécrit). Au regel, siège inchangé = une
demande de delta seulement quand l'auteur a changé le contenu ; un siège qui
avait rendu `ok` sans report reçoit toujours la sienne (verdict dû sur la tête
exacte). La continuation et l'avis dû restent journalisés (#8118).
"""
from __future__ import annotations

import json
import unittest

from ameesh import review_designation_activation as act
from ameesh import work

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture


class MechanicalRegelIsQuietTest(_ActivationFixture, PgTestCase):
    def _requests(self, name):
        return [m for m in self.mailbox()
                if m["recipient"] == name and m["kind"] == "request"]

    def _reword(self, message):
        """Même contenu, même base, autre SHA (rebase mécanique minimal)."""
        self.repo.git("commit", "--amend", "-q", "-m", message)
        self.frozen = self.repo.git("rev-parse", "HEAD")
        self.receipts(commits=[self.frozen])

    def _deliver(self):
        """La demande du gel précédent a réveillé son siège (tour ouvert)."""
        self.db.execute(
            "UPDATE agent_mailbox SET delivered_at = now()"
            " WHERE work_item_id = %s AND kind = 'request'", (str(self.lot),))

    def _continued(self):
        notes = [note for note in self.notes()
                 if note.startswith("review-designation-continued:")]
        return json.loads(notes[-1].split(": ", 1)[1]) if notes else None

    def test_a_mechanical_regel_sends_no_request_to_pending_seats(self):
        _mark, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        self._deliver()
        before = {name: len(self._requests(name)) for name in ("r1", "r2")}
        self._reword("lot (rebase)")
        _mark, out = self.freeze()
        self.assertTrue(out.get("continued"), out)
        for name in ("r1", "r2"):
            self.assertEqual(len(self._requests(name)), before[name])
        payload = self._continued()
        self.assertEqual(payload["sent"], [])
        self.assertIn("#11489", payload["why"])
        # Le siège reste dû sur la nouvelle tête : la porte attend toujours.
        for name in ("r1", "r2"):
            due = act.pending_reviews(self.db, name)
            self.assertIn((self.lot, self.frozen),
                          [(row["lot"], row["sha"]) for row in due], due)

    def test_an_author_delta_still_sends_one_request_each(self):
        self.freeze()
        self._deliver()
        before = {name: len(self._requests(name)) for name in ("r1", "r2")}
        self.repo.write("src/ameesh/mail.py", "lot v2\n")
        self.frozen = self.repo.commit("lot v2")
        self.receipts(commits=[self.frozen])
        _mark, out = self.freeze()
        self.assertTrue(out.get("continued"), out)
        for name in ("r1", "r2"):
            self.assertEqual(len(self._requests(name)), before[name] + 1)
            self.assertIn("Review continued at re-freeze",
                          self._requests(name)[-1]["body"])
        self.assertNotIn("#11489", self._continued()["why"])

    def test_without_a_readable_delta_the_request_is_sent(self):
        self.freeze()
        self._deliver()
        before = len(self._requests("r1"))
        self._reword("lot (rebase)")
        original = act.plan_git.rebase_identity
        try:
            act.plan_git.rebase_identity = lambda *a, **k: {
                "mechanical": False, "detail": "delta illisible"}
            _mark, out = self.freeze()
        finally:
            act.plan_git.rebase_identity = original
        self.assertTrue(out.get("continued"), out)
        self.assertEqual(len(self._requests("r1")), before + 1)

    def test_refreeze_delta_reads_the_previous_head(self):
        self.freeze()
        prior = self.frozen
        self._reword("lot (rebase)")
        mark = work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                              actor="author")
        delta = act._refreeze_delta(self.db, self.lot, {"id": int(mark["id"])},
                                    self.repo.root, self.frozen, self.base)
        self.assertEqual(delta["prior"], prior)
        self.assertTrue(delta["mechanical"], delta)


if __name__ == "__main__":
    unittest.main()
