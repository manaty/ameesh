# SPDX-License-Identifier: AGPL-3.0-only
"""#10343 — la conclusion canon_lowering est sûre par défaut.

Constat (relecture après fusion de #10318, #10341) : la porte retombait sur
son calcul local quand le journal du lot était illisible, et la désignation
taisait l'échec d'écriture de sa preuve. Une mesure locale à 0 écartait alors
un doute (ou une baisse) de la désignation : les hôtes divergeaient et le
plancher de deux avis pouvait être perdu.

Témoins : journal illisible → deux avis (porte et désignation) ; écriture de
la preuve perdue → la porte tient la tête à deux avis, et l'échec est dit.
"""
from __future__ import annotations

import io
from contextlib import redirect_stderr
from unittest import mock

from ameesh import (canon_lowering, lot_class, merge_queue, storage, work)
from ameesh import review_designation_pg as pg

from . import test_10318_canon_lowering_host as host_tests


class _Unreadable(Exception):
    pass


def _refuse(*_args, **_kwargs):
    raise _Unreadable("journal down")


class FailClosedTest(host_tests.SameConclusionAcrossHostsTest):
    """Les deux pannes, porte et quorum, sur le gel de #10318."""

    # les témoins de #10318 sont hérités pour leur décor, pas rejoués ici
    test_the_gate_reads_the_designation_conclusion_on_every_host = None
    test_the_required_count_is_the_same_for_gate_and_designation = None

    def _klass(self, cfg):
        return lot_class.of_lot(self.db, self.lot, cfg=cfg,
                                repo=self.canon.root, base=self.base)

    def test_an_unreadable_journal_never_lets_a_local_measure_lift(self):
        # la désignation de l'hôte A conclut au doute, journalisé
        self.assertEqual(self._designate(self.host_a), 2)
        with mock.patch.object(canon_lowering, "journaled", _refuse):
            # l'hôte B mesure 0 mais ne lit pas le journal : deux avis
            klass = self._klass(self.host_b)
            found = klass["canon_lowering"]
            self.assertEqual(found["floor"], 2)
            self.assertIn("journal illisible", found["settled_by"])
            self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)
            # la désignation sans journal ne désigne pas un seul avis
            self.assertEqual(self._designate(self.host_b), 2)

    def test_the_designation_measure_still_lifts_once_written(self):
        # le doute tenu faute de journal n'efface pas la mesure à écrire :
        # relue ensuite, elle lève le doute sur tous les hôtes
        self.assertEqual(self._designate(self.host_a), 2)
        with mock.patch.object(canon_lowering, "journaled", _refuse):
            self.assertEqual(self._designate(self.host_b), 2)
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)

    def test_a_lost_designation_write_keeps_the_floor_at_the_gate(self):
        # la désignation (hôte A) conclut au doute mais son écriture échoue
        err = io.StringIO()
        with mock.patch.object(work, "note", _refuse), redirect_stderr(err):
            self.assertEqual(self._designate(self.host_a), 2)
        self.assertIn("not recorded", err.getvalue())
        self.assertEqual(canon_lowering.journaled(self.db, self.lot,
                                                  self.head), [])
        # l'hôte B mesure 0 : sans conclusion journalisée, la porte tient
        klass = self._klass(self.host_b)
        self.assertEqual(klass["canon_lowering"]["floor"], 2)
        self.assertIn("aucune conclusion journalisée",
                      klass["canon_lowering"]["settled_by"])
        self.assertEqual(klass.get("reviews_floor_by"), "canon-policy-lowering")
        self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)

    def _mark(self, floor):
        """La marque de désignation du gel, telle que l'écrit la désignation."""
        note = pg._mark_note(
            self.lot, self.freeze["id"], state="designated", required=max(1, floor),
            reviewers=(), missing=0, why="", authors=(), policy_ref="canon@base",
            sha=self.head, base=self.base,
            risk_trace={"risk": "light", "required_from": {
                "policy": 1, "canon_lowering": floor, "floor": 0}})
        work.note(self.db, self.lot, note, actor="ameesh")

    def test_a_stale_measure_does_not_hide_a_lost_designation_write(self):
        # B cx2/dev3 : une mesure à 0 journalisée d'abord (hôte B) ...
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0)
        # ... puis une désignation de la même tête compte une baisse (deux
        # avis) : sa marque est écrite avec le gel, sa conclusion est perdue
        # (le décor de #10318 durcit la politique : la baisse est posée par
        # la marque, seule trace que la porte relit alors)
        self._mark(2)
        self.assertEqual([e["floor"] for e in canon_lowering.journaled(
            self.db, self.lot, self.head)], [0])
        # la porte de l'hôte B mesure 0 et relit la mesure 0 : elle tient deux
        klass = self._klass(self.host_b)
        self.assertEqual(klass["canon_lowering"]["floor"], 2)
        self.assertIn("désignation de", klass["canon_lowering"]["settled_by"])
        self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)

    def test_a_journaled_doubt_is_still_lifted_by_a_later_designation(self):
        # la désignation suivante mesure et désigne un avis : sa marque, la
        # dernière, lève le doute de la précédente (#10318)
        self.assertEqual(self._designate(self.host_a), 2)
        self._mark(2)
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0)
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)

    def test_an_old_lifted_doubt_does_not_hide_a_lost_designation_write(self):
        # B cx2 sur 6932bb746e97 : journal [doute, mesure 0], le doute levé
        self.assertEqual(self._designate(self.host_a), 2)
        self._mark(2)
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0)
        self.assertEqual(self._gate(self.host_b), 0)
        # une désignation suivante compte une baisse : marque écrite, preuve
        # perdue ; le doute ancien ne remplace pas sa conclusion
        self._mark(2)
        self.assertEqual([(e["measured"], e["floor"]) for e in canon_lowering.journaled(
            self.db, self.lot, self.head)], [(False, 2), (True, 0)])
        klass = self._klass(self.host_b)
        self.assertEqual(klass["canon_lowering"]["floor"], 2)
        self.assertIn("désignation de", klass["canon_lowering"]["settled_by"])
        self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)

    def test_an_unreadable_designation_mark_is_a_doubt(self):
        self.assertEqual(self._designate(self.host_b), 1)
        with mock.patch.object(canon_lowering, "designated_floor", _refuse):
            klass = self._klass(self.host_b)
        self.assertEqual(klass["canon_lowering"]["floor"], 2)
        self.assertIn("marques de désignation illisibles",
                      klass["canon_lowering"]["settled_by"])

    def test_a_written_measure_still_costs_one_review(self):
        self.assertEqual(self._designate(self.host_b), 1)
        klass = self._klass(self.host_a)
        self.assertNotIn("reviews_floor_by", klass)
        self.assertLessEqual(merge_queue.required_verdicts(klass), 1)

    def test_the_proof_is_written_through_the_note_api(self):
        # hors transaction (reprise, connexion médiée), la preuve suit la note
        self._designate(self.host_b)
        rows = storage.of(self.db).work.events_noted(
            canon_lowering.PREFIX, 0.0, ids=[self.lot])
        proofs = [canon_lowering._entry(row) for row in rows]
        self.assertEqual([(p["measured"], p["floor"]) for p in proofs],
                         [(True, 0)], rows)


if __name__ == "__main__":
    import unittest
    unittest.main()
