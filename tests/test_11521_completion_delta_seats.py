# SPDX-License-Identifier: AGPL-3.0-only
"""#11521 — la complétion du canon garde un siège éligible par delta.

Incident #11503 (gel #60380) : l'auteur portait deux familles agrégées
(claude et deepseek), la tête un seul delta claude. La sélection du gel,
par delta (#7745, #10671), avait assis un relecteur deepseek ; la complétion
de `review-canon-refresh` recalculait les sièges gardés par la règle
historique (familles de l'auteur exclues en bloc), écartait ce siège et le
remplaçait par un autre deepseek, qui recevait une demande en double.

Ici l'auteur porte codex (tour du commit) et deepseek (tour du gel), le delta
codex seul : un siège deepseek désigné au gel reste gardé quand le plancher
monte, seul le siège manquant est désigné.
"""
from __future__ import annotations

import dataclasses
import os
import time

from ameesh import review_canon_refresh as refresh
from ameesh import review_designation as rd
from ameesh import review_designation_pg as pg
from ameesh import work
from ameesh.work_reviewers import designated

from . import test_2447_review_designation_activation as base
from .support import PgTestCase


class CompletionDeltaSeatsTest(base._ActivationFixture, PgTestCase):
    def setUp(self):
        super().setUp()
        self.canon = base._Canon(
            os.path.join(self.tmp, "one-review"),
            federation=base.FEDERATION.replace("            reviews: 2",
                                               "            reviews: 1"))
        self.cfg = dataclasses.replace(self.cfg, canon=self.canon.root,
                                       canon_ref="HEAD")
        for name in ("ds1", "ds2"):
            base.register_agent(self.db, name, harness="deepseek",
                                host=self.cfg.host, cwd=self.repo.root,
                                status="idle")
            self.db.execute("UPDATE agent_registry SET team = 'ameesh'"
                            " WHERE name = %s", (name,))

    def aggregated_head(self):
        """Un commit codex de l'auteur, gelé pendant un tour deepseek."""
        self.repo.git("checkout", "-q", "-B", "rotation", self.base)
        stamp = str(int(time.time()) - 120) + " +0000"
        self.repo.dry.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        self.repo.write("src/ameesh/work.py", "codex avant gel deepseek\n")
        head = self.repo.commit("avant rotation", agent="author")
        self.db.execute("DELETE FROM provenance_receipts")
        self.db.execute("DELETE FROM turn_costs")
        self.turn("author", "codex", head)
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, session, recorded_at)"
            " VALUES ('author', 'deepseek', 's-freeze', now() + interval '1 minute')")
        self.frozen = head

    def set_status(self, status, *names):
        self.db.execute("UPDATE agent_registry SET status = %s"
                        " WHERE name = ANY(%s)", (status, list(names)))

    def live(self):
        """Une preuve de vie fraîche (#10506) : la fenêtre est de deux minutes."""
        for name in ("r1", "r2", "ds1", "ds2", "pilot"):
            base.mark_runner_live(self.db, name)

    def test_raised_floor_keeps_the_deepseek_seat_of_a_codex_delta(self):
        self.aggregated_head()
        # r1 et ds2 arrêtés : ds1 est le seul relecteur libre éligible sur le
        # delta codex, la sélection par delta l'assied malgré l'auteur deepseek
        self.set_status("stopped", "r1", "ds2")
        self.live()
        self.freeze()
        self.assertEqual(designated(work.get(self.db, self.lot)), ["ds1"])
        mark = pg.designation_of(self.marks()[-1])
        self.assertEqual(mark["reviewers"], [{"name": "ds1", "family": "deepseek"}])
        self.assertEqual(mark["authors"][0]["families"], ["codex", "deepseek"])
        self.set_status("idle", "r1", "ds2")
        self.live()
        before = len(self.mailbox())
        self.canon.update("federation.yaml", base.FEDERATION)
        result = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(result["errors"], [], result)
        names = designated(work.get(self.db, self.lot))
        self.assertEqual(sorted(names), ["ds1", "r1"], names)
        # une seule demande, au siège manquant ; ni ds1 ni ds2 n'en reçoivent
        self.assertEqual([m["recipient"] for m in self.mailbox()[before:]], ["r1"])
        before = len(self.mailbox())
        again = refresh.after_sync(self.cfg, self.db)
        self.assertEqual(again["errors"], [], again)
        self.assertEqual(sorted(designated(work.get(self.db, self.lot))),
                         ["ds1", "r1"])
        self.assertEqual(len(self.mailbox()), before)


if __name__ == "__main__":  # pragma: no cover
    import unittest
    unittest.main()
