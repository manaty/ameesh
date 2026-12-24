"""#10370 : `budget_drift` compare la dépense heure par heure. Un excès réel
tenu dans une minorité d'heures, les autres concordant au cent (#10166),
désigne un consommateur hors du grand livre et nomme ces heures ; un écart
réparti sur toutes les heures garde la piste du barème. La baisse entre deux
relevés n'est rangée dans une heure que si l'intervalle y tient entier ;
sinon elle est citée comme plage incertaine, entière, jamais répartie.
#11075 : un débit hors grand livre continu, réparti sur heures avec et sans
tours, est signalé comme hypothèse dès que des unités sans dépense comptée
montrent une baisse de solde ; une facturation différée des tours du runner,
éventuellement sous un barème faux, donne la même signature et la sortie ne
doit donc écarter ni le barème ni le décalage de facturation."""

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


def diffuse_scenario(active_hours=(5, 6, 7), counted_per_step=0.25,
                     leak_per_hour=0.08, factor=1.0, skip=()):
    """24 h de relevés avec des tours seulement dans `active_hours`
    (`counted_per_step` par quart d'heure), un barème appliqué à `factor`,
    et une baisse hors grand livre continue de `leak_per_hour` sur toutes
    les heures. `skip` : décalages des relevés absents (plages)."""
    skip = set(skip)
    total, rows, costs = 500.0, [], []
    rows.append(dict(provider="deepseek", currency="USD", total=total,
                     observed_ts=START, account=None))
    offset = 0.0
    pending = 0.0
    while offset < 86400.0:
        offset += STEP
        at = START + offset
        hour = int((at - STEP / 2 - START) // H)
        counted = counted_per_step if hour in active_hours else 0.0
        if counted:
            costs.append((at - STEP / 2, counted))
        pending += counted * factor + leak_per_hour * STEP / H
        if offset in skip:
            continue
        total = round(total - pending, 2)
        pending = 0.0
        rows.append(dict(provider="deepseek", currency="USD", total=total,
                         observed_ts=at, account=None))
    return rows, costs


def delayed_scenario(active_hours=(0, 1, 2), counted_per_step=0.25, factor=2.0):
    """Facturation décalée sous un barème faux : `active_hours` porte les
    tours et leur part de débit (`counted_per_step` par quart d'heure), le
    reste du débit réel (facteur `factor`) n'apparaît que dans les heures
    sans tour, plus tard."""
    active = set(active_hours)
    counted_total = counted_per_step * 4 * len(active)
    real_total = counted_total * factor
    real_active = counted_total
    delayed = real_total - real_active
    idle_hours = 24 - len(active)
    active_rate = real_active / len(active)
    delayed_rate = delayed / idle_hours
    spent, rows, costs = 0.0, [], []
    rows.append(dict(provider="deepseek", currency="USD", total=500.0,
                     observed_ts=START, account=None))
    offset = 0.0
    while offset < 86400.0:
        offset += STEP
        at = START + offset
        hour = int((at - STEP / 2 - START) // H)
        counted = counted_per_step if hour in active else 0.0
        if counted:
            costs.append((at - STEP / 2, counted))
        spent += (active_rate if hour in active else delayed_rate) * STEP / H
        rows.append(dict(provider="deepseek", currency="USD",
                         total=round(500.0 - spent, 2),
                         observed_ts=at, account=None))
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

    def test_11075_debit_continu_hors_grand_livre(self):
        # 23/12 réel : 3 heures avec tours (3 $ comptés) et 21 heures sans
        # tour, une baisse continue de 0,08 $/h (1,92 $ hors grand livre).
        # Un relevé manquant forme une plage sans compté.
        rows, costs = diffuse_scenario(skip={13 * H})
        [alert] = drift(rows, costs)
        self.assertAlmostEqual(alert["gap_usd"], -1.92, places=4)
        self.assertIn("possible spend outside the ledger (hypothesis", alert["detail"])
        self.assertNotIn("not the price list", alert["detail"])
        self.assertIn("check the price list", alert["detail"])
        self.assertIn("delayed billing of runner turns", alert["detail"])
        self.assertIn("no counted turn_costs spend", alert["detail"])
        self.assertIn("22 unit(s)", alert["detail"])
        self.assertIn("1.68 $ of real balance drop", alert["detail"])
        self.assertIn("dsh outside the runner", alert["detail"])
        [span] = [h for h in alert["off_ledger_hours"] if h["kind"] == "span"]
        self.assertEqual(span["counted_usd"], 0.0)
        self.assertAlmostEqual(span["excess_usd"], 0.04, places=6)
        self.assertEqual(len(alert["off_ledger_hours"]), 22)
        self.assertTrue(all(h["counted_usd"] == 0.0 for h in alert["off_ledger_hours"]))
        self.assertAlmostEqual(sum(h["excess_usd"] for h in alert["off_ledger_hours"]),
                               1.68, places=6)
        active = {h["start_ts"] for h in alert["off_ledger_hours"]}
        for hour in (5, 6, 7):
            self.assertNotIn(START + hour * H, active)

    def test_11075_heures_sans_tour_sans_baisse_reste_le_bareme(self):
        # Barème sous-évalué sur treize heures avec tours, onze heures sans
        # tour sans aucune baisse : rien hors grand livre, piste du barème.
        rows, costs = diffuse_scenario(active_hours=tuple(range(2, 15)),
                                       leak_per_hour=0.0, factor=1.5)
        [alert] = drift(rows, costs)
        self.assertTrue(alert["detail"].endswith("check the price list"))
        self.assertNotIn("off_ledger_hours", alert)

    def test_11075_facturation_decalee_reste_hypothese(self):
        # Barème sous-évalué (6 $ réels pour 3 $ comptés) et débit différé :
        # la moitié du réel n'apparaît que dans les 21 heures sans dépense
        # comptée. Même signature que la piste hors grand livre ; la sortie
        # reste une hypothèse qui nomme le barème et la facturation décalée,
        # sans écarter le barème.
        rows, costs = delayed_scenario()
        [alert] = drift(rows, costs)
        self.assertAlmostEqual(alert["gap_usd"], -3.0, places=4)
        self.assertIn("possible spend outside the ledger (hypothesis", alert["detail"])
        self.assertNotIn("not the price list", alert["detail"])
        self.assertIn("delayed billing of runner turns", alert["detail"])
        self.assertIn("check the price list", alert["detail"])
        self.assertIn("billing lag", alert["detail"])
        self.assertEqual(len(alert["off_ledger_hours"]), 21)


if __name__ == "__main__":
    unittest.main()
