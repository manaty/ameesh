# SPDX-License-Identifier: AGPL-3.0-only
"""#11145 (A8, décision owner #264433 a) : le plan R3 n'est complet qu'avec la
preuve rouge sur l'arbre de base puis verte sur l'arbre gelé ; le gel d'un
lot de défaut rappelle la preuve manquante à l'auteur ; A8 publie la part des
lots avec plan qui ont une preuve probante. Observation seule : rien n'est
retenu ni admis.
"""
from __future__ import annotations

import json
import time
import unittest

from ameesh import (debit, fire, repair_proof as rpf, repair_report,
                    reproduction_plan as rp, storage, work)
from ameesh import review_designation_pg as designation

from .support import PgTestCase

HEAD = "a" * 40
FROZEN = "b" * 40
OTHER = "c" * 40
WITNESS = "tests/test_x.py::Classe::test_cas"


def plan(lot=1, *, head=HEAD):
    return rp.build_plan(lot=lot, symptom_kind="error", witness=WITNESS,
                         scope=["src/ameesh/x.py"], head=head)


def run(state, reason="x"):
    return {"state": state, "reason": reason, "result": {}}


def proof(lot=1, *, before=rpf.RED, after=rpf.GREEN, sha=FROZEN,
          the_plan=None, fallback=False):
    return rpf.build_proof(lot=lot, plan=the_plan or plan(lot),
                           freeze={"id": 9, "sha": sha}, base=HEAD,
                           base_source="gel:9", fallback=fallback,
                           runs={"before": run(before), "after": run(after)})


def report(**overrides):
    at = time.time()
    values = dict(
        project="ameesh", at=at, start=at - 7 * 86400, end=at,
        cohort={"lots": 0, "empreinte_lots": 0, "empreinte_cles": 0,
                "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0},
        alerts=[], occurrences={"notes": 0, "lots": 0}, open_duplicates=[],
        duplicate_links={"lots": 0}, qa_returns={"reprises": 0, "lots": 0},
        staging=[], signal_alerts=[], active={}, journal=[], plans=None)
    values.update(overrides)
    return repair_report.build(**values)


def a8(report_obj):
    return next(cap for cap in report_obj["capabilities"] if cap["id"] == "A8")


class PlanCompleteTest(unittest.TestCase):
    """Le plan R3 exige la preuve A8 probante pour être complet."""

    def test_sans_preuve_le_plan_n_est_pas_complet_au_sens_a8(self):
        value = plan()
        # le schéma du plan reste valide (dépôt, A6/A7)
        self.assertEqual(rp.validate(value), [])
        # le plan seul n'est jamais « complet » au sens R3/A8
        self.assertFalse(rp.is_complete(value))
        self.assertFalse(rp.complete(value))
        # la complétude R4/A8 exige une preuve rouge base → vert gel
        self.assertFalse(rp.is_complete(value, proof=None, freeze_sha=FROZEN))
        self.assertFalse(rp.complete(value, None, FROZEN))
        errors = rp.validate(value, proof=None, freeze_sha=FROZEN)
        self.assertTrue(any("preuve" in error for error in errors))

    def test_le_gel_courant_est_explicite_jamais_celui_de_la_preuve(self):
        value = plan()
        good = proof(the_plan=value)
        # #11145 (B #58439) : sans gel courant fourni, la preuve ne se
        # déclare pas son propre gel : un regel ne peut pas passer pour courant.
        self.assertFalse(rp.is_complete(value, proof=good))
        self.assertFalse(rp.complete(value, good))
        errors = rp.validate(value, proof=good)
        self.assertTrue(any("gel courant" in error for error in errors))
        # un gel courant différent de celui déclaré par la preuve est périmé
        self.assertFalse(rp.complete(value, good, OTHER))

    def test_preuve_probante_rend_le_plan_complet(self):
        value = plan()
        good = proof(the_plan=value)
        self.assertTrue(rp.is_complete(value, proof=good, freeze_sha=FROZEN))
        self.assertTrue(rp.complete(value, good, FROZEN))
        self.assertEqual(rp.validate(value, proof=good, freeze_sha=FROZEN), [])
        # lue en texte (pilote psql), la preuve reste probante
        self.assertTrue(rp.complete(value, json.dumps(good), FROZEN))

    def test_toute_autre_preuve_laisse_le_plan_incomplet(self):
        value = plan()
        cases = {
            "vert avant": proof(the_plan=value, before=rpf.GREEN),
            "rouge apres": proof(the_plan=value, after=rpf.RED),
            "non concluant": proof(the_plan=value, before=rpf.INCONCLUSIVE),
            "base repliee": proof(the_plan=value, fallback=True),
            "autre gel": proof(the_plan=value, sha=OTHER),
            "autre plan": proof(the_plan=plan(1, head=OTHER)),
        }
        for label, candidate in cases.items():
            with self.subTest(label=label):
                self.assertFalse(rp.complete(value, candidate, FROZEN), label)
        self.assertFalse(rp.complete(value, proof(the_plan=value), OTHER))

    def test_classify_ne_boucle_pas_avec_la_completude(self):
        value = plan()
        good = proof(the_plan=value)
        self.assertEqual(rpf.classify(good, freeze_sha=FROZEN, plan=value),
                         rpf.PROVEN)


class DebitReminderTest(unittest.TestCase):
    """Le rappel du débit exige la preuve probante du gel courant quand le
    plan est complet (B #58439 : `debit` ne fournissait aucune preuve)."""

    @staticmethod
    def item(ident=1):
        return {"id": ident, "title": "lot %d" % ident, "app": "ameesh",
                "type": "bug", "state": "build", "assignee": "dev",
                "created_ts": 0.0}

    @staticmethod
    def milestone(sha=FROZEN):
        return {"work_item_id": 1, "id": 9, "kind": "frozen", "sha": sha,
                "at_ts": time.time()}

    def build(self, plans, proofs, milestones=None):
        return debit.build(
            items=[self.item(1)], milestones=milestones if milestones is not None
            else [self.milestone()],
            events=[], agents=[], turns=[], merges=[], ci_runs=[], jobs=[],
            now=time.time(), installed="2.24.1",
            devices={"names": [], "phrases": [], "sources": [], "unreadable": []},
            hours=6, wait_s=2 * 3600, ci_hours=24, ci_slow_s=30 * 60,
            plans=plans, proofs=proofs)

    def test_plan_gelé_sans_preuve_reste_rappelé_pour_la_preuve(self):
        value = plan(1)
        report_obj = self.build({1: value}, {})
        reminders = report_obj["reproduction_reminders"]
        self.assertEqual([row["lot"] for row in reminders], [1])
        self.assertTrue(reminders[0]["missing_proof"])
        self.assertIn(rpf.command_hint(1), reminders[0]["gesture"])
        self.assertNotIn(rp.COMMAND, reminders[0]["gesture"])
        self.assertIn("bug (preuve)", debit.format_text(report_obj))

    def test_preuve_probante_pour_le_gel_retire_le_rappel(self):
        value = plan(1)
        report_obj = self.build({1: value}, {1: proof(1, the_plan=value)})
        self.assertEqual(report_obj["reproduction_reminders"], [])

    def test_preuve_d_un_autre_gel_ou_non_probante_rappelle_encore(self):
        value = plan(1)
        for candidate in (proof(1, the_plan=value, sha=OTHER),
                          proof(1, the_plan=value, before=rpf.GREEN)):
            with self.subTest(candidate=candidate["verdict"]):
                reminders = self.build(
                    {1: value}, {1: candidate})["reproduction_reminders"]
                self.assertEqual([row["lot"] for row in reminders], [1])
                self.assertTrue(reminders[0]["missing_proof"])

    def test_plan_sans_gel_n_est_pas_rappelé_pour_la_preuve(self):
        report_obj = self.build({1: plan(1)}, {}, milestones=[])
        self.assertEqual(report_obj["reproduction_reminders"], [])

    def test_preuves_illisibles_laissent_le_rappel_inconnu(self):
        report_obj = self.build({1: plan(1)}, None)
        self.assertIsNone(report_obj["reproduction_reminders"])
        self.assertIsNone(report_obj["totals"]["reproduction_reminders"])


class ReportTest(unittest.TestCase):
    """A8 publie en plus la part des lots avec plan qui ont une preuve

    probante ; une lecture absente ou partielle reste inconnue."""

    def test_part_des_lots_avec_plan_et_preuve_probante(self):
        rows = [
            {"work_item_id": 1, "proof": proof(1), "freeze_sha": FROZEN,
             "plan": plan(1)},
            {"work_item_id": 2, "proof": proof(2, before=rpf.GREEN),
             "freeze_sha": FROZEN, "plan": plan(2)},
            {"work_item_id": 3, "proof": None, "freeze_sha": None,
             "plan": None},
        ]
        cap = a8(report(cohort={
            "lots": 3, "empreinte_lots": 0, "empreinte_cles": 0,
            "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0},
            proofs=rows))
        self.assertEqual(cap["counters"]["lots_avec_plan"], 2)
        self.assertEqual(cap["counters"]["probantes_sur_plans"], 1)
        self.assertEqual(cap["counters"]["part_preuves_probantes_pct"], 50.0)
        self.assertEqual(cap["counters"]["preuves_probantes_pct"], 50.0)
        for key in ("lots_avec_plan", "part_preuves_probantes_pct"):
            self.assertNotIn(key, cap["unknown"])

    def test_aucun_plan_part_non_calculable_jamais_zero(self):
        rows = [{"work_item_id": 1, "proof": None, "freeze_sha": None,
                 "plan": None}]
        counts = rpf.counts(rows, total=1)
        self.assertEqual(counts["lots_avec_plan"], 0)
        self.assertIsNone(counts["part_preuves_probantes_pct"])
        cap = a8(report(cohort={
            "lots": 1, "empreinte_lots": 0, "empreinte_cles": 0,
            "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0},
            proofs=rows))
        self.assertIsNone(cap["counters"]["part_preuves_probantes_pct"])
        self.assertIn("part_preuves_probantes_pct", cap["unknown"])

    def test_lecture_absente_ou_partielle_reste_inconnue(self):
        cap = a8(report())
        for key in ("lots_avec_plan", "probantes_sur_plans",
                    "part_preuves_probantes_pct", "preuves_probantes_pct"):
            self.assertIsNone(cap["counters"][key], key)
            self.assertIn(key, cap["unknown"], key)
        rows = [{"work_item_id": 1, "proof": proof(1),
                 "freeze_sha": FROZEN, "plan": plan(1)}]
        partial = a8(report(cohort={
            "lots": 2, "empreinte_lots": 0, "empreinte_cles": 0,
            "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0},
            proofs=rows))
        self.assertIsNone(partial["counters"]["part_preuves_probantes_pct"])


class FreezeReminderTest(PgTestCase):
    """Le gel d'un lot de défaut rappelle la preuve manquante à l'auteur."""

    def setUp(self):
        super().setUp()
        self.at = time.time() + 60

    def bug(self, *, with_plan=True):
        lot = work.add(self.db, title="défaut", app="ameesh", type="bug",
                       actor="auteur")["id"]
        if with_plan:
            rp.deposit(self.db, work.get(self.db, lot), plan(lot),
                       actor="auteur")
        return lot

    def freeze(self, lot, sha, *, base=HEAD):
        freeze_id = self.db.query(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor, note)"
            " VALUES (%s, 'frozen', %s, 'test', '') RETURNING id", (lot, sha))[0]["id"]
        work.note(self.db, lot, designation._mark_note(
            lot, freeze_id, state="designated", required=1, reviewers=(),
            missing=0, why="", authors=(), policy_ref="canon@x", sha=sha,
            base=base), actor="ameesh")
        return freeze_id

    def store_proof(self, lot, freeze, candidate):
        item = work.get(self.db, lot)
        storage.of(self.db).work.note_evidence(
            lot, str(item.get("state") or ""), rpf.note_for(candidate),
            "auteur", candidate)

    def test_plan_sans_gel_ne_rappelle_pas_de_preuve(self):
        lot = self.bug()
        self.assertEqual(rp.missing_reminder(self.db, lot), "")
        self.assertEqual(rpf.missing_reminder(self.db, lot), "")

    def test_gel_sans_preuve_rappelle_la_preuve_a_l_auteur(self):
        lot = self.bug()
        self.freeze(lot, FROZEN)
        reminder = rp.missing_reminder(self.db, lot)
        self.assertIn(rpf.command_hint(lot), reminder)
        self.assertIn("preuve", reminder)
        self.assertEqual(rpf.missing_reminder(self.db, lot), reminder)
        mail = fire._plan_reminder(self.db, lot)
        self.assertIn("Reminder:", mail)
        self.assertIn(rpf.command_hint(lot), mail)

    def test_preuve_probante_retire_le_rappel_puis_regel_le_remet(self):
        lot = self.bug()
        freeze = self.freeze(lot, FROZEN)
        self.store_proof(lot, freeze, proof(lot))
        self.assertEqual(rp.missing_reminder(self.db, lot), "")
        self.assertEqual(rpf.missing_reminder(self.db, lot), "")
        # un regel sur une autre tête rend la preuve périmée : le rappel revient
        self.freeze(lot, OTHER)
        self.assertIn(rpf.command_hint(lot), rp.missing_reminder(self.db, lot))

    def test_preuve_non_probante_rappelle_encore(self):
        lot = self.bug()
        freeze = self.freeze(lot, FROZEN)
        self.store_proof(lot, freeze,
                         proof(lot, before=rpf.GREEN))
        self.assertIn(rpf.command_hint(lot), rp.missing_reminder(self.db, lot))

    def test_sans_plan_le_rappel_reste_celui_du_plan(self):
        lot = self.bug(with_plan=False)
        self.freeze(lot, FROZEN)
        reminder = rp.missing_reminder(self.db, lot)
        self.assertIn(rp.command_hint(lot), reminder)
        self.assertNotIn(rpf.command_hint(lot), reminder)

    def test_dernieres_preuves_lues_par_lot(self):
        lot = self.bug()
        self.store_proof(lot, self.freeze(lot, FROZEN), proof(lot))
        latest = rpf.latest_for_ids(self.db, [lot, lot, 999999999])
        self.assertEqual(set(latest), {lot})
        self.assertEqual(latest[lot]["verdict"], rpf.PROVEN)

    def test_hors_defaut_ou_base_illisible_ne_rappelle_rien(self):
        evo = work.add(self.db, title="évolution", app="ameesh",
                       type="evolution", actor="auteur")["id"]
        self.assertEqual(rp.missing_reminder(self.db, evo), "")
        self.assertEqual(rpf.missing_reminder(self.db, evo), "")

        class Broken:
            def query(self, *a, **k):
                raise RuntimeError("base indisponible")

        self.assertEqual(rpf.missing_reminder(Broken(), 7, {"type": "bug"}), "")



if __name__ == "__main__":
    unittest.main()
