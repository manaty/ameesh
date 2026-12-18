# SPDX-License-Identifier: AGPL-3.0-only
"""#10802 — relecture après fusion : l'auteur lu dans la désignation du gel.

Cas #7872/#10801 : lot d'un exécutant externe (aucun assigné), gel reposé
par un tiers qui n'a pas tenu le lot, sans tour tracé. `_author_at_freeze`
rendait un auteur inconnu ; la dispense #2585 n'avait pas d'auteur, et une
mission `REVUE #N` s'ouvrait alors qu'un avis `ok` d'une autre famille
couvrait déjà la tête fusionnée. La désignation du gel, elle, avait prouvé
l'auteur (`review-designation:<lot>:<gel>:`).

Ici : l'auteur relu dans la marque de désignation (complète, une seule
famille) dispense l'ouverture ; une marque absente, ambiguë ou à auteur
inconnu laisse la relecture due. Et `close --done` d'une mission ouverte
alors que la tête avait déjà ses avis n'exige plus un second verdict rendu
après l'ouverture.
"""
from __future__ import annotations

import json

from ameesh import registry, review_lot, storage, work

from .support import PgTestCase

SHA = "b" * 40


class AuthorFromDesignationDbTest(PgTestCase):

    def setUp(self):
        super().setUp()
        registry.upsert(self.db, "dev3", harness="deepseek", host=self.cfg.host)
        registry.upsert(self.db, "pilot", harness="claude", host=self.cfg.host)
        # exécutant externe : aucun assigné ; le gel est posé par un tiers
        self.lot = work.add(self.db, title="doc d'un exécutant externe",
                            app="ameesh")["id"]
        work.milestone(self.db, self.lot, "frozen", sha=SHA, actor="pilot")
        self.freeze_id = int(next(
            m["id"] for m in work.milestones(self.db, self.lot)
            if m.get("kind") == "frozen"))

    def designate(self, authors, unknown=()):
        payload = {"authors": authors, "freeze": {"id": self.freeze_id, "sha": SHA},
                   "state": "designated", "required": 1, "reviewers": [],
                   "unknown_authors": list(unknown)}
        work.note(self.db, self.lot, "review-designation:%d:%d: %s"
                  % (self.lot, self.freeze_id, json.dumps(payload)), actor="ameesh")

    def verdict(self, actor="dev3", harness="deepseek"):
        self.db.execute("INSERT INTO turn_costs (agent, harness, recorded_at)"
                        " VALUES (%s, %s, now() - interval '1 second')",
                        (actor, harness))
        work.milestone(self.db, self.lot, "verdict", sha=SHA, actor=actor,
                       verdict="ok")

    def open(self):
        return review_lot.open_after_merge(
            self.db, lot=self.lot, klass={"class": "light", "why": "policy"},
            merged_sha=SHA)

    def reviews(self):
        return storage.of(self.db).work.by_issue_ref(review_lot.ref_of(self.lot))

    def test_auteur_de_la_designation_dispense_la_relecture(self):
        self.designate([{"name": "bureau", "family": "claude"}])
        self.verdict()
        out = self.open()
        self.assertFalse(out["created"], out)
        self.assertTrue(out["already_reviewed"], out)
        self.assertEqual(self.reviews(), [])

    def test_sans_designation_l_auteur_reste_inconnu(self):
        self.verdict()
        out = self.open()
        self.assertTrue(out["created"], out)

    def test_auteur_inconnu_dans_la_marque_ne_prouve_rien(self):
        self.designate([{"name": "bureau", "family": "claude"}], unknown=["x"])
        self.verdict()
        self.assertTrue(self.open()["created"])

    def test_deux_familles_d_auteurs_ne_prouvent_rien(self):
        self.designate([{"name": "bureau", "family": "claude"},
                        {"name": "dev9", "family": "deepseek"}])
        self.verdict()
        self.assertTrue(self.open()["created"])

    def test_avis_de_la_famille_de_l_auteur_ne_dispense_pas(self):
        self.designate([{"name": "bureau", "family": "deepseek"}])
        self.verdict()
        self.assertTrue(self.open()["created"])

    def test_la_mission_ouverte_vise_la_famille_opposee(self):
        self.designate([{"name": "bureau", "family": "claude"}])
        out = self.open()
        self.assertTrue(out["created"], out)
        mission = work.get(self.db, out["id"])
        self.assertEqual(review_lot.required_family(self.db, mission), "codex")
        self.assertIn("prouvé par la désignation du gel", mission["body"])

    def test_close_done_sans_second_verdict_quand_la_tete_etait_relue(self):
        # mission ouverte avant que l'auteur soit lisible (cas #10801)
        self.verdict()
        out = self.open()
        self.assertTrue(out["created"], out)
        work.assign(self.db, out["id"], "dev3", force="test")
        with self.assertRaises(work.WorkError):
            work.close(self.db, out["id"], done=True, actor="dev3")
        self.designate([{"name": "bureau", "family": "claude"}])
        closed = work.close(self.db, out["id"], done=True, actor="dev3")
        self.assertEqual(closed.get("close_reason"), "done", closed)
