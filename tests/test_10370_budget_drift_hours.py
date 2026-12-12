"""#10370 : `budget_drift` compare la dépense heure par heure. Un excès réel
tenu dans une minorité d'heures, les autres concordant au cent (#10166),
désigne un consommateur hors du grand livre et nomme ces heures ; un écart
réparti sur toutes les heures garde la piste du barème."""

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation

NOW = 20833 * 86400.0           # minuit UTC
START = NOW - 86400.0
STEP = 900.0                    # un relevé toutes les 15 minutes


def scenario(counted_per_step, real_per_step, bursts=()):
    """Relevés et lignes de `turn_costs` sur 24 h ; `bursts` : {heure: $}
    dépensés hors du grand livre dans cette heure."""
    bursts = dict(bursts)
    total, rows, costs = 500.0, [], []
    at = START
    rows.append(dict(provider="deepseek", currency="USD", total=total,
                     observed_ts=at, account=None))
    while at < NOW:
        at += STEP
        costs.append((at - STEP / 2, counted_per_step))
        hour = int((at - START) // 3600)
        drop = real_per_step + (bursts.pop(hour) if hour in bursts else 0)
        total = round(total - drop, 2)
        rows.append(dict(provider="deepseek", currency="USD", total=total,
                         observed_ts=at, account=None))
    return rows, costs


def drift(rows, costs):
    def spent_between(lo, hi, *, harnesses):
        return sum(usd for ts, usd in costs if lo <= ts <= hi)
    store = SimpleNamespace(operations=SimpleNamespace(balances=mock.Mock(return_value=rows)),
                            turn_costs=SimpleNamespace(spent_between=spent_between))
    with mock.patch("ameesh.storage.of", return_value=store):
        return exploitation._budget_drift(object(), NOW, paid=("deepseek",))


class DriftHoursTest(unittest.TestCase):

    def test_10166_rafale_hors_grand_livre(self):
        # 0,25 $ comptés et dépensés par quart d'heure, plus deux rafales
        # hors turn_costs : 10 $ dans l'heure 3, 8 $ dans l'heure 17
        rows, costs = scenario(0.25, 0.25, {3: 10.0, 17: 8.0})
        [alert] = drift(rows, costs)
        self.assertAlmostEqual(alert["gap_usd"], -18.0, places=4)
        self.assertNotIn("check the price list", alert["detail"])
        self.assertIn("spend outside the ledger", alert["detail"])
        self.assertIn("03:00 (+10.00 $)", alert["detail"])
        self.assertIn("17:00 (+8.00 $)", alert["detail"])
        self.assertIn("dsh outside the runner", alert["detail"])
        self.assertEqual([h["start_ts"] for h in alert["off_ledger_hours"]],
                         [START + 3 * 3600, START + 17 * 3600])
        self.assertEqual([h["excess_usd"] for h in alert["off_ledger_hours"]], [10.0, 8.0])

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
        costs.append((START + 3 * 3600 + 100, 30.0))
        [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))

    def test_rafales_majoritaires_reste_le_bareme(self):
        rows, costs = scenario(0.25, 0.25, {h: 2.0 for h in range(13)})
        [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))

    def test_lecture_horaire_impossible_reste_le_bareme(self):
        rows, costs = scenario(0.25, 0.25, {3: 20.0})
        with mock.patch.object(exploitation, "_drift_hours", side_effect=RuntimeError):
            [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))


if __name__ == "__main__":
    unittest.main()
