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
from ameesh import review_designation_activation as act
from ameesh import review_designation_pg as pg, verdict_carry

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

    def _mark(self, floor, lowered=None):
        """La marque de désignation du gel, telle que l'écrit la désignation ;
        `lowered` : sa conclusion est une baisse mesurée (True) ou un doute."""
        if lowered is None:
            lowered = bool(floor)
        note = pg._mark_note(
            self.lot, self.freeze["id"], state="designated", required=max(1, floor),
            reviewers=(), missing=0, why="", authors=(), policy_ref="canon@base",
            sha=self.head, base=self.base,
            risk_trace={"risk": "light", "required_from": {
                "policy": 1, "canon_lowering": floor, "floor": 0},
                "canon_lowering_lowered": lowered})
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
        self._mark(2, lowered=False)
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0)
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)

    def test_an_old_lifted_doubt_does_not_hide_a_lost_designation_write(self):
        # B cx2 sur 6932bb746e97 : journal [doute, mesure 0], le doute levé
        self.assertEqual(self._designate(self.host_a), 2)
        self._mark(2, lowered=False)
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

    def test_a_lost_measured_lowering_is_never_lifted_by_a_later_mark(self):
        # B cx2 sur 449447832ff7 : journal [mesure 0] ; la désignation A
        # mesure une baisse (marque 2, preuve perdue) ; la désignation B
        # mesure 0 (preuve 0) : la baisse de A tient, et B désigne deux
        # relecteurs (B cx2 #53883, dev3 #53884) ; sa marque dit un doute
        self._after_a_stale_measure()
        self._mark(2, lowered=True)
        self.assertEqual(self._designate(self.host_b), 2)
        self._mark(2, lowered=False)
        self.assertEqual({(e["measured"], e["floor"]) for e in canon_lowering.journaled(
            self.db, self.lot, self.head)}, {(True, 0)})
        # B dev3 #53881 : la porte d'un hôte sans le dépôt ne la lève pas
        # non plus, ni une désignation de cet hôte écrite ensuite
        for cfg in (self.host_b, self.host_a):
            with self.subTest(host="b" if cfg is self.host_b else "a"):
                klass = self._klass(cfg)
                self.assertEqual(klass["canon_lowering"]["floor"], 2)
                self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)
        self.assertEqual(self._designate(self.host_a), 2)
        self.assertEqual(self._designate(self.host_b), 2)
        self._mark(0, lowered=False)
        self.assertEqual(self._gate(self.host_a), 2)
        self.assertEqual(self._gate(self.host_b), 2)

    def test_the_mark_says_lowering_or_doubt(self):
        lowered = {"floor": 2, "lowered_flags": ["batch_reviews"], "errors": []}
        doubt = {"floor": 2, "lowered": [], "errors": ["dépôt illisible"]}
        self.assertTrue(canon_lowering.lowered_of(lowered))
        self.assertFalse(canon_lowering.lowered_of(doubt))
        self.assertFalse(canon_lowering.lowered_of(None))

    def _continued(self, required, floor=None, lowered=None):
        """La marque d'un regel continué (#8118), avec ou sans plancher."""
        note = pg.continued_mark_note(
            self.lot, self.freeze, reviewers=(), required=required,
            previous={"id": 0, "sha": self.base}, canon_lowering=floor,
            canon_lowering_lowered=lowered)
        work.note(self.db, self.lot, note, actor="ameesh")

    def _refreeze(self):
        """Un nouveau gel de la même tête."""
        mark = storage.of(self.db).work.add_milestone(
            self.lot, "frozen", sha=self.head, actor="author", verdict=None,
            note="")
        self.freeze = {"id": int(mark["id"]), "sha": self.head}

    def test_a_lost_doubt_is_not_lifted_by_an_older_measure(self):
        # B cx2 #253573, dev3 : journal [mesure 0] ; la désignation A compte
        # un doute, preuve perdue ; la désignation B marque 0, preuve perdue
        self._after_a_stale_measure()
        self._mark(2, lowered=False)
        self._mark(0, lowered=False)
        self.assertEqual([(e["measured"], e["floor"]) for e in canon_lowering.journaled(
            self.db, self.lot, self.head)], [(True, 0)])
        for cfg in (self.host_a, self.host_b):
            with self.subTest(host="a" if cfg is self.host_a else "b"):
                klass = self._klass(cfg)
                self.assertEqual(klass["canon_lowering"]["floor"], 2)
                self.assertIn("mesure écrite après lui",
                              klass["canon_lowering"]["settled_by"])
                self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)
        # une désignation sans mesure propre (hôte A, doute) ne le lève pas
        # non plus par la mesure ancienne
        self.assertEqual(self._designate(self.host_a), 2)

    def test_a_doubt_is_lifted_by_a_measure_written_after_it(self):
        self._after_a_stale_measure()
        self._mark(2, lowered=False)
        # un nouveau gel de la même tête mesure 0 : sa mesure identique à
        # l'ancienne est écrite (elle nomme son gel), puis sa marque
        self._refreeze()
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0, lowered=False)
        self.assertEqual([(e["measured"], e.get("freeze")) for e in
                          canon_lowering.journaled(self.db, self.lot, self.head)][-1],
                         (True, self.freeze["id"]))
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)
        # la désignation de l'hôte A suit aussi la mesure écrite
        self.assertEqual(self._designate(self.host_a), 1)

    def test_a_lifting_measure_counts_only_once_written(self):
        # B cx2 #253579, dev3 : après une marque de doute, la mesure de
        # l'hôte B dont l'écriture est refusée ne descend pas la désignation
        self._after_a_stale_measure()
        self._mark(2, lowered=False)
        self._refreeze()
        err = io.StringIO()
        with mock.patch.object(work, "note", _refuse), redirect_stderr(err):
            inputs = self._prepare(self.host_b)
            self.assertEqual(inputs.policy.required, 2)
        self.assertIn("non écrite", err.getvalue())
        # quorum et marque : deux avis, un doute (levable ensuite)
        trace = act.risk_trace(inputs)
        self.assertEqual(trace["required_from"]["canon_lowering"], 2)
        self.assertFalse(trace["canon_lowering_lowered"])
        self._mark(2, lowered=False)
        self.assertEqual(self._gate(self.host_a), 2)
        self.assertEqual(self._gate(self.host_b), 2)
        # écrite au gel suivant, la mesure lève le doute
        self._refreeze()
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0, lowered=False)
        self.assertEqual(self._gate(self.host_b), 0)

    def test_a_journaled_doubt_without_mark_is_lifted_only_once_written(self):
        # B dev3 #53897 : doute journalisé (hôte A), aucune marque ; la mesure
        # de l'hôte B dont l'écriture est refusée ne descend pas la désignation
        self.assertEqual(self._designate(self.host_a), 2)
        self._refreeze()
        with mock.patch.object(work, "note", _refuse), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(self._designate(self.host_b), 2)
        self.assertEqual(self._gate(self.host_a), 2)
        # écrite, elle le lève
        self._refreeze()
        self.assertEqual(self._designate(self.host_b), 1)
        self.assertEqual(self._gate(self.host_a), 0)

    def _prepare(self, cfg):
        """`_designate`, rendant les entrées de la désignation."""
        policy = act.Policy(rules=(), families=("claude", "codex", "deepseek"),
                            risk="light", required=1, ref="canon@base",
                            commit=self.base, source=self.canon.root)
        target = act.Target(repo=self.canon.root, declared="main",
                            sha=self.base, head=self.head)
        with mock.patch.object(act, "_policy", return_value=policy):
            inputs = act.prepare(cfg, self.db, self.lot, freeze=self.freeze,
                                 fetch=False, target=target)
        act._note_canon_lowering(self.db, work.get(self.db, self.lot),
                                 self.freeze, inputs)
        return inputs

    def test_a_deduplicated_note_creates_no_doubt(self):
        # `once` : la même mesure du même gel n'est écrite qu'une fois ; sans
        # marque de doute, rien n'est tenu
        for _ in range(2):
            self.assertEqual(self._designate(self.host_b), 1)
            self._mark(0, lowered=False)
        self.assertEqual(len(canon_lowering.journaled(
            self.db, self.lot, self.head)), 1)
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)

    def _after_a_stale_measure(self):
        """Journal [mesure 0], marque 0 : la porte rend 0 (#10318)."""
        self.assertEqual(self._designate(self.host_b), 1)
        self._mark(0)
        self.assertEqual(self._gate(self.host_b), 0)

    def test_a_continued_designation_carries_its_floor(self):
        # B dev3 #53876 (2) : le regel continué compte un doute, sa
        # conclusion est perdue ; la marque continuée le porte à la porte
        self._after_a_stale_measure()
        self._continued(2, floor=2, lowered=False)
        self.assertEqual(self._gate(self.host_b), 2)
        # un doute : le regel continué suivant qui mesure sans baisse le
        # lève, sa mesure écrite (B cx2 #253573)
        self._refreeze()
        self.assertEqual(self._designate(self.host_b), 1)
        self._continued(1, floor=0, lowered=False)
        self.assertEqual(self._gate(self.host_b), 0)
        # une baisse mesurée continuée ne se lève pas
        self._continued(2, floor=2, lowered=True)
        self._continued(1, floor=0, lowered=False)
        self.assertEqual(self._gate(self.host_b), 2)

    def test_a_mark_without_its_floor_counts_its_required_reviews(self):
        # B dev3 #53876 (3) : marque d'un écrivain N-1 (sans trace) ou
        # continuation antérieure (sans plancher) : deux avis requis comptent.
        # B cx2 sur 449447832ff7 : son genre (baisse ou doute) n'est pas
        # prouvé, une marque suivante à un avis ne la lève donc pas.
        for write in (lambda required: self._continued(required),
                      self._legacy_mark):
            with self.subTest(write=write):
                self._after_a_stale_measure()
                write(1)
                self.assertEqual(self._gate(self.host_b), 0)
                write(2)
                self.assertEqual(self._gate(self.host_b), 2)
                write(1)
                self.assertEqual(self._gate(self.host_b), 2)
                self.db.execute("DELETE FROM work_item_events"
                                " WHERE work_item_id = %s", (self.lot,))

    def _legacy_mark(self, required):
        note = pg._mark_note(
            self.lot, self.freeze["id"], state="designated", required=required,
            reviewers=(), missing=0, why="", authors=(), policy_ref="canon@base",
            sha=self.head, base=self.base, risk_trace=None)
        work.note(self.db, self.lot, note, actor="ameesh")

    def test_a_carried_designation_is_a_doubt(self):
        # un report de verdicts ne relit aucune politique : deux avis
        self._after_a_stale_measure()
        work.note(self.db, self.lot, verdict_carry.carried_mark_note(
            self.lot, self.freeze, {"carried": [], "detail": "same tree"}),
            actor="ameesh")
        self.assertEqual(self._gate(self.host_b), 2)

    def test_an_unreadable_designation_mark_is_a_doubt(self):
        self.assertEqual(self._designate(self.host_b), 1)
        with mock.patch.object(canon_lowering, "designated_floors", _refuse):
            klass = self._klass(self.host_b)
            self.assertEqual(self._designate(self.host_b), 2)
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
