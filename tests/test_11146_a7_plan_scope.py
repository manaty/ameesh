# SPDX-License-Identifier: AGPL-3.0-only
"""#11146 (A7, décision owner #264433 a, bilan #7771) : distinguer un plan R3
trop étroit d'un vrai débordement.

Témoins : le fichier du témoin négatif est couvert par le plan ; au gel, un
diff hors du plan donne à l'auteur la commande d'un dépôt à jour, sans
retenir le gel ; le rapport mesure la part hors portée avant (plan au gel)
et après mise à jour (dernier plan).
"""
from __future__ import annotations

import io
import time
import unittest

from ameesh import (repair_authority as ra, repair_proof as rpf, repair_report,
                    reproduction_plan as rp, storage, work)

from .support import PgTestCase
from .test_10399_repair_authority import HEAD, OTHER, a7, plan, proof, row


def with_before(value, *, before):
    value = dict(value)
    value["plan_at_freeze"] = before
    return value


class CoverageTest(unittest.TestCase):

    def test_le_fichier_du_temoin_est_couvert(self):
        value = row(verdicts=(("a", HEAD),),
                    paths=("src/toy_mod.py", "tests/test_toy.py"))
        self.assertEqual(ra.classify(value), ra.DANS_PERIMETRE)
        self.assertEqual(ra.witness_file(plan()), "tests/test_toy.py")
        self.assertEqual(ra.paths_outside(plan(), ["tests/test_autre.py"]),
                         ["tests/test_autre.py"])

    def test_avant_et_apres_mise_a_jour(self):
        narrow = plan(scope=("src/toy_mod.py",))
        wide = plan(scope=("src/toy_mod.py", "src/x.py"))
        paths = ("src/toy_mod.py", "src/x.py")
        rows = [
            # plan trop étroit au gel, élargi ensuite
            with_before(row(plan_value=wide, verdicts=(("a", HEAD),),
                            paths=paths, lot=1), before=narrow),
            # vrai débordement : aucun plan à jour
            with_before(row(plan_value=narrow, verdicts=(("a", HEAD),),
                            paths=paths, lot=2), before=narrow),
            # dans le plan dès le gel
            with_before(row(verdicts=(("a", HEAD),), lot=3), before=plan(3)),
            # plan déposé après le gel : inconnu avant, mesuré après
            with_before(row(verdicts=(("a", HEAD),), lot=4), before=None),
        ]
        self.assertEqual(ra.facts(rows[0])["state_at_freeze"],
                         ra.HORS_PERIMETRE)
        counts = ra.counts(rows, total=4)
        self.assertEqual(counts["lots_a7_lus"], 4)
        self.assertEqual(counts["diffs_hors_perimetre"], 1)
        self.assertEqual(counts["hors_portee_pct"], 25.0)
        self.assertEqual(counts["lots_a7_lus_au_gel"], 3)
        self.assertEqual(counts["diffs_hors_perimetre_au_gel"], 2)
        self.assertEqual(counts["gestes_hors_scope_au_gel"], 2)
        self.assertEqual(counts["hors_portee_pct_au_gel"], 66.7)
        self.assertEqual(counts["plans_elargis_apres_gel"], 1)

    def test_part_inconnue_sans_lot_lu(self):
        counts = ra.counts([], total=0)
        self.assertIsNone(counts["hors_portee_pct"])
        self.assertIsNone(counts["hors_portee_pct_au_gel"])
        # un diff changé après avis reste hors portée avant comme après
        changed = with_before(row(freeze=OTHER, verdicts=(("a", HEAD),)),
                              before=plan())
        counts = ra.counts([changed], total=1)
        self.assertEqual(counts["hors_portee_pct"], 100.0)
        self.assertEqual(counts["hors_portee_pct_au_gel"], 100.0)


class DatabaseTest(PgTestCase):

    def setUp(self):
        super().setUp()
        self.at = time.time() + 60
        self.start = self.at - 7 * 86400

    def bug(self, type_="bug"):
        return work.add(self.db, title="défaut", app="ameesh", type=type_,
                        actor="auteur")["id"]

    def deposit(self, lot, scope, *, ago=0):
        rp.deposit(self.db, work.get(self.db, lot), plan(lot, scope=scope),
                   actor="auteur")
        if ago:
            self.db.execute(
                "UPDATE work_item_events SET created_at = now() - make_interval("
                "secs => %s) WHERE work_item_id = %s AND created_at > now() - "
                "interval '5 seconds' AND evidence IS NOT NULL",
                (ago, lot))

    def freeze(self, lot, *, ago=0):
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor,"
            " note, at) VALUES (%s, 'frozen', %s, 'test', '',"
            " now() - make_interval(secs => %s))", (lot, HEAD, ago))
        self.db.execute(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor,"
            " verdict, note) VALUES (%s, 'verdict', %s, 'relecteur', 'ok', '')",
            (lot, HEAD))

    def prove(self, lot, *, sha=HEAD):
        # #11145 : A7 (dernier plan) exige la preuve A8 probante du gel.
        plan_obj = rp.latest_for(self.db, [lot]).get(lot)
        proof_obj = proof(lot, plan_value=plan_obj, sha=sha)
        item = work.get(self.db, lot)
        storage.of(self.db).work.note_evidence(
            lot, str(item.get("state") or ""), rpf.note_for(proof_obj),
            "auteur", proof_obj)

    def footprint(self, lot, paths, *, head=HEAD):
        for path in paths:
            self.db.execute(
                "INSERT INTO work_item_footprints (work_item_id, source, path,"
                " head, created_by) VALUES (%s, 'diff', %s, %s, 'test')",
                (lot, path, head))

    def read(self):
        return a7(repair_report.read(
            self.db, project="ameesh", now=self.at,
            start=repair_report.iso_z(self.start),
            end=repair_report.iso_z(self.at)))

    def test_rappel_au_gel_puis_mesure_avant_apres(self):
        lot = self.bug()
        self.deposit(lot, ("src/toy_mod.py",), ago=120)
        self.freeze(lot, ago=60)
        self.prove(lot)
        self.footprint(lot, ["src/toy_mod.py", "src/x.py",
                             "tests/test_toy.py"])
        out = io.StringIO()
        text = ra.warn_scope(self.db, lot, HEAD, stream=out)
        self.assertIn("src/x.py", text)
        self.assertNotIn("(src/x.py, tests/test_toy.py)", text)
        self.assertIn("--scope src/toy_mod.py --scope src/x.py", text)
        self.assertIn("--head %s" % HEAD, text)
        self.assertTrue(out.getvalue().startswith("warning: "))
        before = self.read()["counters"]
        self.assertEqual(before["diffs_hors_perimetre"], 1)
        self.assertEqual(before["diffs_hors_perimetre_au_gel"], 1)
        self.assertEqual(before["plans_elargis_apres_gel"], 0)
        # l'auteur redépose le plan à jour : nouveau dépôt daté après le gel
        self.deposit(lot, ("src/toy_mod.py", "src/x.py"))
        self.assertEqual(ra.scope_reminder(self.db, lot, HEAD), "")
        self.prove(lot)
        after = self.read()["counters"]
        self.assertEqual(after["diffs_hors_perimetre"], 0)
        self.assertEqual(after["hors_portee_pct"], 0.0)
        self.assertEqual(after["diffs_hors_perimetre_au_gel"], 1)
        self.assertEqual(after["hors_portee_pct_au_gel"], 100.0)
        self.assertEqual(after["plans_elargis_apres_gel"], 1)

    def test_rappel_silencieux_sans_objet(self):
        lot = self.bug()
        self.freeze(lot)
        self.footprint(lot, ["src/x.py"])
        self.assertEqual(ra.scope_reminder(self.db, lot, HEAD), "")  # sans plan
        self.deposit(lot, ("src/toy_mod.py",))
        self.assertEqual(ra.scope_reminder(self.db, lot, OTHER), "")  # autre tête
        self.assertNotEqual(ra.scope_reminder(self.db, lot, HEAD), "")
        evolution = self.bug("evolution")
        self.assertEqual(ra.scope_reminder(self.db, evolution, HEAD), "")
        self.assertEqual(ra.scope_reminder(self.db, 10 ** 9, HEAD), "")


if __name__ == "__main__":
    unittest.main()
