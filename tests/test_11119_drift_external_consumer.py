"""#11119 : un consommateur externe connu partage la clé DeepSeek (un autre
mesh, hors de ce grand livre). Déclaré sur le profil (`external_consumers`),
`budget_drift` le nomme au lieu d'une dérive inexpliquée, sans masquer
l'alerte ; non déclaré, la sortie est inchangée. Un surcompte n'est jamais
expliqué par un consommateur externe."""

import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import accounts, exploitation

from tests.test_10370_budget_drift_hours import H, START, NOW, STEP, diffuse_scenario, scenario


def config(external=("autre-mesh",), *, adopt=True, other=False):
    profile = {"name": "compte-a", "type": "api_key_env", "key_env": "TEST_KEY",
               "adopts_unnamed": adopt}
    if external is not None:
        profile["external_consumers"] = list(external)
    profiles = [profile]
    if other:
        # la déclaration porte sur un autre compte que la série comparée
        profile.pop("external_consumers", None)
        profiles.append({"name": "compte-b", "type": "api_key_env", "key_env": "OTHER_KEY",
                         "external_consumers": list(external or ())})
    return SimpleNamespace(accounts={"deepseek": profiles})


def drift(rows, costs, cfg):
    def spent_between(lo, hi, *, harnesses):
        return sum(usd for ts, usd in costs if lo < ts <= hi)
    store = SimpleNamespace(operations=SimpleNamespace(balances=mock.Mock(return_value=rows)),
                            turn_costs=SimpleNamespace(spent_between=spent_between))
    with mock.patch("ameesh.storage.of", return_value=store):
        return exploitation._budget_drift(object(), NOW, paid=("deepseek",), cfg=cfg)


class ExternalConsumerTest(unittest.TestCase):

    def test_sous_compte_nomme_le_consommateur_declare(self):
        rows, costs = diffuse_scenario()
        [alert] = drift(rows, costs, config())
        self.assertEqual(alert["external_consumers"], ["autre-mesh"])
        self.assertIn("shared key: declared external consumer(s) autre-mesh",
                      alert["detail"])
        self.assertIn("dedicated key per mesh", alert["detail"])
        self.assertNotIn("check the price list", alert["detail"])
        self.assertTrue(alert["off_ledger_hours"])

    def test_rafale_garde_les_heures(self):
        rows, costs = scenario(0.25, 0.25, {3 * H + STEP: 10.0, 17 * H + STEP: 8.0})
        [alert] = drift(rows, costs, config())
        self.assertIn("autre-mesh", alert["detail"])
        self.assertEqual(alert["off_ledger_hours"][0]["start_ts"], START + 3 * H)

    def test_sans_declaration_inchange(self):
        rows, costs = diffuse_scenario()
        [alert] = drift(rows, costs, config(external=None))
        self.assertNotIn("external_consumers", alert)
        self.assertIn("possible spend outside the ledger", alert["detail"])

    def test_declaration_sur_un_autre_compte_n_explique_rien(self):
        # revue cx2 (B, 28/12) : la série comparée est celle de compte-a ;
        # une déclaration sur compte-b ne rend pas son écart attendu
        rows, costs = diffuse_scenario()
        [alert] = drift(rows, costs, config(other=True))
        self.assertNotIn("external_consumers", alert)
        self.assertIn("possible spend outside the ledger", alert["detail"])

    def test_serie_sans_compte_n_est_pas_rattachee(self):
        # relevés sans nom et aucune adoption : la série n'est le compte de
        # personne, la déclaration ne s'y applique pas
        rows, costs = diffuse_scenario()
        [alert] = drift(rows, costs, config(adopt=False))
        self.assertNotIn("external_consumers", alert)

    def test_serie_nommee_du_compte_declare(self):
        rows, costs = diffuse_scenario()
        rows = [dict(r, account="compte-a") for r in rows]
        [alert] = drift(rows, costs, config(adopt=False))
        self.assertEqual(alert["external_consumers"], ["autre-mesh"])

    def test_surcompte_reste_le_bareme(self):
        rows, costs = scenario(0.25, 0.25)
        costs.append((START + 3 * H + 100, 30.0))
        [alert] = drift(rows, costs, config())
        self.assertNotIn("external_consumers", alert)
        self.assertTrue(alert["detail"].endswith("check the price list"))

    def test_declaration_invalide_refusee(self):
        for bad in ("autre", ["a", "a"], [""], [3], ["x;rm"]):
            raw = {"deepseek": [{"name": "c", "type": "api_key_env", "key_env": "K",
                                 "external_consumers": bad}]}
            with self.assertRaises(accounts.AccountError, msg=repr(bad)):
                accounts.parse(raw)
        raw = {"deepseek": [{"name": "c", "type": "config_dir",
                             "external_consumers": ["x"]}]}
        with self.assertRaises(accounts.AccountError):
            accounts.parse(raw)

    def test_declaration_lue(self):
        [profile] = accounts.parse(config(["m-1", "m 2"]).accounts)["deepseek"]
        self.assertEqual(profile.external_consumers, ("m-1", "m 2"))


if __name__ == "__main__":
    unittest.main()
