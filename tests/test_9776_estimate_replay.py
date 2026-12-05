# SPDX-License-Identifier: AGPL-3.0-only
"""#9776 : rapport de biais du moteur d'estimation, rejeu à l'aveugle des lots
livrés du mois écoulé (spec #7034 §4 et §10, critère 3).

Chaque lot de la fenêtre est estimé par un moteur nourri des seuls lots livrés
avant sa création ; on mesure la couverture du p80 et l'erreur médiane,
comparée à celle des estimations faites à la main. Tests sans base (rejeu,
critère, contenu stable de la table), puis sur Postgres réel (`work estimates
--bias`, publication quotidienne).
"""
from __future__ import annotations

import json
import unittest

from ameesh import estimate_replay, estimates, registry, work

from .support import PgTestCase

DAY = 86400.0
NOW = 1_800_000_000.0


def _case(i, *, delivered, created=None, effort=30.0, delay=120.0, elapsed=60.0,
          hand=None, type_="evolution", profile="opus-5.5/high"):
    obs = {"lot": i, "project": "ameesh", "type": type_, "size": "m",
           "profile": profile, "effort_minutes": effort, "delay_minutes": delay,
           "cost_usd": 1.0, "stages": {}, "delivered_ts": delivered}
    return {"observation": obs,
            "created_ts": delivered - 3 * 3600 if created is None else created,
            "elapsed_minutes": elapsed, "hand_minutes": hand}


class ReplayTest(unittest.TestCase):

    def test_aveugle_corpus_livre_avant_la_creation(self):
        # cinq lots anciens (hors fenêtre), puis deux dans la fenêtre
        old = [_case(i, delivered=NOW - 60 * DAY + i * DAY, effort=10.0 * i)
               for i in range(1, 6)]
        recent = [_case(10, delivered=NOW - 2 * DAY, effort=25.0, hand=30.0,
                        elapsed=50.0),
                  # créé avant la livraison des anciens : aucun corpus
                  _case(11, delivered=NOW - DAY, created=NOW - 90 * DAY)]
        rep = estimate_replay.replay(old + recent, now=NOW)
        self.assertEqual(rep["lots"], 2)
        effort = rep["metrics"]["effort"]
        self.assertEqual((effort["lots"], effort["estimated"], effort["insufficient"]),
                         (2, 1, 1))
        # p50 30, p80 42 sur 10..50 : 25 est couvert, erreur ×1,2, surestimé
        self.assertEqual((effort["covered"], effort["coverage_p80"]), (1, 1.0))
        self.assertEqual(effort["median_error"], 1.2)
        self.assertEqual((effort["under"], effort["over"]), (0, 1))
        # le lot rejoué n'entre pas dans son propre corpus
        self.assertEqual(rep["blind_cutoff"], "created")

    def test_comparaison_a_la_main_sur_les_memes_lots(self):
        old = [_case(i, delivered=NOW - 40 * DAY + i * DAY, elapsed=60.0)
               for i in range(1, 6)]
        recent = [_case(20, delivered=NOW - DAY, elapsed=60.0, hand=240.0),
                  _case(21, delivered=NOW - DAY, elapsed=90.0, hand=30.0),
                  # sans estimation à la main : hors comparaison
                  _case(22, delivered=NOW - DAY, elapsed=60.0)]
        rep = estimate_replay.replay(old + recent, now=NOW)
        hand = rep["hand"]
        self.assertEqual(hand["lots"], 2)
        # moteur : p50 60 → ×1 et ×1,5 ; main : ×4 et ×3
        self.assertEqual(hand["engine_median_error"], 1.25)
        self.assertEqual(hand["hand_median_error"], 3.5)
        self.assertTrue(hand["engine_better"])
        self.assertEqual(hand["hand_coverage"], 0.5)
        self.assertEqual(rep["metrics"]["elapsed"]["estimated"], 3)

    def test_critere_rendu_avec_ses_ecarts(self):
        old = [_case(i, delivered=NOW - 40 * DAY + i * DAY, effort=10.0)
               for i in range(1, 6)]
        # effort réel bien au-delà du p80 : couverture 0 %
        recent = [_case(30 + i, delivered=NOW - DAY, effort=100.0, hand=120.0)
                  for i in range(3)]
        rep = estimate_replay.replay(old + recent, now=NOW)
        crit = rep["criterion"]
        self.assertEqual(rep["metrics"]["effort"]["coverage_p80"], 0.0)
        self.assertFalse(crit["coverage_ok"])
        self.assertTrue(crit["error_ok"])        # écoulé : moteur ×1, main ×2
        self.assertFalse(crit["met"])
        self.assertIn("effort: p80 coverage 0% < 70%", crit["gaps"])
        self.assertIn("NO", estimate_replay.format_report(rep))

    def test_sans_lot_rien_d_invente(self):
        rep = estimate_replay.replay([], now=NOW)
        self.assertEqual(rep["lots"], 0)
        self.assertIsNone(rep["metrics"]["delay"]["coverage_p80"])
        self.assertIsNone(rep["criterion"]["met"])
        self.assertIsNone(rep["hand"]["engine_better"])
        self.assertIn("not measurable", estimate_replay.format_report(rep))

    def test_trou_de_mesure_hors_couverture(self):
        old = [_case(i, delivered=NOW - 40 * DAY + i * DAY) for i in range(1, 6)]
        recent = [_case(40, delivered=NOW - DAY, effort=None)]
        recent[0]["observation"]["effort_minutes"] = None
        rep = estimate_replay.replay(old + recent, now=NOW)
        self.assertEqual(rep["metrics"]["effort"]["lots"], 0)
        self.assertEqual(rep["metrics"]["delay"]["lots"], 1)

    def test_cas_depuis_la_ligne_d_historique(self):
        row = {"created_ts": NOW - 7200, "started_ts": NOW - 3600, "merged_ts": NOW,
               "estimate_minutes": 90, "estimate_by": "orch", "late": False}
        self.assertEqual(estimate_replay.case({}, row)["elapsed_minutes"], 60.0)
        self.assertEqual(estimate_replay.case({}, row)["hand_minutes"], 90.0)
        # tardive ou proposée par la table de référence : pas une estimation à la main
        self.assertIsNone(estimate_replay.case({}, dict(row, late=True))["hand_minutes"])
        self.assertIsNone(estimate_replay.case(
            {}, dict(row, estimate_by=estimates.REFERENCE_ESTIMATOR))["hand_minutes"])
        self.assertIsNone(estimate_replay.case(
            {}, dict(row, started_ts=None))["elapsed_minutes"])

    def test_corpus_borne_a_l_historique_du_moteur(self):
        self.assertEqual(estimate_replay.HISTORY, estimates.HISTORY_LIMIT)
        # dix anciens à 100 min puis cinq à 10 min : un historique de cinq
        # lots ne voit que les derniers
        old = [_case(i, delivered=NOW - 60 * DAY + i * DAY, effort=100.0)
               for i in range(1, 11)]
        old += [_case(20 + i, delivered=NOW - 45 * DAY + i * DAY, effort=10.0)
                for i in range(5)]
        recent = [_case(50, delivered=NOW - DAY, effort=10.0)]
        short = estimate_replay.replay(old + recent, now=NOW, history=5)
        self.assertEqual(short["metrics"]["effort"]["median_error"], 1.0)
        full = estimate_replay.replay(old + recent, now=NOW)
        self.assertEqual(full["metrics"]["effort"]["median_error"], 10.0)
        # des cas lus incomplets : l'historique court est dit
        partial = estimate_replay.replay(old[-3:] + recent, now=NOW, history=5,
                                         complete=False)
        self.assertEqual(partial["short_history"], 1)
        self.assertIn("shorter history", estimate_replay.format_report(partial))
        self.assertIsNone(partial["criterion"]["met"])

    def test_lecture_tronquee_critere_non_mesurable(self):
        # revue #51001 : des cas lus qui n'atteignent pas le début de la
        # fenêtre ne déclarent jamais le critère atteint
        old = [_case(i, delivered=NOW - 60 * DAY + i * DAY, elapsed=60.0)
               for i in range(1, 11)]
        recent = [_case(20 + i, delivered=NOW - (10 - i) * DAY, elapsed=60.0,
                        hand=240.0) for i in range(5)]
        full = estimate_replay.replay(old + recent, now=NOW, history=5)
        self.assertTrue(full["criterion"]["met"])
        self.assertFalse(full["window_truncated"])
        cut = estimate_replay.replay((old + recent)[-6:], now=NOW, history=5,
                                     complete=False)
        self.assertEqual((cut["window_truncated"], cut["short_history"]), (False, 4))
        self.assertIsNone(cut["criterion"]["met"])
        self.assertTrue(any("truncated" in gap for gap in cut["criterion"]["gaps"]))
        # sans lot antérieur à la fenêtre parmi les cas lus
        edge = estimate_replay.replay(recent, now=NOW, history=5, complete=False)
        self.assertTrue(edge["window_truncated"])
        self.assertIn("window not read in full", estimate_replay.format_report(edge))
        reach = estimate_replay.coverage(old + recent, now=NOW, history=5)
        self.assertEqual(reach, {"reaches_before": True, "short_history": 0})

    def test_moteur_borne_par_la_livraison(self):
        from ameesh import estimation_engine as engine
        obs = [_case(i, delivered=NOW + i, effort=float(i))["observation"]
               for i in range(1, 11)]
        model = engine.build(obs)
        target = {"project": "ameesh", "type": "evolution", "size": "m",
                  "profile": "opus-5.5/high"}
        self.assertEqual(model.estimate(target)["effort"]["samples"], 10)
        bounded = model.estimate(target, delivered_since=NOW + 3,
                                 delivered_before=NOW + 9)
        self.assertEqual((bounded["effort"]["samples"], bounded["effort"]["p50"]),
                         (6, 5.5))
        self.assertTrue(model.estimate(target, delivered_before=NOW + 3)
                        ["effort"]["insufficient"])

    def test_facteur_symetrique_et_plancher(self):
        self.assertEqual(estimate_replay.error_factor(30, 60), 2.0)
        self.assertEqual(estimate_replay.error_factor(120, 60), 2.0)
        self.assertEqual(estimate_replay.error_factor(0, 0), 1.0)
        self.assertEqual(estimate_replay.error_factor(10, 0), 10.0)

    def test_table_publiee_porte_le_rejeu_contenu_stable(self):
        cases = [_case(i, delivered=NOW - 40 * DAY + i * DAY) for i in range(1, 6)]
        cases += [_case(9, delivered=NOW - DAY)]
        obs = [c["observation"] for c in cases]
        body = estimates.build_reference_v2([], {}, obs, now=NOW, replay_cases=cases)
        replay = body["engine"]["replay"]
        self.assertEqual((replay["schema"], replay["lots"]),
                         ("ameesh-estimate-replay/1", 1))
        self.assertEqual(replay["to_ts"], NOW)
        # la fenêtre glisse, les chiffres restent : rien à republier
        later = estimates.build_reference_v2([], {}, obs, now=NOW + 3600,
                                             replay_cases=cases)
        self.assertEqual(estimates._content(later), estimates._content(body))
        text = estimates.format_published({"id": 1, "body": body})
        self.assertIn("estimation bias: blind replay", text)


class ReplayPgTest(PgTestCase):

    def setUp(self) -> None:
        super().setUp()
        for name in ("orch", "dev1", "auditeur"):
            registry.upsert(self.db, name, harness="claude", host=self.cfg.host)

    def _deliver(self, lot_id, *, days_ago, minutes):
        work.assign(self.db, lot_id, "dev1")
        work.move(self.db, lot_id, "build")
        work.close_merged(self.db, lot_id, sha="abcdef1")
        at = float(self.db.query(
            "SELECT extract(epoch from now())::float8 AS at_epoch")[0]["at_epoch"]) - days_ago * DAY
        self.db.execute(
            "UPDATE work_items SET started_at = to_timestamp(%s) - make_interval(mins => %s),"
            "       created_at = to_timestamp(%s) - make_interval(mins => %s)"
            " WHERE id = %s", (at, minutes, at, minutes + 30, int(lot_id)))
        self.db.execute(
            "UPDATE work_item_estimates SET at = to_timestamp(%s) - make_interval(mins => %s)"
            " WHERE work_item_id = %s", (at, minutes + 35, int(lot_id)))
        self.db.execute(
            "UPDATE work_item_milestones SET at = to_timestamp(%s) WHERE work_item_id = %s"
            " AND kind = 'merged'", (at, int(lot_id)))
        self.db.execute(
            "INSERT INTO work_item_measures (work_item_id, started_at, merged_at,"
            " total_minutes, agent_minutes, review_minutes, human_minutes, ci_minutes,"
            " agent_source)"
            " VALUES (%s, to_timestamp(%s) - make_interval(mins => %s), to_timestamp(%s),"
            "         %s, %s, 0, 0, 1, 'turns')",
            (int(lot_id), at, minutes, at, minutes, minutes / 2))
        self.db.execute(
            "INSERT INTO turn_costs (agent, harness, model, effort, usd, work_item_id)"
            " VALUES ('dev1', 'claude', 'opus-5.5', 'high', 0.5, %s)", (int(lot_id),))

    def test_rapport_a_la_demande_et_au_passage_quotidien(self):
        # cinq lots livrés il y a 40 à 36 jours, puis deux dans le mois écoulé
        for k, minutes in enumerate((20, 30, 40, 50, 60)):
            lot = work.add(self.db, title="ancien %d" % k, actor="orch",
                           estimate=minutes, size="m", app="ameesh")
            self._deliver(lot["id"], days_ago=40 - k, minutes=minutes)
        for k, minutes in enumerate((40, 45)):
            lot = work.add(self.db, title="récent %d" % k, actor="orch",
                           estimate=minutes * 4, size="m", app="ameesh")
            self._deliver(lot["id"], days_ago=3 - k, minutes=minutes)

        proc = self.mesh("work", "estimates", "--bias", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rep = json.loads(proc.stdout)
        self.assertEqual(rep["lots"], 2)
        elapsed = rep["metrics"]["elapsed"]
        # p50 40, p80 52 sur 20..60 ; le second récent voit aussi le premier
        self.assertEqual((elapsed["estimated"], elapsed["covered"]), (2, 2))
        self.assertEqual(rep["hand"]["lots"], 2)
        self.assertTrue(rep["hand"]["engine_better"])
        self.assertEqual(rep["metrics"]["effort"]["estimated"], 2)
        self.assertIn("estimation bias", self.mesh("work", "estimates", "--bias").stdout)
        refused = self.mesh("work", "estimates", "--bias", "--app", "ameesh")
        self.assertEqual(refused.returncode, 2)

        proc = self.mesh("work", "estimates", "--publish", "--actor", "human:smichea",
                         "--mesh", "manaty")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("estimation bias: blind replay", proc.stdout)
        body = estimates.current_reference(self.db)["body"]
        self.assertEqual(body["engine"]["replay"]["metrics"], rep["metrics"])
        self.assertTrue(estimates.publish(self.db, actor="auditeur",
                                          mesh_name="manaty")["unchanged"])

        # revue #51001 : une première lecture trop courte double jusqu'à
        # couvrir la fenêtre ; rien n'est perdu en silence
        now = float(self.db.query(
            "SELECT extract(epoch from now())::float8 AS at_epoch")[0]["at_epoch"])
        rows, _obs, complete = estimate_replay.read(self.db, now=now, limit=2)
        self.assertEqual((len(rows), complete), (7, True))
        small = estimate_replay.report(self.db, now=now, limit=2)
        self.assertEqual(small["metrics"], rep["metrics"])
        self.assertFalse(small["window_truncated"])


if __name__ == "__main__":
    unittest.main()
