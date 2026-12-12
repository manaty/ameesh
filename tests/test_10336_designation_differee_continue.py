# SPDX-License-Identifier: AGPL-3.0-only
"""#10336 — la désignation différée d'un regel reconduit les sièges.

La CLI diffère la désignation jusqu'après le report (#5481) ; la reprise
appelle `designate`, hors du hook de gel. Un regel à sièges inchangés y
rejouait une sélection complète (`review-designation`) au lieu de la
reconduction `review-designation-continued` du hook. Le témoin passe par la
reprise différée réelle : même tête d'abord (aucune demande), puis nouvelle
tête (une demande de delta par siège, pas une nouvelle sélection).
"""
from __future__ import annotations

from ameesh import work
from ameesh import review_designation_activation as act
from ameesh import review_designation_pg as pg

from .support import PgTestCase
from .test_2447_review_designation_activation import _ActivationFixture


class DeferredReFreezeContinuationTest(_ActivationFixture, PgTestCase):
    def _deferred_freeze(self):
        """Un gel écrit sans hook de désignation, comme la CLI différée."""
        row = work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                             actor="author", on_frozen=lambda *a: {},
                             after_commit=[])
        return row

    def _advance(self, text):
        self.repo.write("src/ameesh/mail.py", text + "\n")
        self.frozen = self.repo.commit(text)
        self.receipts()

    def _requests(self):
        return [m for m in self.mailbox() if m["kind"] == "request"]

    def test_a_deferred_same_head_is_continued_without_request(self):
        _, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        self.assertEqual(len(self._requests()), 2)
        same = self._deferred_freeze()
        before_marks = len(self.marks())
        before_requests = len(self._requests())

        out = act.designate(self.cfg, self.db, self.lot,
                            freeze={"id": int(same["id"]),
                                    "sha": str(same["sha"])})

        self.assertTrue(out.get("continued"), out)
        self.assertEqual(len(self._requests()), before_requests,
                         "a same-head continuation must not send a request")
        self.assertEqual(len(self.marks()), before_marks,
                         "a continuation writes its own mark, not a designation")
        continued = [note for note in self.notes()
                     if note.startswith(pg.continued_mark_prefix(self.lot))]
        self.assertEqual(len(continued), 1, continued)
        payload = pg.continued_mark_of(continued[0])
        self.assertEqual(payload["freeze"]["sha"], self.frozen)
        self.assertEqual(payload["previous"]["sha"], self.frozen)
        self.assertEqual(payload["sent"], [])
        self.assertEqual({row["name"] for row in payload["reviewers"]},
                         {"r1", "r2"})

    def test_the_real_deferred_sweep_continues_a_same_head_refreeze(self):
        """Le chemin réel de la CLI : gel différé puis passe de reprise."""
        from unittest import mock

        _, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        before_requests = len(self._requests())
        before_marks = len(self.marks())
        # `work.milestone` lit le canon par `db.cfg` pour choisir le hook ;
        # la fixture porte le canon dans `self.cfg` seulement.
        self.db.cfg = self.cfg
        outcome: dict = {}
        work.milestone(self.db, self.lot, "frozen", sha=self.frozen,
                       actor="author", outcome=outcome, repo=self.repo.root,
                       defer_designation=True)
        self.assertEqual(outcome.get("state"), "deferred", outcome)
        self.assertTrue([note for note in self.notes()
                         if note.startswith(act.DEFERRED_PREFIX)])
        with mock.patch.object(act, "DEFERRED_GRACE_S", 0.0):
            report = act.finish_deferred(self.cfg, self.db)
        mine = [row for row in report["results"] if row["lot"] == self.lot]
        self.assertEqual(len(mine), 1, report)
        self.assertEqual(mine[0]["result"], "designated", mine)
        self.assertEqual(len(self._requests()), before_requests,
                         "the deferred replay must not send a second request")
        self.assertEqual(len(self.marks()), before_marks,
                         "a continuation writes its own mark, not a designation")
        self.assertEqual(len([note for note in self.notes()
                              if note.startswith(pg.continued_mark_prefix(self.lot))]),
                         1)

    def test_a_deferred_new_head_is_continued_with_one_delta_request_each(self):
        _, out = self.freeze()
        self.assertEqual(out["state"], "designated", out)
        previous = self.frozen
        self._advance("head2")
        second = self._deferred_freeze()
        before_marks = len(self.marks())
        before_requests = len(self._requests())

        out = act.designate(self.cfg, self.db, self.lot,
                            freeze={"id": int(second["id"]),
                                    "sha": str(second["sha"])})

        self.assertTrue(out.get("continued"), out)
        self.assertEqual(len(self.marks()), before_marks,
                         "a continuation writes its own mark, not a designation")
        # #6641 : les demandes antérieures, encore non lues, sont remplacées
        # sur place pour la nouvelle tête ; le nombre de courriels ne bouge
        # donc pas, mais chacun nomme la nouvelle tête (une par siège gardé).
        requests = self._requests()
        self.assertEqual(len(requests), before_requests,
                         "one request per seat: the unread one is replaced in place")
        for row in requests:
            payload = row["payload"].get("review_designation") or {}
            self.assertEqual(payload.get("sha"), self.frozen)
        continued = [note for note in self.notes()
                     if note.startswith(pg.continued_mark_prefix(self.lot))]
        self.assertEqual(len(continued), 1, continued)
        payload = pg.continued_mark_of(continued[0])
        self.assertEqual(payload["freeze"]["sha"], self.frozen)
        self.assertEqual(payload["previous"]["sha"], previous)
        self.assertEqual({row["name"] for row in payload["reviewers"]},
                         {"r1", "r2"})
        self.assertEqual({row["to"] for row in payload["sent"]}, {"r1", "r2"})
