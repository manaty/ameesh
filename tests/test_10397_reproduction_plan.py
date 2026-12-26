# SPDX-License-Identifier: AGPL-3.0-only
"""#10397 (R3, étude #6308) : plan de reproduction structuré des lots de
défaut, rappel non bloquant et couverture A6.

Témoins demandés par le lot : plan valide ou incomplet, lot hors défaut
refusé, rappel unique, couverture sur une fenêtre fixe, aucun blocage de gel
ou de paquet.
"""
from __future__ import annotations

import inspect
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from ameesh import debit, freeze_gate, packet_candidates, repair_report
from ameesh import reproduction_plan as rp
from ameesh import storage, work

from .support import PgTestCase

HEAD = "a" * 40
OTHER = "b" * 40
TAIL = "c" * 40


def complete_plan(lot=1, *, head=HEAD, scope=("src/ameesh/x.py",)):
    return rp.build_plan(
        lot=lot, symptom_kind="error",
        witness="tests/test_x.py::Classe::test_cas",
        scope=list(scope), head=head)


def report(**overrides):
    """Un `repair_report.build` minimal, lisible pour les témoins A6."""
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


def a6(report_obj):
    return next(cap for cap in report_obj["capabilities"] if cap["id"] == "A6")


class PlanTest(unittest.TestCase):
    """Formes structurées : un plan valide, un plan incomplet, rien de libre."""

    def test_plan_valide_est_complet(self):
        plan = complete_plan()
        self.assertEqual(rp.validate(plan), [])
        # #11145 : le plan seul est valide au schéma, pas « complet » sans
        # preuve A8 probante pour le gel courant.
        self.assertFalse(rp.is_complete(plan))
        self.assertEqual(plan["schema"], rp.SCHEMA)
        self.assertEqual(plan["negative_witness"]["expect"],
                         rp.WITNESS_EXPECTATION)
        # sans référence explicite, le symptôme est le témoin, pas un texte
        self.assertEqual(plan["symptom"]["ref"],
                         "test:tests/test_x.py::Classe::test_cas")

    def test_plan_incomplet_est_refuse_et_compte(self):
        incomplete = {"schema": rp.SCHEMA, "lot": 7,
                      "symptom": {"kind": "error"}}
        errors = rp.validate(incomplete)
        self.assertTrue(errors)
        self.assertFalse(rp.is_complete(incomplete))
        counts = rp.coverage([
            {"work_item_id": 7, "evidence": incomplete},
            {"work_item_id": 8, "evidence": None},
            {"work_item_id": 9, "evidence": complete_plan(9)},
        ], total=3)
        self.assertEqual(counts, {"lots": 3, "avec_plan": 1, "incomplets": 1,
                                  "couverture_pct": 33.3})

    def test_texte_libre_est_refuse(self):
        cases = [
            dict(symptom_kind="error", witness="le test plante",
                 scope=["src/x.py"], head=HEAD),
            dict(symptom_kind="error", witness="tests/test_x.py::test_a",
                 scope=["../etc/passwd"], head=HEAD),
            dict(symptom_kind="error", witness="tests/test_x.py::test_a",
                 scope=["/etc/passwd"], head=HEAD),
            dict(symptom_kind="error", witness="tests/test_x.py::test_a",
                 scope=["src/*.py"], head=HEAD),
            dict(symptom_kind="autre", witness="tests/test_x.py::test_a",
                 scope=["src/x.py"], head=HEAD),
            dict(symptom_kind="error", witness="tests/test_x.py::test_a",
                 scope=["src/x.py"], head="HEAD"),
            dict(symptom_kind="error", witness="tests/test_x.py::test_a",
                 scope=["src/x.py"], head=HEAD,
                 symptom_ref="l'application plante"),
        ]
        for values in cases:
            with self.subTest(**values):
                with self.assertRaises(rp.ReproductionPlanError):
                    rp.build_plan(lot=1, **values)

    def test_perimetre_normalise_et_sans_doublon(self):
        plan = complete_plan(scope=("./src/x.py", "src/x.py", "tests/test_x.py"))
        self.assertEqual(plan["scope"], ["src/x.py", "tests/test_x.py"])

    def test_preuve_lue_en_texte_reste_valide(self):
        # le pilote psql rend la colonne jsonb en texte : le lecteur N-1 la
        # décode avant de valider, sans la convertir en inconnue.
        self.assertEqual(rp.validate(json.dumps(complete_plan())), [])

    def test_schema_inconnu_n_est_jamais_couvert(self):
        future = dict(complete_plan(), schema="ameesh-reproduction-plan/2")
        self.assertTrue(rp.validate(future))
        self.assertFalse(rp.is_complete(future))
        self.assertTrue(rp.validate(future, proof=None, freeze_sha=HEAD))

    def test_note_index_porte_le_digest(self):
        plan = complete_plan()
        note = rp.note_for(plan)
        self.assertTrue(note.startswith(rp.NOTE_PREFIX))
        self.assertIn(rp.digest(plan), note)
        self.assertEqual(note, rp.note_for(dict(plan)))
        self.assertNotEqual(note, rp.note_for(complete_plan(scope=["src/autre.py"])))


class CoverageTest(unittest.TestCase):
    """La couverture A6 est un rapport, jamais un zéro inventé."""

    def test_fenetre_fixe_et_seuil(self):
        # Sept plans complets sur dix lots de défaut : 70 %, le seuil de
        # l'étude, sur la cohorte lue (pas sur les seuls plans trouvés).
        rows = [{"work_item_id": ident, "evidence": complete_plan(ident)}
                for ident in range(1, 8)]
        rows += [{"work_item_id": 8,
                  "evidence": {"schema": rp.SCHEMA, "lot": 8}},
                 {"work_item_id": 9, "evidence": None},
                 {"work_item_id": 10, "evidence": None}]
        counts = rp.coverage(rows, total=10)
        self.assertEqual(counts["lots"], 10)
        self.assertEqual(counts["avec_plan"], 7)
        self.assertEqual(counts["incomplets"], 1)
        self.assertEqual(counts["couverture_pct"], 70.0)

    def test_lecture_partielle_reste_inconnue(self):
        # Neuf lignes pour une cohorte de dix : la lecture ne couvre pas le
        # dénominateur, elle n'est pas convertie en 90 %.
        rows = [{"work_item_id": ident, "evidence": complete_plan(ident)}
                for ident in range(1, 10)]
        self.assertIsNone(rp.coverage(rows, total=10))

    def test_aucun_lot_de_defaut_couverture_non_calculable(self):
        counts = rp.coverage([], total=0)
        self.assertEqual(counts["avec_plan"], 0)
        self.assertIsNone(counts["couverture_pct"])

    def test_build_publie_les_compteurs_a6(self):
        rows = [{"work_item_id": 1, "evidence": complete_plan(1)},
                {"work_item_id": 2, "evidence": None}]
        report_obj = report(cohort=dict(
            lots=2, empreinte_lots=0, empreinte_cles=0, remplaces=0,
            recidives=0, recidives_cle_paquet=0), plans=rows)
        cap = a6(report_obj)
        self.assertEqual(cap["counters"]["lots_defaut_fenetre"], 2)
        self.assertEqual(cap["counters"]["plans_reproduction"], 1)
        self.assertEqual(cap["counters"]["plans_incomplets"], 0)
        self.assertEqual(cap["counters"]["couverture_pct"], 50.0)
        for key in ("plans_reproduction", "couverture_pct"):
            self.assertNotIn(key, cap["unknown"])

    def test_appelant_n_moins_1_garde_l_inconnue(self):
        # Aucun `plans=` : le rapport N-1 ne devine pas un zéro.
        cap = a6(report())
        for key in ("plans_reproduction", "lots_defaut_fenetre",
                    "plans_incomplets", "couverture_pct"):
            self.assertIsNone(cap["counters"][key], key)
            self.assertIn(key, cap["unknown"])

    def test_texte_affiche_la_couverture(self):
        rows = [{"work_item_id": 1, "evidence": complete_plan(1)},
                {"work_item_id": 2, "evidence": None}]
        text = repair_report.format_text(report(
            cohort=dict(lots=2, empreinte_lots=0, empreinte_cles=0,
                        remplaces=0, recidives=0, recidives_cle_paquet=0),
            plans=rows))
        self.assertIn("couverture_pct", text)
        self.assertIn("50.0", text)


class ReminderTest(unittest.TestCase):
    """Le débit rappelle une fois, sans jamais bloquer."""

    @staticmethod
    def item(ident, *, type_="bug", state="build", created_ts=0.0):
        return {"id": ident, "title": "lot %d" % ident, "app": "ameesh",
                "type": type_, "state": state, "assignee": "dev",
                "created_ts": created_ts}

    def build(self, items, plans, **extra):
        values = dict(items=items, milestones=[], events=[], agents=[],
                      turns=[], merges=[], ci_runs=[], jobs=[], now=time.time(),
                      installed="2.24.1", devices={"names": [], "phrases": [],
                                                  "sources": [], "unreadable": []},
                      hours=6, wait_s=2 * 3600, ci_hours=24,
                      ci_slow_s=30 * 60, plans=plans)
        values.update(extra)
        return debit.build(**values)

    def test_rappel_unique_par_lot_de_defaut_ouvert(self):
        items = [self.item(1), self.item(1),      # doublon de lecture
                 self.item(2, type_="evolution"),
                 self.item(3, state="merged"),
                 self.item(4, state="waiting_human")]
        report_obj = self.build(items, plans={})
        reminders = report_obj["reproduction_reminders"]
        self.assertEqual(sorted(row["lot"] for row in reminders), [1, 4])
        self.assertEqual(len(reminders), 2)
        self.assertEqual(report_obj["totals"]["reproduction_reminders"], 2)

    def test_un_plan_complet_retire_le_rappel_et_un_incomplet_le_garde(self):
        items = [self.item(1), self.item(2)]
        plans = {1: complete_plan(1),
                 2: {"schema": rp.SCHEMA, "lot": 2}}
        reminders = self.build(items, plans=plans)["reproduction_reminders"]
        self.assertEqual([row["lot"] for row in reminders], [2])
        self.assertTrue(reminders[0]["incomplete_plan"])

    def test_lecture_en_echec_ne_fabrique_pas_de_rappel(self):
        report_obj = self.build([self.item(1)], plans=None)
        self.assertIsNone(report_obj["reproduction_reminders"])
        self.assertIsNone(report_obj["totals"]["reproduction_reminders"])

    def test_rappel_non_bloquant_ni_gel_ni_paquet(self):
        # Le rappel ne touche ni les attentes lentes ni la sortie --check.
        items = [self.item(1, created_ts=time.time() - 5 * 3600)]
        without = self.build(items, plans=None)
        with_plan_read = self.build(items, plans={})
        self.assertEqual(without["slow_waits"], with_plan_read["slow_waits"])
        self.assertEqual(without["totals"]["slow_waits"],
                         with_plan_read["totals"]["slow_waits"])
        self.assertEqual(with_plan_read["totals"]["slow_waits"], 0)
        self.assertEqual(len(with_plan_read["reproduction_reminders"]), 1)
        self.assertIn("Plans de reproduction manquants",
                      debit.format_text(with_plan_read))
        # Aucun module de porte ne lit le plan : R3 n'ajoute aucune condition.
        for module in (freeze_gate, packet_candidates):
            self.assertNotIn("reproduction_plan", inspect.getsource(module))


class DatabaseTest(PgTestCase):
    """Le dépôt réel, sa preuve structurée et la couverture lue en base."""

    def setUp(self):
        super().setUp()
        self.at = time.time() + 60
        self.start = self.at - 7 * 86400

    def bug(self, *, created=None):
        lot = work.add(self.db, title="défaut", app="ameesh", type="bug",
                       actor="auteur")["id"]
        if created is not None:
            self.db.execute(
                "UPDATE work_items SET created_at = to_timestamp(%s) WHERE id = %s",
                (float(created), lot))
        return lot

    def deposit(self, lot, **plan_kw):
        item = work.get(self.db, lot)
        plan = rp.build_plan(lot=lot, symptom_kind="error",
                             witness="tests/test_x.py::test_cas",
                             scope=["src/ameesh/x.py"], head=HEAD, **plan_kw)
        return rp.deposit(self.db, item, plan, actor="auteur"), plan

    def read(self):
        return repair_report.read(
            self.db, project="ameesh", now=self.at,
            start=repair_report.iso_z(self.start),
            end=repair_report.iso_z(self.at))

    def a6(self, report_obj):
        return next(cap for cap in report_obj["capabilities"] if cap["id"] == "A6")

    def test_depot_puis_dernier_plan_et_idempotence(self):
        lot = self.bug()
        written, plan = self.deposit(lot)
        self.assertTrue(written["note"].startswith(rp.NOTE_PREFIX))
        latest = rp.latest_for(self.db, [lot])
        self.assertEqual(rp.validate(latest[lot]), [])
        self.assertEqual(latest[lot]["head"], HEAD)
        # le même plan ne crée pas une seconde ligne de journal
        self.deposit(lot)
        count = self.db.query(
            "SELECT count(*) AS n FROM work_item_events"
            " WHERE work_item_id = %s AND evidence IS NOT NULL", (lot,))[0]["n"]
        self.assertEqual(count, 1)
        # un plan changé (autre tête) devient le dernier
        item = work.get(self.db, lot)
        changed = rp.build_plan(lot=lot, symptom_kind="error",
                                witness="tests/test_x.py::test_cas",
                                scope=["src/ameesh/x.py"], head=OTHER)
        rp.deposit(self.db, item, changed, actor="auteur")
        latest = rp.latest_for(self.db, [lot])
        self.assertEqual(latest[lot]["head"], OTHER)

    def test_commande_depose_le_plan(self):
        lot = self.bug()
        args = SimpleNamespace(
            id=lot, symptom_kind="error",
            witness="tests/test_x.py::Classe::test_cas", symptom_ref=None,
            scope=["src/ameesh/x.py"], head=HEAD, json=True, actor="auteur")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rp.run(None, self.db, args), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["schema"],
                         "ameesh-reproduction-plan-deposit/1")
        self.assertEqual(payload["lot"], lot)
        self.assertFalse(payload["replaced"])
        self.assertEqual(payload["plan"]["head"], HEAD)
        self.assertEqual(rp.validate(rp.latest_for(self.db, [lot])[lot]), [])

    def test_lot_hors_defaut_refuse_avant_ecriture(self):
        lot = work.add(self.db, title="évolution", app="ameesh",
                       type="evolution", actor="auteur")["id"]
        args = SimpleNamespace(
            id=lot, symptom_kind="error",
            witness="tests/test_x.py::test_cas", symptom_ref=None,
            scope=["src/ameesh/x.py"], head=HEAD, json=False, actor="auteur")
        with self.assertRaises(rp.ReproductionPlanError):
            rp.run(None, self.db, args)
        self.assertEqual(rp.latest_for(self.db, [lot]), {})

    def test_couverture_sur_la_fenetre_fixe(self):
        inside = self.bug(created=self.at - 86400)
        outside = self.bug(created=self.start - 86400)
        self.deposit(inside)
        self.deposit(outside)
        cap = self.a6(self.read())
        self.assertEqual(cap["counters"]["lots_defaut_fenetre"], 1)
        self.assertEqual(cap["counters"]["plans_reproduction"], 1)
        self.assertEqual(cap["counters"]["plans_incomplets"], 0)
        self.assertEqual(cap["counters"]["couverture_pct"], 100.0)
        for key in ("plans_reproduction", "couverture_pct"):
            self.assertNotIn(key, cap["unknown"])

    def test_plan_incomplet_compte_mais_ne_couvre_pas(self):
        lot = self.bug(created=self.at - 86400)
        storage.of(self.db).work.note_evidence(
            lot, "intake", rp.NOTE_PREFIX + "incomplet", "auteur",
            {"schema": rp.SCHEMA, "lot": lot})
        cap = self.a6(self.read())
        self.assertEqual(cap["counters"]["lots_defaut_fenetre"], 1)
        self.assertEqual(cap["counters"]["plans_reproduction"], 0)
        self.assertEqual(cap["counters"]["plans_incomplets"], 1)
        self.assertEqual(cap["counters"]["couverture_pct"], 0.0)
