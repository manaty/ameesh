# SPDX-License-Identifier: AGPL-3.0-only
"""#10832 : la pause pace et `plan_underused` lisent le même chiffre et la
même règle (régression de #4021/#5408).

Incident du 16/12 : `contoso-dev-1` et `contoso-docs-1` retenus pour « pace »
sur `claude/primary` à 13 % utilisés pour 13 % écoulés, puis `plan_underused`
levé sur le même compte avec `contoso-dev-1` compté parmi les agents oisifs.

Témoins :
* plancher de sous-utilisation (`underused_loss`) : le plafond effectif de la
  pause (`accounts.effective_limits`) est celui annoncé par l'alerte et le
  crible des relevés de débit — un relevé sous ce plafond nourrit le débit ;
* les drapeaux d'overage du dernier relevé ne sont plus perdus à
  l'agrégation (`latest_account_gauges`) ;
* un agent dont le prochain tour est tenu par le rythme n'est pas compté
  comme capacité oisive, et l'alerte se tait quand tous les agents du harnais
  sont tenus.
"""
from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
import unittest
from unittest import mock

from ameesh import accounts, cost, sous_utilisation
from ameesh.config import Config

NOW = 1_800_000_000.0
HOUR = 3600.0
DAY = 24 * HOUR
WEEK = 7 * DAY


class _Book:
    """Jauges fournies, sans base ni écriture."""

    db = None

    def __init__(self, gauges):
        self._gauges = list(gauges)

    def codex_gauges(self, sessions=None, *, plan=None, account=None):
        return cost.Gauges(self._gauges, cost.Overage())

    def record_gauges(self, gauges, account=None):
        return 0


class PaceUnderusedSameRuleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-10832-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "primaire")
        os.makedirs(self.home, mode=0o700)
        self.cfg = Config(state_dir=self.tmp, accounts={
            "claude": [{"name": "primaire", "path": self.home,
                        "check_credentials": False}]})
        self.parsed = accounts.parse(self.cfg.accounts)["claude"]

    def profile(self, *, underused_loss=None):
        return dataclasses.replace(self.parsed[0], underused_loss=underused_loss)

    def gauge(self, used=0.35, elapsed=0.30):
        return cost.Gauge("claude", "seven_day", used,
                          NOW + (1.0 - elapsed) * WEEK, WEEK)

    def reading(self, gauge, used, hours_ago):
        stamp = NOW - hours_ago * HOUR
        return {"harness": gauge.harness, "key": gauge.key, "account": "primaire",
                "used": used, "resets_at_ts": gauge.resets_at,
                "window_s": gauge.window_s,
                "observed_ts": stamp, "produced_ts": stamp}

    def alerts(self, gauge, *, profile, history=(), listing=(), budget_held=None,
               cfg=None):
        ops = mock.Mock()
        ops.gauge_history.return_value = list(history)
        patch_budget = (mock.patch.object(sous_utilisation, "_budget_held",
                                         return_value=budget_held)
                        if budget_held is not None else
                        mock.patch.object(sous_utilisation, "_budget_held",
                                          return_value={}))
        with mock.patch.object(sous_utilisation, "latest_account_gauges",
                               return_value={("claude", "primaire"): [(gauge, NOW)]}), \
                mock.patch.object(sous_utilisation, "_declared_profiles",
                                  return_value={"claude": [profile]}), \
                mock.patch.object(sous_utilisation.storage, "of") as storage_of, \
                patch_budget:
            storage_of.return_value.operations = ops
            return sous_utilisation.plan_underused(
                None, list(listing), NOW, cfg=(cfg or self.cfg))

    def test_underused_floor_is_the_same_cap_for_pause_and_alert(self):
        gauge = self.gauge(used=0.35, elapsed=0.30)
        profile = self.profile(underused_loss=0.5)
        # Plafond effectif de la pause : plancher 50 % − réserve 10 % = 40 %.
        effective = accounts.effective_limits(
            profile, cost.Gauges([gauge]), NOW, reserve=True)[gauge.key][0]
        self.assertAlmostEqual(effective, 0.40, places=6)
        ev = accounts.evaluate(_Book([gauge]), profile, [profile], NOW,
                               record=False, reserve=True,
                               _gauges=cost.Gauges([gauge]))
        self.assertTrue(ev.ok, ev.reason)
        self.assertAlmostEqual(ev.limits[gauge.key][0], effective, places=6)
        # Relevés plats sur 6 h à 35 %, sous le plafond effectif (40 %) mais
        # au-dessus du plafond nominal (30 %) : ils sont libres et donnent un
        # débit récent nul -> 65 % de perte projetée, alerte.
        history = [self.reading(gauge, 0.35, 6), self.reading(gauge, 0.35, 0)]
        [alert] = self.alerts(gauge, profile=profile, history=history)
        self.assertEqual((alert["gauge"], alert["reason"]),
                         ("seven_day", "sous_rythme"))
        self.assertAlmostEqual(alert["pace_cap"], effective, places=4)
        self.assertEqual(alert["rate_source"], "recent")
        self.assertAlmostEqual(alert["lost_at_pace"], 0.65, places=4)

    def test_without_the_floor_the_nominal_cap_still_closes_capacity(self):
        # Contre-épreuve : sans `underused_loss`, le plafond effectif vaut le
        # plafond nominal (30 %) : la jauge à 35 % est au-dessus, aucune
        # capacité n'est promise et l'alerte se tait.
        gauge = self.gauge(used=0.35, elapsed=0.30)
        profile = self.profile(underused_loss=None)
        self.assertAlmostEqual(
            accounts.effective_limits(profile, cost.Gauges([gauge]), NOW,
                                      reserve=True)[gauge.key][0],
            0.30, places=6)
        self.assertEqual(self.alerts(gauge, profile=profile, history=[]), [])

    def test_at_the_effective_cap_both_readings_agree(self):
        gauge = self.gauge(used=0.40, elapsed=0.30)
        profile = self.profile(underused_loss=0.5)
        ev = accounts.evaluate(_Book([gauge]), profile, [profile], NOW,
                               record=False, reserve=True,
                               _gauges=cost.Gauges([gauge]))
        self.assertFalse(ev.ok)
        self.assertAlmostEqual(ev.limits[gauge.key][0], 0.40, places=6)
        self.assertEqual(self.alerts(gauge, profile=profile), [])

    def test_latest_account_gauges_keep_overage_flags(self):
        rows = [{
            "harness": "codex", "key": "codex-300min", "account": "secondaire",
            "used": 0.04, "resets_at_ts": NOW + HOUR / 2, "window_s": 5 * HOUR,
            "observed_ts": NOW, "produced_ts": NOW,
            "overage_capable": True, "overage_in_use": False,
        }, {
            "harness": "codex", "key": "codex-10080min", "account": "secondaire",
            "used": 0.65, "resets_at_ts": NOW + 2 * DAY, "window_s": WEEK,
            "observed_ts": NOW, "produced_ts": NOW,
            "overage_capable": True, "overage_in_use": False,
        }]
        ops = mock.Mock()
        ops.latest_gauges.return_value = rows
        with mock.patch.object(sous_utilisation.storage, "of") as storage_of:
            storage_of.return_value.operations = ops
            got = sous_utilisation.latest_account_gauges(None, NOW)
        bucket = got[("codex", "secondaire")]
        self.assertIsNotNone(bucket.overage)
        self.assertTrue(bucket.overage.capable)
        self.assertFalse(bucket.overage.in_use)

    def test_overage_cap_from_the_latest_reading_mutes_without_book_read(self):
        rows = [{
            "harness": "codex", "key": "codex-300min", "account": "secondaire",
            "used": 0.04, "resets_at_ts": NOW + HOUR / 2, "window_s": 5 * HOUR,
            "observed_ts": NOW, "produced_ts": NOW,
            "overage_capable": True, "overage_in_use": False,
        }, {
            "harness": "codex", "key": "codex-10080min", "account": "secondaire",
            "used": 0.65, "resets_at_ts": NOW + 2 * DAY, "window_s": WEEK,
            "observed_ts": NOW, "produced_ts": NOW,
            "overage_capable": True, "overage_in_use": False,
        }]
        cfg = Config(state_dir="/unused/state", accounts={"codex": [{
            "name": "secondaire", "path": "/unused/secondaire",
            "overage": "auto", "overage_cap": 0.60}]})
        ops = mock.Mock()
        ops.latest_gauges.return_value = rows
        ops.gauge_history.return_value = []
        with mock.patch.object(sous_utilisation.storage, "of") as storage_of, \
                mock.patch.object(sous_utilisation.cost_mod, "CostBook",
                                  side_effect=AssertionError("journal relu")):
            storage_of.return_value.operations = ops
            self.assertEqual(
                sous_utilisation.plan_underused(None, [], NOW, cfg=cfg), [])

    def test_overage_unknown_falls_back_to_the_book(self):
        # Contre-épreuve : sans drapeaux dans le relevé, le journal du compte
        # est relu (comportement historique).
        rows = [{
            "harness": "codex", "key": "codex-300min", "account": "secondaire",
            "used": 0.04, "resets_at_ts": NOW + HOUR / 2, "window_s": 5 * HOUR,
            "observed_ts": NOW, "produced_ts": NOW,
        }, {
            "harness": "codex", "key": "codex-10080min", "account": "secondaire",
            "used": 0.65, "resets_at_ts": NOW + 2 * DAY, "window_s": WEEK,
            "observed_ts": NOW, "produced_ts": NOW,
        }]
        gauges = [sous_utilisation._gauge(row) for row in rows]
        cfg = Config(state_dir="/unused/state", accounts={"codex": [{
            "name": "secondaire", "path": "/unused/secondaire",
            "overage": "auto", "overage_cap": 0.60}]})
        ops = mock.Mock()
        ops.latest_gauges.return_value = rows
        ops.gauge_history.return_value = []
        book = mock.Mock()
        book.codex_gauges.return_value = cost.Gauges(gauges, cost.Overage())
        with mock.patch.object(sous_utilisation.storage, "of") as storage_of, \
                mock.patch.object(sous_utilisation.cost_mod, "CostBook",
                                  return_value=book):
            storage_of.return_value.operations = ops
            out = sous_utilisation.plan_underused(None, [], NOW, cfg=cfg)
        book.codex_gauges.assert_called_once()
        self.assertEqual([a["gauge"] for a in out], ["codex-300min"])

    def agent(self, name, *, status="idle"):
        return {"name": name, "harness": "claude", "mode": "execute",
                "status": status, "lease_live": True,
                "lease_owner": "runner@h", "host": "h",
                "responsible": "human:proprio"}

    def alert_with_agents(self, listing, budget_held):
        gauge = cost.Gauge("claude", "seven_day", 0.30,
                           NOW + 2 * DAY, WEEK)
        return self.alerts(gauge, profile=self.profile(), listing=listing,
                           budget_held=budget_held)

    def test_a_pace_held_agent_is_not_idle_capacity(self):
        listing = [self.agent("contoso-dev-1"), self.agent("contoso-dev-2",
                                                         status="running")]
        [alert] = self.alert_with_agents(listing, {"contoso-dev-1": "pace"})
        self.assertEqual(alert["idle_agents"], [])
        self.assertNotIn("idle claude agents", alert["detail"])
        # Contre-épreuve : sans tenue, le même agent est nommé.
        [alert] = self.alert_with_agents(listing, {})
        self.assertEqual(alert["idle_agents"], ["contoso-dev-1"])

    def test_the_alert_is_muted_when_every_agent_is_held(self):
        listing = [self.agent("contoso-dev-1"), self.agent("contoso-docs-1")]
        held = {"contoso-dev-1": "pace", "contoso-docs-1": "pace"}
        self.assertEqual(self.alert_with_agents(listing, held), [])

    def test_one_live_agent_keeps_the_alert(self):
        listing = [self.agent("contoso-dev-1"), self.agent("contoso-dev-2",
                                                         status="running")]
        [alert] = self.alert_with_agents(listing, {"contoso-dev-1": "pace"})
        self.assertEqual(alert["gauge"], "seven_day")


if __name__ == "__main__":       # pragma: no cover
    unittest.main()
