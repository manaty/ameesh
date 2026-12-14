"""#10370 : `budget_drift` compare la dépense heure par heure. Un excès réel
tenu dans une minorité d'heures, les autres concordant au cent (#10166),
désigne un consommateur hors du grand livre et nomme ces heures ; un écart
réparti sur toutes les heures garde la piste du barème. La baisse entre deux
relevés n'est rangée dans une heure que si l'intervalle y tient entier ;
sinon elle est citée comme plage incertaine, entière, jamais répartie."""

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation

NOW = 20833 * 86400.0           # minuit UTC
START = NOW - 86400.0
STEP = 900.0                    # un relevé toutes les 15 minutes
H = 3600.0


def scenario(counted_per_step, real_per_step, bursts=(), skip=()):
    """Relevés et lignes de `turn_costs` sur 24 h. `bursts` : {décalage du
    relevé depuis START : $ dépensés hors du grand livre avant lui} ;
    `skip` : décalages des relevés absents."""
    bursts, skip = dict(bursts), set(skip)
    total, rows, costs = 500.0, [], []
    rows.append(dict(provider="deepseek", currency="USD", total=total,
                     observed_ts=START, account=None))
    prev = START
    offset = 0.0
    while offset < 86400.0:
        offset += STEP
        costs.append((START + offset - STEP / 2, counted_per_step))
        if offset in skip:
            continue
        at = START + offset
        total = round(total - real_per_step * (at - prev) / STEP - bursts.pop(offset, 0.0), 2)
        rows.append(dict(provider="deepseek", currency="USD", total=total,
                         observed_ts=at, account=None))
        prev = at
    return rows, costs


def drift(rows, costs):
    def spent_between(lo, hi, *, harnesses):
        return sum(usd for ts, usd in costs if lo < ts <= hi)
    store = SimpleNamespace(operations=SimpleNamespace(balances=mock.Mock(return_value=rows)),
                            turn_costs=SimpleNamespace(spent_between=spent_between))
    with mock.patch("ameesh.storage.of", return_value=store):
        return exploitation._budget_drift(object(), NOW, paid=("deepseek",))


class DriftHoursTest(unittest.TestCase):

    def test_10166_rafale_hors_grand_livre(self):
        # 0,25 $ comptés et dépensés par quart d'heure, plus deux rafales
        # hors turn_costs : 10 $ dans 03:00-03:15, 8 $ dans 17:00-17:15
        rows, costs = scenario(0.25, 0.25, {3 * H + STEP: 10.0, 17 * H + STEP: 8.0})
        [alert] = drift(rows, costs)
        self.assertAlmostEqual(alert["gap_usd"], -18.0, places=4)
        self.assertNotIn("check the price list", alert["detail"])
        self.assertIn("spend outside the ledger", alert["detail"])
        self.assertIn("03:00 (+10.00 $)", alert["detail"])
        self.assertIn("17:00 (+8.00 $)", alert["detail"])
        self.assertIn("dsh outside the runner", alert["detail"])
        self.assertEqual([(h["kind"], h["start_ts"]) for h in alert["off_ledger_hours"]],
                         [("hour", START + 3 * H), ("hour", START + 17 * H)])
        self.assertEqual([h["excess_usd"] for h in alert["off_ledger_hours"]], [10.0, 8.0])

    def test_releve_a_l_heure_pile_range_l_heure_precedente(self):
        # la baisse constatée par le relevé de 03:00 a eu lieu de 02:45 à 03:00
        rows, costs = scenario(0.25, 0.25, {3 * H: 15.0})
        [alert] = drift(rows, costs)
        self.assertIn("02:00 (+15.00 $)", alert["detail"])
        self.assertNotIn("03:00 (", alert["detail"])

    def test_intervalle_a_cheval_reste_une_plage(self):
        # relevé de 03:00 absent : 02:45-03:15 franchit l'heure ; la rafale
        # n'est ni répartie ni rangée dans une heure
        rows, costs = scenario(0.25, 0.25, {3 * H + STEP: 15.0}, skip={3 * H})
        [alert] = drift(rows, costs)
        self.assertIn("uncertain ranges (readings across an hour boundary): "
                      "02:45-03:15 (+15.00 $)", alert["detail"])
        self.assertNotIn("the gap sits in", alert["detail"])
        self.assertNotIn("02:00 (", alert["detail"])
        self.assertNotIn("03:00 (", alert["detail"])
        self.assertNotIn("7.50", alert["detail"])
        [span] = alert["off_ledger_hours"]
        self.assertEqual((span["kind"], span["start_ts"], span["end_ts"], span["excess_usd"]),
                         ("span", START + 2 * H + 3 * STEP, START + 3 * H + STEP, 15.0))

    def test_releves_espaces_cites_comme_plage(self):
        # aucun relevé de 05:00 à 09:00 : la rafale n'a pas d'heure
        rows, costs = scenario(0.25, 0.25, {9 * H: 15.0},
                               skip={5 * H + k * STEP for k in range(1, 16)})
        [alert] = drift(rows, costs)
        self.assertIn("05:00-09:00 (+15.00 $)", alert["detail"])
        for hour in ("05:00 (", "06:00 (", "07:00 (", "08:00 ("):
            self.assertNotIn(hour, alert["detail"])
        [span] = alert["off_ledger_hours"]
        self.assertEqual((span["kind"], span["start_ts"], span["end_ts"]),
                         ("span", START + 5 * H, START + 9 * H))

    def test_plage_et_heure_ensemble(self):
        rows, costs = scenario(0.25, 0.25, {9 * H: 10.0, 17 * H + STEP: 8.0},
                               skip={5 * H + k * STEP for k in range(1, 16)})
        [alert] = drift(rows, costs)
        self.assertIn("the gap sits in 17:00 (+8.00 $) UTC; uncertain ranges (readings "
                      "across an hour boundary): 05:00-09:00 (+10.00 $) UTC", alert["detail"])

    def test_10486_tours_a_cheval_n_effacent_pas_la_rafale(self):
        # 14/12 : une rafale (ici 12 $) hors turn_costs à 08:00 ; trois tours
        # consomment dans une heure et sont comptés à leur fin, l'heure
        # suivante (compté > réel dans celle-ci)
        shifted = {10: 0.3, 19: 0.2, 2: 0.4}
        rows, costs = scenario(0.25, 0.25, {8 * H + STEP: 12.0,
                                            **{h * H + STEP: usd for h, usd in shifted.items()}})
        costs += [(START + (h + 1) * H + 100, usd) for h, usd in shifted.items()]
        [alert] = drift(rows, costs)
        self.assertIn("spend outside the ledger", alert["detail"])
        self.assertIn("the gap sits in 08:00 (+12.00 $) UTC", alert["detail"])
        self.assertEqual([h["start_ts"] for h in alert["off_ledger_hours"]], [START + 8 * H])

    def test_ecart_uniforme_reste_le_bareme(self):
        # barème sous-évalué d'un tiers : chaque heure s'écarte pareil
        rows, costs = scenario(0.25, 0.375)
        [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))
        self.assertNotIn("off_ledger_hours", alert)

    def test_surcompte_reste_le_bareme(self):
        # compté au-dessus du réel : un consommateur hors grand livre ne
        # l'explique pas
        rows, costs = scenario(0.25, 0.25)
        costs.append((START + 3 * H + 100, 30.0))
        [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))

    def test_rafales_majoritaires_reste_le_bareme(self):
        rows, costs = scenario(0.25, 0.25, {h * H + STEP: 2.0 for h in range(13)})
        [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))

    def test_lecture_horaire_impossible_reste_le_bareme(self):
        rows, costs = scenario(0.25, 0.25, {3 * H + STEP: 20.0})
        with mock.patch.object(exploitation, "_drift_hours", side_effect=RuntimeError):
            [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))


if __name__ == "__main__":
    unittest.main()
