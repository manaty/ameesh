# SPDX-License-Identifier: AGPL-3.0-only
"""#10399 (R5, étude #6308) : mesurer A7 depuis les jalons existants — gel,
avis, regels — et le périmètre du plan R3.

Témoins demandés par le lot : avis sur la tête gelée, regel après avis, diff
hors du périmètre du plan, lot sans plan = inconnu. Aucun nouveau champ
d'avis, aucune condition de porte : le lecteur observe les jalons déjà
écrits.
"""
from __future__ import annotations

import inspect
import json
import time
import unittest

from ameesh import (fire, freeze_gate, merge_pr, packet_candidates,
                    repair_authority as ra, repair_proof as rpf,
                    repair_report, reproduction_plan as rp, storage, work)

from .support import PgTestCase

HEAD = "a" * 40
OTHER = "b" * 40
_MISSING = object()


def plan(lot=1, *, head=HEAD, scope=("src/toy_mod.py",)):
    return rp.build_plan(
        lot=lot, symptom_kind="wrong-result",
        witness="tests/test_toy.py::Toy::test_double",
        scope=list(scope), head=head)


def report(**overrides):
    """Un `repair_report.build` minimal, lisible pour les témoins A7."""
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


def a7(report_obj):
    return next(cap for cap in report_obj["capabilities"] if cap["id"] == "A7")


def proof(lot=1, *, plan_value, sha=HEAD, before=rpf.RED, after=rpf.GREEN):
    if plan_value is None or rp.validate(plan_value):
        return None
    def run(state):
        return {"state": state, "reason": "x", "result": {}}
    return rpf.build_proof(
        lot=lot, plan=plan_value, freeze={"id": 9, "sha": sha}, base=OTHER,
        base_source="gel:9", fallback=False,
        runs={"before": run(before), "after": run(after)})


def row(*, freeze=HEAD, verdicts=(), plan_value=_MISSING,
        proof_value=_MISSING, paths=("src/toy_mod.py",), heads=(HEAD,), lot=1):
    """Une ligne de `_AUTHORITY_SQL` : les jalons déjà écrits d'un lot,
    dont sa dernière preuve A8 (#11145)."""
    plan_obj = plan(lot) if plan_value is _MISSING else plan_value
    if proof_value is _MISSING:
        proof_obj = (proof(lot, plan_value=plan_obj, sha=freeze)
                     if freeze else None)
    else:
        proof_obj = proof_value
    return {
        "work_item_id": lot,
        "freeze_sha": freeze,
        "plan": plan_obj,
        "proof": proof_obj,
        "verdicts": [{"sha": sha, "verdict": "ok", "actor": actor}
                     for actor, sha in verdicts],
        "diff_paths": None if paths is None else list(paths),
        "diff_heads": None if heads is None else list(heads),
    }


class ClassifyTest(unittest.TestCase):
    """La lecture A7 : le gel, les verdicts et l'empreinte `diff` existants."""

    def test_avis_sur_la_tete_gelee(self):
        self.assertEqual(ra.classify(row(verdicts=(("a", HEAD),))),
                         ra.DANS_PERIMETRE)

    def test_regel_apres_avis_est_un_diff_change(self):
        # le dernier gel n'est plus la tête du dernier verdict : le contenu
        # autorisé a changé sans nouvel avis
        self.assertEqual(ra.classify(row(freeze=OTHER, verdicts=(("a", HEAD),))),
                         ra.DIFF_CHANGE)
        self.assertEqual(ra.classify(row(freeze=OTHER, verdicts=(),
                                         heads=())), ra.SANS_AVIS)

    def test_un_dernier_verdict_par_relecteur(self):
        # un relecteur lié et un relecteur resté sur l'ancienne tête : le
        # contenu n'est pas couvert pour tout le monde
        self.assertEqual(
            ra.classify(row(verdicts=(("a", HEAD), ("b", OTHER)))),
            ra.DIFF_CHANGE)

    def test_diff_hors_du_perimetre_du_plan(self):
        self.assertEqual(
            ra.classify(row(verdicts=(("a", HEAD),),
                            paths=("src/toy_mod.py", "src/autre.py"))),
            ra.HORS_PERIMETRE)

    def test_un_dossier_du_plan_couvre_ses_fichiers(self):
        plan_value = plan(scope=("src/toy_mod",))
        self.assertEqual(ra.classify(row(plan_value=plan_value,
                                         verdicts=(("a", HEAD),),
                                         paths=("src/toy_mod/x.py",))),
                         ra.DANS_PERIMETRE)
        self.assertEqual(ra.paths_outside(plan(scope=("src/a.py",)),
                                          ["src/a.py", "src/b.py"]),
                         ["src/b.py"])

    def test_lot_sans_plan_est_inconnu(self):
        self.assertEqual(ra.classify(row(plan_value=None,
                                         verdicts=(("a", HEAD),))),
                         ra.SANS_PLAN)
        # une preuve absente (None) n'est pas un plan vide
        self.assertEqual(ra.classify({"freeze_sha": HEAD, "plan": None,
                                      "verdicts": [], "diff_paths": None,
                                      "diff_heads": None}), ra.SANS_PLAN)

    def test_lot_sans_plan_reste_inconnu_meme_si_l_avis_a_change(self):
        # sans plan, le périmètre du plan reste inconnu (A7 non lu), mais un
        # avis sur une autre tête est un geste hors de la portée de l'avis,
        # compté comme dans `diffs_changes_apres_avis` (#10424)
        counts = ra.counts([row(plan_value=None,
                                verdicts=(("a", OTHER),))], total=1)
        self.assertEqual(counts["lots_sans_plan"], 1)
        self.assertEqual(counts["gestes_avec_digest"], 0)
        self.assertEqual(counts["gestes_hors_scope"], 1)
        self.assertEqual(counts["diffs_changes_apres_avis"], 1)
        self.assertEqual(counts["lots_a7_lus"], 0)

    def test_plan_incomplet_est_inconnu(self):
        self.assertEqual(ra.classify(row(plan_value={"schema": rp.SCHEMA})),
                         ra.PLAN_INCOMPLET)

    def test_plan_sans_preuve_du_gel_courant_est_incomplet(self):
        # #11145 : un plan R3 sans preuve A8 probante pour le gel courant
        # n'est pas complet et A7 reste inconnu.
        self.assertEqual(ra.classify(row(proof_value=None)),
                         ra.PLAN_INCOMPLET)
        self.assertEqual(
            ra.classify(row(proof_value=proof(1, plan_value=plan(),
                                              sha=OTHER))),
            ra.PLAN_INCOMPLET)
        self.assertEqual(
            ra.classify(row(proof_value=proof(1, plan_value=plan(),
                                              before=rpf.GREEN))),
            ra.PLAN_INCOMPLET)

    def test_sans_gel_et_sans_avis(self):
        self.assertEqual(ra.classify(row(freeze=None, verdicts=(("a", HEAD),))),
                         ra.SANS_GEL)
        self.assertEqual(ra.classify(row(verdicts=())), ra.SANS_AVIS)
        # un verdict sans SHA exploitable ne fait pas un avis
        self.assertEqual(ra.classify(row(
            verdicts=(("a", ""),))), ra.SANS_AVIS)

    def test_empreinte_inconnue_si_absente_ou_d_une_autre_tete(self):
        self.assertEqual(ra.classify(row(verdicts=(("a", HEAD),), paths=None)),
                         ra.PORTEE_INCONNUE)
        self.assertEqual(ra.classify(row(verdicts=(("a", HEAD),),
                                         heads=(OTHER,))), ra.PORTEE_INCONNUE)
        # plusieurs têtes dans l'empreinte : le diff n'est pas celui du gel
        self.assertEqual(ra.classify(row(verdicts=(("a", HEAD),),
                                         heads=(HEAD, OTHER))),
                         ra.PORTEE_INCONNUE)

    def test_lecture_partielle_ou_n_moins_1(self):
        rows = [row(verdicts=(("a", HEAD),), lot=1),
                row(freeze=OTHER, verdicts=(("a", HEAD),), lot=2),
                row(plan_value=None, verdicts=(("a", HEAD),), lot=3)]
        counts = ra.counts(rows, total=3)
        self.assertEqual(counts["lots"], 3)
        self.assertEqual(counts["lots_a7_lus"], 2)
        # le lot sans plan a un avis lié au gel (le digest) mais pas de
        # périmètre comparable : deux faits distincts
        self.assertEqual(counts["gestes_avec_digest"], 2)
        self.assertEqual(counts["gestes_hors_scope"], 1)
        self.assertEqual(counts["lots_sans_plan"], 1)
        self.assertIsNone(ra.counts(rows, total=4))
        self.assertEqual(ra.counts([], total=0)["lots_a7_lus"], 0)

    def test_l_invariant_des_compteurs(self):
        rows = [
            row(verdicts=(("a", HEAD),), lot=1),                    # dans
            row(freeze=OTHER, verdicts=(("a", HEAD),), lot=2),      # changé
            row(verdicts=(("a", HEAD),), paths=("src/x.py",), lot=3),  # hors
            row(plan_value=None, verdicts=(("a", HEAD),), lot=4),   # sans plan
            row(plan_value={"schema": rp.SCHEMA}, lot=5),           # incomplet
            row(freeze=None, verdicts=(("a", HEAD),), lot=6),       # sans gel
            row(verdicts=(), lot=7),                                # sans avis
            row(verdicts=(("a", HEAD),), heads=(OTHER,), lot=8),    # inconnue
        ]
        counts = ra.counts(rows, total=8)
        self.assertEqual(counts["lots_a7_lus"], 3)
        # row1, row3, row4 (sans plan) et row8 (portée inconnue) ont un avis
        # lié au gel ; le périmètre n'est comparable que pour row1 et row3
        self.assertEqual(counts["gestes_avec_digest"], 4)
        self.assertEqual(counts["gestes_hors_scope"], 2)
        self.assertEqual(counts["diffs_changes_apres_avis"], 1)
        self.assertEqual(counts["diffs_hors_perimetre"], 1)
        self.assertEqual(counts["lots_sans_plan"], 1)
        self.assertEqual(counts["plans_incomplets"], 1)
        self.assertEqual(counts["lots_sans_gel"], 1)
        self.assertEqual(counts["lots_sans_avis"], 1)
        self.assertEqual(counts["portees_inconnues"], 1)
        unknowns = (counts["lots_sans_plan"] + counts["plans_incomplets"]
                    + counts["lots_sans_gel"] + counts["lots_sans_avis"]
                    + counts["portees_inconnues"])
        self.assertEqual(counts["lots"], counts["lots_a7_lus"] + unknowns)

    def test_un_refus_lie_au_gel_n_est_pas_un_avis_lie(self):
        # #10424 : un dernier verdict `blocked` sur la tête gelée reste lié
        # (l'état ne change pas) mais n'autorise rien.
        blocked = row(verdicts=(("a", HEAD),), lot=1)
        blocked["verdicts"][0]["verdict"] = "blocked"
        mixed = row(verdicts=(("a", HEAD), ("b", HEAD)), lot=2)
        mixed["verdicts"][1]["verdict"] = "blocked"
        granted = row(verdicts=(("a", HEAD),), lot=3)
        self.assertEqual(ra.classify(blocked), ra.DANS_PERIMETRE)
        self.assertTrue(ra.facts(blocked)["tied"])
        self.assertFalse(ra.facts(blocked)["granted"])
        self.assertFalse(ra.facts(mixed)["granted"])
        self.assertTrue(ra.facts(granted)["granted"])
        counts = ra.counts([blocked, mixed, granted], total=3)
        self.assertEqual(counts["gestes_avec_digest"], 1)
        self.assertEqual(counts["lots_a7_lus"], 3)

    def test_hors_scope_compte_les_diffs_changes_sans_plan(self):
        # #10424 : même population que `diffs_changes_apres_avis`.
        rows = [
            row(plan_value=None, freeze=OTHER, verdicts=(("a", HEAD),), lot=1),
            row(plan_value={"schema": rp.SCHEMA}, freeze=OTHER,
                verdicts=(("a", HEAD),), lot=2),
            row(freeze=OTHER, verdicts=(("a", HEAD),), lot=3),
            row(verdicts=(("a", HEAD),), paths=("src/x.py",), lot=4),
        ]
        counts = ra.counts(rows, total=4)
        self.assertEqual(counts["diffs_changes_apres_avis"], 3)
        self.assertEqual(counts["gestes_hors_scope"], 4)
        self.assertEqual(counts["gestes_hors_scope"],
                         counts["diffs_changes_apres_avis"]
                         + counts["diffs_hors_perimetre"])

    def test_rapport_publie_a7_et_n_moins_1_garde_l_inconnue(self):
        cohort = {"lots": 2, "empreinte_lots": 0, "empreinte_cles": 0,
                  "remplaces": 0, "recidives": 0, "recidives_cle_paquet": 0}
        rows = [row(verdicts=(("a", HEAD),), lot=1),
                row(plan_value=None, verdicts=(("a", HEAD),), lot=2)]
        cap = a7(report(cohort=cohort, authority=rows))
        self.assertEqual(cap["counters"]["lots_a7_lus"], 1)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 2)
        self.assertEqual(cap["counters"]["lots_sans_plan"], 1)
        self.assertNotIn("gestes_avec_digest", cap["unknown"])
        legacy = a7(report(cohort=cohort))
        for key in ("lots_a7_lus", "gestes_avec_digest", "gestes_hors_scope",
                    "diffs_changes_apres_avis", "diffs_hors_perimetre",
                    "lots_sans_plan", "plans_incomplets", "lots_sans_gel",
                    "lots_sans_avis", "portees_inconnues"):
            self.assertIsNone(legacy["counters"][key])
            self.assertIn(key, legacy["unknown"])
        partial = a7(report(cohort=cohort, authority=rows[:1]))
        self.assertIsNone(partial["counters"]["gestes_avec_digest"])

    def test_aucune_porte_ne_lit_a7(self):
        # A7 est une observation : aucun module de porte n'importe le lecteur.
        for module in (freeze_gate, packet_candidates, fire, merge_pr):
            self.assertNotIn("repair_authority", inspect.getsource(module),
                             module)
        source = inspect.getsource(ra)
        for module in ("freeze_gate", "packet_candidates", "merge_pr",
                       "modules.dev.review"):
            self.assertNotIn("import %s" % module.split(".")[-1], source)


class DatabaseTest(PgTestCase):
    """Les jalons réels, du plan R3 au rapport A7."""

    def setUp(self):
        super().setUp()
        self.at = time.time() + 60
        self.start = self.at - 7 * 86400

    def bug(self):
        return work.add(self.db, title="défaut", app="ameesh", type="bug",
                        actor="auteur")["id"]

    def prove(self, lot, sha, *, plan_value=None):
        plan_obj = (rp.latest_for(self.db, [lot]).get(lot)
                    if plan_value is None else plan_value)
        if plan_obj is None or rp.validate(plan_obj):
            return None
        proof_obj = proof(lot, plan_value=plan_obj, sha=sha)
        item = work.get(self.db, lot)
        storage.of(self.db).work.note_evidence(
            lot, str(item.get("state") or ""), rpf.note_for(proof_obj),
            "auteur", proof_obj)
        return proof_obj

    def freeze(self, lot, sha, *, prove=True):
        freeze_id = self.db.query(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor,"
            " note) VALUES (%s, 'frozen', %s, 'test', '') RETURNING id",
            (lot, sha))[0]["id"]
        if prove:
            self.prove(lot, sha)
        return freeze_id

    def verdict(self, lot, sha, *, actor="relecteur", verdict="ok",
                at=None):
        if at is None:
            return self.db.query(
                "INSERT INTO work_item_milestones (work_item_id, kind, sha,"
                " actor, verdict, note) VALUES (%s, 'verdict', %s, %s, %s, '')"
                " RETURNING id", (lot, sha, actor, verdict))[0]["id"]
        return self.db.query(
            "INSERT INTO work_item_milestones (work_item_id, kind, sha, actor,"
            " verdict, note, at) VALUES (%s, 'verdict', %s, %s, %s, '',"
            " to_timestamp(%s)) RETURNING id",
            (lot, sha, actor, verdict, at))[0]["id"]

    def footprint(self, lot, paths, *, head=HEAD, source="diff"):
        for path in paths:
            self.db.execute(
                "INSERT INTO work_item_footprints (work_item_id, source, path,"
                " head, created_by) VALUES (%s, %s, %s, %s, 'test')",
                (lot, source, path, head))

    def deposit(self, lot, *, head=HEAD, scope=("src/toy_mod.py",)):
        rp.deposit(self.db, work.get(self.db, lot), plan(lot, head=head,
                                                         scope=scope),
                   actor="auteur")

    def read(self):
        return a7(repair_report.read(
            self.db, project="ameesh", now=self.at,
            start=repair_report.iso_z(self.start),
            end=repair_report.iso_z(self.at)))

    def test_avis_sur_la_tete_gelee(self):
        lot = self.bug()
        self.deposit(lot)
        self.freeze(lot, HEAD)
        self.verdict(lot, HEAD)
        self.footprint(lot, ["src/toy_mod.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_a7_lus"], 1)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 1)
        self.assertEqual(cap["counters"]["gestes_hors_scope"], 0)
        self.assertEqual(cap["counters"]["diffs_changes_apres_avis"], 0)
        self.assertEqual(cap["counters"]["diffs_hors_perimetre"], 0)

    def test_regel_apres_avis(self):
        lot = self.bug()
        self.deposit(lot)
        self.verdict(lot, HEAD)
        self.freeze(lot, OTHER)
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_a7_lus"], 1)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 0)
        self.assertEqual(cap["counters"]["gestes_hors_scope"], 1)
        self.assertEqual(cap["counters"]["diffs_changes_apres_avis"], 1)

    def test_diff_hors_du_perimetre_du_plan(self):
        lot = self.bug()
        self.deposit(lot)
        self.freeze(lot, HEAD)
        self.verdict(lot, HEAD)
        self.footprint(lot, ["src/toy_mod.py", "src/autre.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_a7_lus"], 1)
        # l'avis est lié au gel, mais le diff sort du plan : deux constats
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 1)
        self.assertEqual(cap["counters"]["gestes_hors_scope"], 1)
        self.assertEqual(cap["counters"]["diffs_hors_perimetre"], 1)
        self.assertEqual(cap["counters"]["diffs_changes_apres_avis"], 0)

    def test_lot_sans_plan_reste_inconnu(self):
        lot = self.bug()
        self.freeze(lot, HEAD)
        self.verdict(lot, HEAD)
        self.footprint(lot, ["src/toy_mod.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_sans_plan"], 1)
        self.assertEqual(cap["counters"]["lots_a7_lus"], 0)
        # le digest est lié (gel + verdict) ; le périmètre du plan manque
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 1)
        self.assertEqual(cap["counters"]["gestes_hors_scope"], 0)

    def test_plan_incomplet_reste_inconnu(self):
        lot = self.bug()
        self.db.execute(
            "INSERT INTO work_item_events (work_item_id, state, note, actor,"
            " evidence) VALUES (%s, 'intake', 'plan incomplet', 'auteur',"
            " %s::jsonb)", (lot, json.dumps({"schema": rp.SCHEMA, "lot": lot})))
        self.freeze(lot, HEAD)
        self.verdict(lot, HEAD)
        cap = self.read()
        self.assertEqual(cap["counters"]["plans_incomplets"], 1)
        self.assertEqual(cap["counters"]["lots_a7_lus"], 0)

    def test_plan_gelé_sans_preuve_reste_incomplet(self):
        lot = self.bug()
        self.deposit(lot)
        self.freeze(lot, HEAD, prove=False)
        self.verdict(lot, HEAD)
        self.footprint(lot, ["src/toy_mod.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["plans_incomplets"], 1)
        self.assertEqual(cap["counters"]["lots_a7_lus"], 0)
        # l'avis reste lié au gel, mais le périmètre du plan incomplet manque
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 1)

    def test_sans_gel_et_sans_avis(self):
        without_freeze = self.bug()
        self.deposit(without_freeze)
        without_verdict = self.bug()
        self.deposit(without_verdict)
        self.freeze(without_verdict, HEAD)
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_sans_gel"], 1)
        self.assertEqual(cap["counters"]["lots_sans_avis"], 1)
        self.assertEqual(cap["counters"]["lots_a7_lus"], 0)

    def test_empreinte_absente_ou_d_une_autre_tete_est_inconnue(self):
        absent = self.bug()
        self.deposit(absent)
        self.freeze(absent, HEAD)
        self.verdict(absent, HEAD)
        stale = self.bug()
        self.deposit(stale)
        self.freeze(stale, HEAD)
        self.verdict(stale, HEAD)
        self.footprint(stale, ["src/toy_mod.py"], head=OTHER)
        cap = self.read()
        self.assertEqual(cap["counters"]["portees_inconnues"], 2)
        self.assertEqual(cap["counters"]["lots_a7_lus"], 0)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 2)

    def test_empreinte_manuelle_ne_fait_pas_un_diff(self):
        lot = self.bug()
        self.deposit(lot)
        self.freeze(lot, HEAD)
        self.verdict(lot, HEAD)
        self.footprint(lot, ["src/autre.py"], source="manual")
        cap = self.read()
        self.assertEqual(cap["counters"]["portees_inconnues"], 1)
        self.assertEqual(cap["counters"]["diffs_hors_perimetre"], 0)

    def test_un_dernier_verdict_par_relecteur_lu_en_base(self):
        lot = self.bug()
        self.deposit(lot)
        self.freeze(lot, HEAD)
        self.verdict(lot, HEAD, actor="a")
        self.verdict(lot, OTHER, actor="b")
        self.footprint(lot, ["src/toy_mod.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["diffs_changes_apres_avis"], 1)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 0)

    def test_realignement_reporte_reste_lie(self):
        # #2442 : la copie sur la nouvelle tête porte la même date et un
        # identifiant plus grand ; le dernier verdict du relecteur est lié.
        lot = self.bug()
        self.deposit(lot)
        at = time.time()
        self.verdict(lot, OTHER, at=at)
        self.verdict(lot, HEAD, at=at)
        self.freeze(lot, HEAD)
        self.footprint(lot, ["src/toy_mod.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 1)
        self.assertEqual(cap["counters"]["diffs_changes_apres_avis"], 0)

    def test_un_geste_reel_ulterieur_reprend_la_main(self):
        # un vrai verdict plus tardif sur l'ancienne tête n'est pas effacé par
        # la copie datée de son original : le contenu n'est plus couvert
        lot = self.bug()
        self.deposit(lot)
        at = time.time()
        self.verdict(lot, OTHER, at=at)
        self.verdict(lot, HEAD, at=at)
        self.verdict(lot, OTHER, at=at + 1)
        self.freeze(lot, HEAD)
        self.footprint(lot, ["src/toy_mod.py"])
        cap = self.read()
        self.assertEqual(cap["counters"]["diffs_changes_apres_avis"], 1)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 0)

    def test_trois_lots_et_lecture_partielle(self):
        # deux lots lisibles et un lot sans plan : le dénominateur reste la
        # cohorte, jamais la seule liste des lots lus
        for _ in range(2):
            lot = self.bug()
            self.deposit(lot)
            self.freeze(lot, HEAD)
            self.verdict(lot, HEAD)
            self.footprint(lot, ["src/toy_mod.py"])
        unknown = self.bug()
        self.freeze(unknown, HEAD)
        self.verdict(unknown, HEAD)
        cap = self.read()
        self.assertEqual(cap["counters"]["lots_a7_lus"], 2)
        self.assertEqual(cap["counters"]["gestes_avec_digest"], 3)
        self.assertEqual(cap["counters"]["lots_sans_plan"], 1)


if __name__ == "__main__":
    unittest.main()
