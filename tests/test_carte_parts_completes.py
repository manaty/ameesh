# SPDX-License-Identifier: AGPL-3.0-only
"""#1341 D + R1 — la carte n'est publiée que sur une mesure complète et couverte.

D — une part de mesure annulée (plafond, runner perdu) publie son artefact sans
`durees.json` : `scripts/map.py merge` la fusionnait silencieusement, et la
carte publiée perdait les durées de ses modules (la fusion n'hérite des cartes
précédentes que des échecs, pas des durées — constaté sur la carte `96a795fb2`,
248 durées psycopg et 0 psql). Le job `carte` refuse désormais de publier :
matrice de mesure non verte, part absente, `durees.json` absent ou vide.
`PARTS_MESURE` est le miroir de la matrice du workflow.

R1 — chaque part de mesure restaurait la carte du cache et recalculait son
découpage : deux jobs pouvaient lire deux cartes différentes (cache écrit
entre-temps par une PR ou main) et produire des parts disjointes, un module
omis et un autre doublé, toutes avec des `durees.json` non vides. Le job
`plan-mesure` lit maintenant la carte et calcule le découpage **une seule fois
par run** ; toutes les parts lisent ce plan (`run --plan`), et `merge --plan`
vérifie la couverture effective : aucun module du plan omis, doublé ou hors de
sa part.

Témoins : part absente, part annulée (artefact sans durées), durées vides,
mesure complète ; témoin K1/K2 du cache changé entre deux jobs ; couverture
effective (module omis, doublé, hors part) — plus le refus réel de la ligne de
commande.

Sans base : lecture du workflow, de `scripts/map.py` et de
`scripts/test-parts.py`.
"""
from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = (REPO / ".github" / "workflows" / "carte.yml").read_text(encoding="utf-8")
INCLUDE = re.compile(r"^\s*-\s*\{\s*pilote:\s*(\w+),\s*part:\s*(\d+),\s*parts:\s*(\d+)", re.M)
MIROIR = re.compile(r"^(\s*)PARTS_MESURE:\s*>-\s*$\n((?:\1[ \t]+\S.*\n?)+)", re.M)


def _job(nom: str) -> str:
    """Le texte du job `nom` de carte.yml (les jobs sont à deux espaces)."""
    m = re.search(rf"^  {re.escape(nom)}:\n(.*?)(?=^  [a-z][a-z0-9-]*:\s*$|\Z)",
                  WORKFLOW, re.M | re.S)
    if m is None:
        raise AssertionError(f"job {nom} introuvable dans carte.yml")
    return m.group(1)


def _charger(nom: str, fichier: str):
    spec = importlib.util.spec_from_file_location(nom, REPO / "scripts" / fichier)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


carte = _charger("carte_1341", "map.py")
parts = _charger("parts_1341", "test-parts.py")

PLAN_K1 = {"parts": {"psycopg": [{"part": 1, "modules": ["a", "d"]},
                                 {"part": 2, "modules": ["b", "c"]}]}}


class MiroirDesPartsTest(unittest.TestCase):
    """Le workflow et le garde-fou ne peuvent pas diverger en silence.

    #8261 : la matrice de `mesure` et les parts attendues par la fusion
    viennent toutes deux du plan ; `PARTS_MESURE` n'en est que le plancher."""

    def test_la_matrice_et_les_parts_attendues_viennent_du_plan(self):
        self.assertEqual(INCLUDE.findall(WORKFLOW), [],
                         "plus de matrice figée : elle vient du plan (#8261)")
        self.assertIn("include: ${{ fromJSON(needs.plan-mesure.outputs.matrice) }}",
                      _job("mesure"))
        plan = _job("plan-mesure")
        self.assertIn("matrice: ${{ steps.plan.outputs.matrice }}", plan)
        self.assertIn("attendu: ${{ steps.plan.outputs.attendu }}", plan)
        self.assertIn('--github-output "$GITHUB_OUTPUT"', plan)
        fusion = _job("carte")
        self.assertIn("needs: [plan-mesure, mesure]", fusion)
        self.assertIn("PARTS_ATTENDUES: ${{ needs.plan-mesure.outputs.attendu }}", fusion)
        self.assertIn('if [ -z "$PARTS_ATTENDUES" ]', fusion)

    def test_la_mesure_psql_est_decoupee(self):
        # B : une seule part de 45 modules pesait 38 min de mur pour 40 de
        # plafond, annulée deux fois ; le run 38845518821 (16/10) a annulé
        # psql 1/2 et 2/2, psycopg 2/4 et 3/4 à 40m30 : 6 parts psql et 12
        # parts psycopg (#3450 : 8 ; #3604 : 8 ne tenaient plus sous le
        # plafond de 60 min sur un pool saturé, run 40177589953 du 25/10).
        # #5604 : psql 4/6 et 1/6 coupées à 60 min (01/11, 02/11), parts
        # estimées 2 548 s : 9 parts psql. #8261 : ce n'est plus qu'un
        # plancher, que le plan relève.
        m = MIROIR.search(WORKFLOW)
        self.assertIsNotNone(m, "PARTS_MESURE introuvable dans carte.yml")
        self.assertEqual(parts.parts_du_plan(m.group(2).split()),
                         {"psql": 9, "psycopg": 12})
        self.assertRegex(_job("plan-mesure"), r"--parts-max (\d+)")

    def test_le_plafond_des_mesures_est_celui_que_le_plan_verifie(self):
        # #2224 : psycopg 3/6 annulée à 40m46 (run 39015105210), aucune carte.
        # Plafond à la borne de #755, et le plan vérifie sa marge sur la même
        # valeur.
        plafond = re.search(r"^    timeout-minutes:\s*(\d+)", _job("mesure"), re.M)
        self.assertEqual(plafond.group(1), "60")
        verifie = re.search(r"--plafond-min (\d+)", _job("plan-mesure"))
        self.assertIsNotNone(verifie, "le plan ne vérifie pas le plafond des mesures")
        self.assertEqual(verifie.group(1), plafond.group(1))

    def test_le_decoupage_sous_mesure_lit_la_carte(self):
        # A : le surcoût de la mesure varie de 1,2× à 9,3× selon les modules ;
        # le découpage sous mesure ne peut pas venir de la table statique.
        # R1 : la carte est lue une seule fois, par le job `plan-mesure`.
        plan = _job("plan-mesure")
        self.assertIn("actions/cache/restore@0057852bfaa89a56745cba8c7296529d2fc39830", plan)
        self.assertIn('${CARTE:+--map "$CARTE"}', plan)

    def test_la_fusion_exige_une_matrice_verte(self):
        self.assertIn('if [ "$RESULTAT_MESURE" != "success" ]', WORKFLOW)
        self.assertIn("RESULTAT_MESURE: ${{ needs.mesure.result }}", WORKFLOW)

    def test_la_fusion_declare_les_parts_attendues(self):
        self.assertIn('--attendu "$PARTS_ATTENDUES"', WORKFLOW)

    def test_rien_n_est_publie_si_la_fusion_echoue(self):
        # l'artefact `carte` et le cache ne s'écrivent qu'après une fusion
        # réussie : aucune étape de publication du job `carte` ne tourne sur
        # échec. Un ménage tolérant (`continue-on-error`) peut, lui, tourner
        # sur échec : il ne publie rien (quota d'artefacts).
        section = WORKFLOW.split("\n  carte:\n", 1)[1]
        # #3546 : le ménage des mesures est un job à part, après `carte`
        section = re.split(r"\n  [\w-]+:\n", section, maxsplit=1)[0]
        etapes = section.split("    steps:\n", 1)[1]
        # la première étape suit `steps:` sans saut de ligne : on le remet
        blocs = ("\n" + etapes).split("\n      - ")[1:]
        publication = [b for b in blocs
                       if "actions/upload-artifact" in b or "actions/cache/save" in b]
        self.assertTrue(publication, "aucune étape de publication dans le job carte")
        # toute condition qui fait tourner une étape après un échec, pas
        # seulement la graphie `if: always()`
        sur_echec = re.compile(r"^\s*if:.*(\b(always|failure)\(\)|!\s*cancelled\(\))", re.M)
        for bloc in publication:
            self.assertNotRegex(bloc, sur_echec,
                                "une étape de publication ne tourne pas sur échec")
        for bloc in blocs:
            if sur_echec.search(bloc):
                self.assertIn("continue-on-error: true", bloc,
                              "seul un ménage tolérant tourne sur échec")
        self.assertIn("actions/cache/save@0057852bfaa89a56745cba8c7296529d2fc39830", etapes)


class PlanUniqueTest(unittest.TestCase):
    """R1 : un seul plan par run, consommé par toutes les parts."""

    def test_le_plan_est_calcule_une_fois_par_run(self):
        plan = _job("plan-mesure")
        self.assertIn("scripts/test-parts.py plan", plan)
        self.assertIn('--parts "$PARTS_MESURE"', plan)
        self.assertIn("tests/parts/pilote-psql.txt", plan)
        self.assertIn("name: plan-mesure", plan)
        self.assertNotIn("strategy:", plan, "le plan ne doit pas être une matrice")

    def test_les_parts_ne_relisent_pas_la_carte(self):
        mesure = _job("mesure")
        self.assertIn("needs: plan-mesure", mesure)
        self.assertIn("name: plan-mesure", mesure)
        self.assertIn("scripts/test-parts.py run --plan", mesure)
        self.assertNotIn("actions/cache/restore", mesure,
                         "chaque part ne doit plus restaurer la carte elle-même")
        self.assertNotIn("--map", mesure,
                         "le découpage de la part vient du plan, pas d'une carte relue")

    def test_la_fusion_verifie_la_couverture_du_plan(self):
        fusion = _job("carte")
        self.assertIn("name: plan-mesure", fusion)
        self.assertIn("--plan plan/plan.json", fusion)


class CouvertureEffectiveTest(unittest.TestCase):
    """`map.couverture_incomplete` : aucun module omis, doublé ou hors part."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.racine = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _part(self, nom: str, modules):
        dossier = self.racine / nom
        dossier.mkdir(parents=True, exist_ok=True)
        (dossier / "durees.json").write_text(
            json.dumps({"psycopg": {m: 1.0 for m in modules}}), encoding="utf-8")

    def _check(self):
        dossiers = [str(p) for p in sorted(self.racine.iterdir())]
        return carte.couverture_incomplete(dossiers, PLAN_K1)

    def test_couverture_complete(self):
        self._part("mesure-psycopg-1", ["a", "d"])
        self._part("mesure-psycopg-2", ["b", "c"])
        self.assertEqual([], self._check())

    def test_module_omis(self):
        self._part("mesure-psycopg-1", ["a", "d"])
        self._part("mesure-psycopg-2", ["c"])
        problemes = self._check()
        self.assertTrue(any("module du plan non mesuré : b" in p for p in problemes),
                        problemes)

    def test_module_double(self):
        # le témoin K1/K2 : la part 2 a été calculée sur une autre carte que la
        # part 1, `a` est mesuré deux fois et `b` n'est mesuré nulle part.
        self._part("mesure-psycopg-1", ["a", "d"])
        self._part("mesure-psycopg-2", ["a", "c"])
        problemes = self._check()
        self.assertTrue(any("mesuré dans plusieurs parts" in p and "a" in p
                            for p in problemes), problemes)
        self.assertTrue(any("module du plan non mesuré : b" in p for p in problemes),
                        problemes)

    def test_module_hors_de_sa_part(self):
        self._part("mesure-psycopg-1", ["a", "d", "x"])
        self._part("mesure-psycopg-2", ["b", "c"])
        problemes = self._check()
        self.assertIn("mesure-psycopg-1 : module mesuré hors de sa part : x", problemes)

    def test_part_mesuree_absente_du_plan(self):
        self._part("mesure-psycopg-1", ["a", "d"])
        self._part("mesure-psycopg-2", ["b", "c"])
        self._part("mesure-psycopg-3", ["e"])
        problemes = self._check()
        self.assertIn("mesure-psycopg-3 : part mesurée absente du plan", problemes)


class TemoinCacheChangeTest(unittest.TestCase):
    """R1 : deux cartes K1/K2, un seul plan — aucun module omis ni doublé."""

    #: le témoin de la R1 : mêmes modules, poids différents entre deux jobs
    K1 = {"a": 8.0, "b": 7.0, "c": 6.0, "d": 5.0}
    K2 = {"a": 7.0, "b": 8.0, "c": 6.0, "d": 5.0}

    def test_le_decoupage_change_avec_la_carte(self):
        # A0 ≠ A1 du même run : le partage dépend bien de la carte lue.
        self.assertNotEqual(parts.split(self.K1, 2), parts.split(self.K2, 2))

    def test_sans_plan_unique_un_module_est_omis_et_un_double(self):
        # comportement d'avant R1 : la part 1 lit K1, la part 2 lit K2 (cache
        # écrit entre les deux jobs) -> `b` omis, `a` doublé, durées non vides.
        part1 = parts.split(self.K1, 2)[0]
        part2 = parts.split(self.K2, 2)[1]
        self.assertNotIn("b", part1 + part2)
        self.assertEqual(2, (part1 + part2).count("a"))

    def test_avec_le_plan_unique_la_couverture_est_exacte(self):
        # le plan est calculé une fois (K1) et toutes les parts le lisent.
        decoupage = parts.split(self.K1, 2)
        vus = [m for part in decoupage for m in part]
        self.assertEqual(sorted(self.K1), sorted(vus))
        self.assertEqual(len(vus), len(set(vus)), "aucun module doublé")


class PlanMesureTest(unittest.TestCase):
    """La commande `test-parts.py plan` : les parts attendues, une fois."""

    def _plan(self, *noms: str, options: tuple = ()) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "plan.json"
            proc = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "test-parts.py"), "plan",
                 "--out", str(out), "--parts", " ".join(noms), *options],
                capture_output=True, text=True, cwd=REPO)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.sortie = proc.stdout
            return json.loads(out.read_text(encoding="utf-8"))

    def test_le_plan_signale_une_part_proche_du_plafond(self):
        # #2224 : une part dont l'estimation × SURCOUT_CHARGE dépasse le
        # plafond est signalée ; sous la marge, rien.
        plan = self._plan("mesure-psycopg-1", "mesure-psycopg-2",
                          options=("--plafond-min", "1"))
        lourdes = [e["label"] for e in plan["parts"]["psycopg"]
                   if e["estimate_s"] * parts.SURCOUT_CHARGE > 60]
        self.assertTrue(lourdes)
        for label in lourdes:
            self.assertIn(f"::warning::mesure {label} estimée", self.sortie)
        self._plan("mesure-psycopg-1", "mesure-psycopg-2",
                   options=("--plafond-min", "100000"))
        self.assertNotIn("::warning::", self.sortie)

    def test_le_plan_releve_les_parts_jusqu_au_plafond(self):
        # #8261 : le 24/11, chaque part psycopg sur 12 pesait ~3 018 s (× 1,5 :
        # 75 min pour 60 de plafond) ; le plan l'avertissait, la matrice figée
        # rejouait le même découpage et aucune carte ne sortait. Avec
        # --parts-max, le plancher est relevé jusqu'à tenir sous la marge.
        with tempfile.TemporaryDirectory() as tmp:
            sortie = pathlib.Path(tmp) / "github-output"
            plancher = self._plan("mesure-psycopg-1", "mesure-psycopg-2")
            plafond = max(e["estimate_s"] for e in plancher["parts"]["psycopg"]) / 60 / 2
            plafond = max(1, int(plafond))
            plan = self._plan("mesure-psycopg-1", "mesure-psycopg-2",
                              options=("--plafond-min", str(plafond), "--parts-max", "32",
                                       "--github-output", str(sortie)))
            entrees = plan["parts"]["psycopg"]
            n = len(entrees)
            self.assertGreater(n, 2, "le plancher de 2 parts n'est pas relevé")
            self.assertEqual([e["of"] for e in entrees], [n] * n)
            vus = [m for e in entrees for m in e["modules"]]
            self.assertEqual(sorted(vus), sorted(parts.modules()))
            self.assertIn(f"relevé de 2 parts", self.sortie)
            lignes = dict(l.split("=", 1) for l in sortie.read_text().splitlines())
            matrice = json.loads(lignes["matrice"])
            self.assertEqual(matrice, [{"pilote": "psycopg", "part": i, "parts": n}
                                       for i in range(1, n + 1)])
            self.assertEqual(lignes["attendu"].split(),
                             [f"mesure-psycopg-{i}" for i in range(1, n + 1)])

    def test_sans_parts_max_le_plancher_reste(self):
        # le découpage figé d'avant #8261 : --plafond-min seul avertit sans relever
        plan = self._plan("mesure-psycopg-1", "mesure-psycopg-2",
                          options=("--plafond-min", "1"))
        self.assertEqual(len(plan["parts"]["psycopg"]), 2)

    def test_le_plan_partitionne_les_modules(self):
        plan = self._plan("mesure-psycopg-1", "mesure-psycopg-2")
        entrees = plan["parts"]["psycopg"]
        self.assertEqual([1, 2], [e["part"] for e in entrees])
        self.assertEqual([2, 2], [e["of"] for e in entrees])
        vus = [m for e in entrees for m in e["modules"]]
        self.assertEqual(len(vus), len(set(vus)), "aucun module doublé")
        self.assertEqual(set(parts.modules()), set(vus))

    def test_le_plan_psql_suit_la_liste_pilote(self):
        plan = self._plan("mesure-psql-1", "mesure-psql-2")
        pilote = parts.read_list(REPO / "tests" / "parts" / "pilote-psql.txt",
                                 parts.modules())
        vus = [m for e in plan["parts"]["psql"] for m in e["modules"]]
        self.assertEqual(sorted(pilote), sorted(vus))
        self.assertTrue(all(e["pilot_list"] for e in plan["parts"]["psql"]))

    def test_le_plan_refuse_une_part_inconnue(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "plan.json"
            proc = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "test-parts.py"), "plan",
                 "--out", str(out), "--parts", "mesure-psycopg-1 mesure-psycopg-3"],
                capture_output=True, text=True, cwd=REPO)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("non contiguës", proc.stderr)


class NombreDePartsTest(unittest.TestCase):
    """#8261 — le cercle fermé : une carte périmée ne doit plus figer un
    découpage qui dépasse le plafond, donc ne jamais publier de carte."""

    # cible : 60 min × MARGE_PLAFOND / SURCOUT_CHARGE
    CIBLE = 60 * 60 * parts.MARGE_PLAFOND / parts.SURCOUT_CHARGE

    def test_le_cas_du_24_11(self):
        # 12 parts de ~3 018 s : chacune × 1,5 dépasse 60 min ; le plan
        # relève jusqu'à ce que la plus lourde tienne sous la cible.
        poids = {f"m{i:04d}": 3018.0 * 12 / 1200 for i in range(1200)}
        n = parts.nombre_de_parts(poids, 12, 60, 32)
        self.assertGreater(n, 12)
        lourde = max(sum(poids[m] for m in p) for p in parts.split(poids, n))
        self.assertLessEqual(lourde, self.CIBLE)
        avant = max(sum(poids[m] for m in p) for p in parts.split(poids, n - 1))
        self.assertGreater(avant, self.CIBLE, "une part de trop")

    def test_sous_le_plafond_le_plancher_reste(self):
        poids = {f"m{i}": 10.0 for i in range(100)}
        self.assertEqual(parts.nombre_de_parts(poids, 12, 60, 32), 12)

    def test_borne_par_parts_max(self):
        poids = {f"m{i}": 1000.0 for i in range(1000)}
        self.assertEqual(parts.nombre_de_parts(poids, 12, 60, 20), 20)

    def test_un_module_insecable_n_ajoute_pas_de_parts_inutiles(self):
        # un module seul au-delà de la cible : une part de plus ne l'allège
        # pas, le plan s'arrête (et l'avertissement #2224 le nomme)
        poids = {"lourd": 10_000.0, **{f"m{i}": 10.0 for i in range(50)}}
        self.assertEqual(parts.nombre_de_parts(poids, 2, 60, 32), 2)

    def test_un_module_insecable_n_arrete_pas_les_autres_parts(self):
        # #10332 (run 48884702205, 11/12) : test_1155_staging (3 057 s) seul
        # en psycopg 1/13 arrêtait le relèvement ; les douze autres parts, à
        # 2 907 s, étaient coupées à 60 min.
        poids = {"test_1155_staging": 3057.0,
                 **{f"m{i:04d}": 2907.0 * 12 / 1960 for i in range(1960)}}
        n = parts.nombre_de_parts(poids, 12, 60, 32)
        self.assertGreater(n, 13)
        secables = [sum(poids[m] for m in p) for p in parts.split(poids, n) if len(p) > 1]
        self.assertLessEqual(max(secables), self.CIBLE)
        self.assertIn(["test_1155_staging"], parts.split(poids, n))

    def test_un_palier_du_decoupage_n_arrete_pas(self):
        # relecture ameesh-cx2 (gel #46410) : 25 modules de 1 300 s, plus
        # lourde à 2 600 s pour 13 comme pour 14 parts ; s'arrêter au palier
        # rendait 13 (65 min sous charge), alors que 25 parts tiennent.
        poids = {f"m{i:02d}": 1300.0 for i in range(25)}
        n = parts.nombre_de_parts(poids, 12, 60, 32)
        lourde = max(sum(poids[m] for m in p) for p in parts.split(poids, n))
        self.assertLessEqual(lourde, self.CIBLE)
        self.assertEqual(n, 25)

    def test_sans_plafond_ni_parts_max(self):
        poids = {f"m{i}": 1000.0 for i in range(1000)}
        self.assertEqual(parts.nombre_de_parts(poids, 12, None, 32), 12)
        self.assertEqual(parts.nombre_de_parts(poids, 12, 60, None), 12)


class PartsIncompletesTest(unittest.TestCase):
    """Les quatre témoins du garde-fou (`map.parts_incompletes`)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.racine = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _part(self, nom: str, durees=None, flux: bool = False):
        dossier = self.racine / nom
        dossier.mkdir(parents=True, exist_ok=True)
        if durees is not None:
            (dossier / "durees.json").write_text(json.dumps(durees), encoding="utf-8")
        if flux:
            (dossier / "flux.jsonl").write_text('{"type": "debut"}\n', encoding="utf-8")
        return str(dossier)

    def _check(self, attendus):
        dossiers = [str(p) for p in sorted(self.racine.iterdir())]
        return carte.parts_incompletes(dossiers, attendus)

    def test_mesure_complete(self):
        self._part("mesure-psycopg-1", {"psycopg": {"test_a": 12.0}})
        self._part("mesure-psql-1", {"psql": {"test_b": 3.0}})
        self.assertEqual([], self._check(["mesure-psycopg-1", "mesure-psql-1"]))

    def test_part_absente(self):
        self._part("mesure-psycopg-1", {"psycopg": {"test_a": 12.0}})
        problemes = self._check(["mesure-psycopg-1", "mesure-psql-1"])
        self.assertEqual(len(problemes), 1)
        self.assertIn("mesure-psql-1 : artefact absent", problemes[0])

    def test_part_annulee_artefact_sans_durees(self):
        # le cas réel psy1 du run 38610188898 : 18 Mo d'artefact, pas de durees.json
        self._part("mesure-psycopg-1", None, flux=True)
        problemes = self._check(["mesure-psycopg-1"])
        self.assertEqual(len(problemes), 1)
        self.assertIn("aucune durée écrite", problemes[0])

    def test_durees_vides(self):
        self._part("mesure-psycopg-1", {})
        problemes = self._check(["mesure-psycopg-1"])
        self.assertEqual(len(problemes), 1)
        self.assertIn("durées vides", problemes[0])

    def test_durees_illisibles(self):
        dossier = self.racine / "mesure-psycopg-1"
        dossier.mkdir(parents=True)
        (dossier / "durees.json").write_text("{", encoding="utf-8")
        problemes = self._check(["mesure-psycopg-1"])
        self.assertEqual(len(problemes), 1)
        self.assertIn("illisible", problemes[0])


class MergeRefuseTest(unittest.TestCase):
    """La ligne de commande refuse et n'écrit aucune carte."""

    def test_le_cli_refuse_une_part_manquante(self):
        with tempfile.TemporaryDirectory() as tmp:
            racine = pathlib.Path(tmp)
            part = racine / "mesure-psycopg-1"
            part.mkdir()
            (part / "durees.json").write_text('{"psycopg": {"test_a": 1.0}}', encoding="utf-8")
            sortie = racine / "carte.json.gz"
            proc = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "map.py"), "merge",
                 "--output", str(sortie), "--attendu", "mesure-psycopg-1 mesure-psql-1",
                 str(part)],
                capture_output=True, text=True, cwd=REPO)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(sortie.exists(), "aucune carte ne doit être publiée")
            self.assertIn("::error::mesure incomplète : mesure-psql-1", proc.stdout)
            self.assertIn("artefact absent", proc.stdout)

    def test_le_cli_refuse_une_couverture_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            racine = pathlib.Path(tmp)
            part = racine / "mesure-psycopg-1"
            part.mkdir()
            (part / "durees.json").write_text(
                json.dumps({"psycopg": {"a": 1.0, "d": 1.0}}), encoding="utf-8")
            plan = racine / "plan.json"
            plan.write_text(json.dumps(PLAN_K1), encoding="utf-8")
            sortie = racine / "carte.json.gz"
            proc = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "map.py"), "merge",
                 "--output", str(sortie), "--plan", str(plan),
                 "--attendu", "mesure-psycopg-1", str(part)],
                capture_output=True, text=True, cwd=REPO)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(sortie.exists(), "aucune carte ne doit être publiée")
            self.assertIn("::error::couverture incomplète", proc.stdout)
            self.assertIn("module du plan non mesuré : b", proc.stdout)


class BorneDesTestsSousMesureTest(unittest.TestCase):
    """#3604 : un test bloqué est nommé, et les suivants tournent."""

    class _Suite(unittest.TestCase):
        continu = False

        def test_bloque(self):
            time.sleep(30)

        def test_continue(self):
            type(self).continu = True

    def test_la_borne_nomme_le_test_et_les_suivants_tournent(self):
        resultat_cls = parts._result_class(None, {}, None, None, 0.2)
        runner = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0,
                                         resultclass=resultat_cls)
        ancien = parts.armer_borne(0.2)
        try:
            resultat = runner.run(
                unittest.TestLoader().loadTestsFromTestCase(self._Suite))
        finally:
            parts.signal.setitimer(parts.signal.ITIMER_REAL, 0)
            if ancien is not None:
                parts.signal.signal(parts.signal.SIGALRM, ancien)
        self.assertEqual(resultat.testsRun, 2)
        self.assertEqual(len(resultat.errors), 1)
        self.assertIn("TestTimeout", resultat.errors[0][1])
        self.assertTrue(self._Suite.continu)


class ClasseSauteeMesureeTest(unittest.TestCase):
    """#10363 — un module dont toute la classe saute au `setUpClass` figure aux
    durées de sa part : sur l'hôte hébergé (#10351), test_5711 saute ainsi, et
    la carte était refusée (« module du plan non mesuré »)."""

    MODULE = "tests.test_10363_temoin_saute"

    def setUp(self):
        import types

        module = types.ModuleType(self.MODULE)

        class Sautee(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("hôte sans Python root")

            def test_a(self):
                pass  # pragma: no cover

        Sautee.__module__ = self.MODULE
        module.Sautee = Sautee
        sys.modules[self.MODULE] = module
        self.addCleanup(sys.modules.pop, self.MODULE, None)
        self.suite = unittest.TestSuite([Sautee("test_a")])

    def test_le_module_saute_figure_aux_durees(self):
        classe = parts._result_class(None, {}, None, None)
        runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=classe)
        resultat = runner.run(self.suite)
        self.assertEqual(1, len(resultat.skipped))
        self.assertIn("test_10363_temoin_saute", resultat.durations)


class SousTestSauteTest(unittest.TestCase):
    """#10388 — un `skipTest` dans un `subTest` (régression #10363) : la
    durée reste au module du test parent, jamais au pseudo-module
    `runTest` du `_SubTest` (carte refusée, run 49031636815 : « runTest :
    mesuré dans plusieurs parts »)."""

    MODULE = "tests.test_10388_temoin_sous_test"

    def setUp(self):
        import types

        module = types.ModuleType(self.MODULE)

        class SousTests(unittest.TestCase):
            def test_a(self):
                for i in range(2):
                    with self.subTest(i=i):
                        if i:
                            self.skipTest("cas indisponible")

        SousTests.__module__ = self.MODULE
        module.SousTests = SousTests
        sys.modules[self.MODULE] = module
        self.addCleanup(sys.modules.pop, self.MODULE, None)
        self.suite = unittest.TestSuite([SousTests("test_a")])

    def test_le_saut_reste_au_module_du_test(self):
        flux = []

        class Flux:
            def write(self, type_, **champs):
                flux.append((type_, champs))

        classe = parts._result_class(Flux(), {}, None, None)
        runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=classe)
        resultat = runner.run(self.suite)
        self.assertEqual(1, len(resultat.skipped))
        self.assertEqual({"test_10388_temoin_sous_test"}, set(resultat.durations))
        modules = {champs["module"] for type_, champs in flux if type_ == "test"}
        self.assertEqual({"test_10388_temoin_sous_test"}, modules)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
