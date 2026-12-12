# SPDX-License-Identifier: AGPL-3.0-only
"""#10352 — une mesure ne lève un doute que de la même base, ou écrit après.

Question du B cx2 (#253600 sur #10343, contrat de #10318) : un doute
journalisé après une mesure 0 de la même tête doit-il tenir deux avis
jusqu'à une nouvelle mesure ? Étude du journal réel : 20 conclusions
historiques (14 lots), 19 doutes et 1 baisse, toutes antérieures à #10318 et
sans preuve structurée ; aucun cas réel de mesure 0 suivie d'un doute.

Décision : la tête est immuable, mais la base avance. Une mesure d'une autre
base, antérieure au doute, n'a pas comparé le même diff : une cible qui a
durci sa politique entre les deux peut y masquer une baisse, et l'hôte qui
doute est précisément celui qui ne peut pas la mesurer. Une telle mesure ne
lève donc pas le doute ; une mesure de la même base (même comparaison) le
lève encore, et une mesure écrite après lui aussi. Une baisse mesurée
(plancher 2) tient toujours. Témoins : porte et quorum restent à deux avis
jusqu'à la mesure écrite qui a comparé la même base ou qui postdate le doute.
"""
from __future__ import annotations

import unittest
from unittest import mock

from ameesh import canon_lowering, lot_class, merge_queue, work

from . import test_10318_canon_lowering_host as host_tests

HEAD = "b" * 40
BASE = "a" * 40
NEW = "c" * 40


def _entry(floor, measured, ident, base=BASE):
    return {"schema": canon_lowering.EVIDENCE_SCHEMA, "base": base,
            "head": HEAD, "floor": floor, "measured": measured, "id": ident}


def _measure(base=BASE, lowered=()):
    return canon_lowering.Detection(base=base, head=HEAD, hardened=1,
                                    lowered=lowered)


def _doubt(base=BASE):
    return canon_lowering.Detection(
        base=base, head=HEAD,
        errors=("politique de ameesh modifiée mais dépôt illisible",))


class DoubtLiftTest(unittest.TestCase):
    """La règle de `settle`, sans journal ni porte."""

    def test_an_older_measure_of_another_base_does_not_lift_a_doubt(self):
        found = canon_lowering.settle(
            _doubt(NEW), [_entry(0, True, 1, BASE), _entry(2, False, 2, NEW)])
        self.assertEqual(found.floor, 2)
        self.assertIn("doute non levé", found.settled_by)

    def test_a_lifted_recent_doubt_does_not_mask_an_older_open_one(self):
        # mesure id1 sur la base NEW ; doute id2 sur BASE, resté ouvert ;
        # doute id3 sur NEW, levé par la mesure id1 (même base). Le doute
        # ancien tient : la mesure id1 ne l'a pas comparé.
        found = canon_lowering.settle(
            _doubt(BASE),
            [_entry(0, True, 1, NEW), _entry(2, False, 2, BASE),
             _entry(2, False, 3, NEW)])
        self.assertEqual(found.floor, 2)
        self.assertIn("journal #2", found.settled_by)

    def test_a_measure_written_after_the_doubt_lifts_it(self):
        found = canon_lowering.settle(
            _doubt(NEW), [_entry(2, False, 1, NEW), _entry(0, True, 2, BASE)])
        self.assertEqual(found.floor, 0)
        self.assertEqual(found.errors, ())
        self.assertIn("journal #2", found.settled_by)

    def test_a_measure_of_the_same_base_still_lifts_an_older_doubt(self):
        # le contrat de #10318 est gardé quand la comparaison est la même :
        # le doute ne remplace pas une mesure du même diff.
        found = canon_lowering.settle(
            _doubt(BASE), [_entry(0, True, 1, BASE), _entry(2, False, 2, BASE)])
        self.assertEqual(found.floor, 0)
        self.assertIn("journal #1", found.settled_by)

    def test_the_gate_does_not_lift_with_its_own_measure(self):
        # la porte ne journalise pas : sa mesure à 0 n'est pas une mesure
        # écrite, le doute d'une autre base tient donc.
        found = canon_lowering.settle(
            _measure(NEW), [_entry(0, True, 1, BASE), _entry(2, False, 2, NEW)])
        self.assertEqual(found.floor, 2)
        self.assertIn("doute non levé", found.settled_by)

    def test_the_designation_measure_lifts_only_once_written(self):
        found = canon_lowering.settle(
            _measure(NEW), [_entry(0, True, 1, BASE), _entry(2, False, 2, NEW)],
            lifts=True)
        self.assertEqual(found.floor, 0)
        self.assertTrue(found.measured)
        self.assertEqual(found.awaits, 2)

    def test_a_measured_lowering_always_binds(self):
        lowered = (canon_lowering.Lowered("ameesh", "deploy/x", "sensitive",
                                          "light", 2, 1),)
        found = canon_lowering.settle(
            _measure(NEW, lowered),
            [_entry(2, True, 1, BASE), _entry(2, False, 2, NEW)], lifts=True)
        self.assertEqual(found.floor, 2)

    def test_a_measure_without_a_base_lifts_only_when_written_after(self):
        missing = dict(_entry(0, True, 1, BASE), base="")
        found = canon_lowering.settle(
            _doubt(NEW), [missing, _entry(2, False, 2, NEW)])
        self.assertEqual(found.floor, 2)
        found = canon_lowering.settle(
            _doubt(NEW), [_entry(2, False, 1, NEW), dict(missing, id=2)])
        self.assertEqual(found.floor, 0)


    def test_an_unjournaled_doubt_is_lifted_only_by_its_base(self):
        # #10322 : la porte doute (hôte sans dépôt) sans doute journalisé ;
        # une mesure d'une base ancienne n'a pas comparé ce diff.
        found = canon_lowering.settle(_doubt(NEW), [_entry(0, True, 1, BASE)])
        self.assertEqual(found.floor, 2)
        found = canon_lowering.settle(_doubt(NEW), [_entry(0, True, 1, NEW)])
        self.assertEqual(found.floor, 0)
        self.assertIn("journal #1", found.settled_by)

    def test_a_lifted_doubt_of_another_base_does_not_date_this_one(self):
        # B cx2 sur 25c64364e : un doute BASE levé par une mesure BASE ne
        # lève pas le doute courant, calculé sur NEW, quel que soit l'ordre.
        for entries in ([_entry(2, False, 1, BASE), _entry(0, True, 2, BASE)],
                        [_entry(0, True, 1, BASE), _entry(2, False, 2, BASE)]):
            found = canon_lowering.settle(_doubt(NEW), entries)
            self.assertEqual(found.floor, 2, entries)

    def test_an_open_logged_doubt_holds_over_a_measure_of_this_base(self):
        found = canon_lowering.settle(
            _doubt(NEW), [_entry(0, True, 1, NEW), _entry(2, False, 2, BASE)])
        self.assertEqual(found.floor, 2)
        self.assertIn("journal #2", found.settled_by)

class SettledForLotTest(unittest.TestCase):
    """La porte et le `awaits` de la désignation, journal simulé."""

    OWN = _measure(NEW)
    ENTRIES = [_entry(0, True, 1, BASE), _entry(2, False, 2, NEW)]

    def _run(self, own, entries, lifts):
        with mock.patch.object(canon_lowering, "for_lot", return_value=own), \
                mock.patch.object(canon_lowering, "journaled",
                                  return_value=entries), \
                mock.patch.object(canon_lowering, "designated_floors",
                                  return_value=(False, 0, 0)):
            return canon_lowering.settled_for_lot(
                object(), object(), 1, "/canon", BASE, HEAD,
                ["federation.yaml"], lifts=lifts)

    def test_the_gate_holds_until_a_measure_of_the_same_base_is_written(self):
        found = self._run(self.OWN, self.ENTRIES, lifts=False)
        self.assertEqual(found.floor, 2)
        self.assertIn("doute non levé", found.settled_by)
        # la mesure écrite après le doute, sur la même base, le lève
        found = self._run(self.OWN, self.ENTRIES + [_entry(0, True, 3, NEW)],
                          lifts=False)
        self.assertEqual(found.floor, 0)

    def test_the_designation_awaits_the_write_of_its_measure(self):
        found = self._run(self.OWN, self.ENTRIES, lifts=True)
        self.assertEqual(found.floor, 0)
        self.assertEqual(found.awaits, 2)


class DoubtAfterMeasureIntegrationTest(host_tests.SameConclusionAcrossHostsTest):
    """Porte et quorum sur le journal réel du lot (#10318/#10343 décor)."""

    test_the_gate_reads_the_designation_conclusion_on_every_host = None
    test_the_required_count_is_the_same_for_gate_and_designation = None

    def _write(self, floor, measured, base, text):
        work.note(self.db, self.lot, canon_lowering.PREFIX + " " + text,
                  actor="ameesh",
                  evidence={"schema": canon_lowering.EVIDENCE_SCHEMA,
                            "base": base, "head": self.head,
                            "floor": floor, "measured": measured})

    def _klass(self, cfg):
        return lot_class.of_lot(self.db, self.lot, cfg=cfg,
                                repo=self.canon.root, base=self.base)

    def test_a_doubt_after_a_measure_of_another_base_holds(self):
        # l'hôte B mesure 0 au gel ; l'hôte A, sans dépôt, journalise ensuite
        # un doute sur une autre base (couverture manuelle)
        self.assertEqual(self._designate(self.host_b), 1)
        self._write(2, False, NEW, "2 avis — doute (témoin #10352)")
        klass = self._klass(self.host_a)
        self.assertEqual(klass["canon_lowering"]["floor"], 2)
        self.assertIn("doute non levé", klass["canon_lowering"]["settled_by"])
        self.assertGreaterEqual(merge_queue.required_verdicts(klass), 2)
        # la mesure écrite après le doute, sur sa base, le lève
        self._write(0, True, NEW, "0 avis de plus — mesure (témoin #10352)")
        self.assertEqual(self._gate(self.host_a), 0)
        self.assertEqual(self._gate(self.host_b), 0)

    def test_a_doubt_after_a_measure_of_the_same_base_does_not_hold(self):
        # même base : la mesure a comparé le même diff, le doute ne la
        # remplace pas (#10318, contract gardé). #10322 : la base est celle
        # que la porte compare (la base du lot), pas une base fictive.
        self._write(0, True, self.base, "0 avis de plus — mesure (témoin #10352)")
        self._write(2, False, self.base, "2 avis — doute (témoin #10352)")
        self.assertEqual(self._gate(self.host_a), 0)

    def test_a_measure_and_doubt_of_another_base_do_not_lift_the_gate(self):
        # #10322 (B cx2) : une mesure et un doute d'une autre base ne lèvent
        # pas le doute de la porte, qui compare la base du lot
        self._write(0, True, NEW, "0 avis de plus — mesure (témoin #10322)")
        self._write(2, False, NEW, "2 avis — doute (témoin #10322)")
        self.assertEqual(self._gate(self.host_a), 2)


if __name__ == "__main__":
    unittest.main()
