# SPDX-License-Identifier: AGPL-3.0-only
"""#11787 (§11 bis) : un paquet ne part que sur attente nommée.

Cas du lot : lot prêt sans attente → aucun paquet ; incident → paquet
immédiat ; Project daté à J+1 avec un lot lié prêt → départ avant J − lead ;
24 h dépassées → départ, motif max-wait ; manifeste avec motif.
"""
from __future__ import annotations

import unittest
from zoneinfo import ZoneInfo

from ameesh import mechanics, packet_departure as pd
from tests.test_3845_paquet_horaire import Base, NOW, carrier, ph
from tests.test_4304_paquet_poussee_precoce import paquet_auto

H = 3600.0
ZONE = ZoneInfo("Europe/Paris")
RULES = mechanics.PacketDeparture(
    mode="named-wait",
    reasons=("incident", "project-delivery", "human-request", "prod-request", "max-wait"))


def lot(n=3801, **kw):
    kw.setdefault("ready_ts", NOW - H)
    return pd.ReadyLot(lot=n, **kw)


def facts(*lots, **kw):
    return pd.Facts(ready=tuple(lots), project="ameesh", **kw)


class DecideTest(unittest.TestCase):
    def test_lot_pret_sans_attente_aucun_paquet(self):
        decision = pd.decide(RULES, facts(lot()), now=NOW)
        self.assertFalse(decision.departs)
        self.assertIn("aucune attente nommée", decision.held)

    def test_incident_paquet_immediat(self):
        for case in ({"target_red": "ci-full run 9"}, {"incident": "lot 12 : incident"}):
            with self.subTest(case=case):
                decision = pd.decide(RULES, facts(lot(ready_ts=NOW), **case), now=NOW)
                self.assertEqual(decision.reasons[0].kind, "incident")
                self.assertIsNone(decision.reasons[0].due_ts)
        p1 = pd.decide(RULES, facts(lot(priority=1, ready_ts=NOW)), now=NOW)
        self.assertEqual(p1.reasons[0].who, "lot 3801 (P1 ouvert)")
        # B1 ameesh-cx2 : un P1 ouvert non prêt fait partir le P2 prêt
        other = pd.decide(RULES, facts(lot(ready_ts=NOW), open_p1=(3900,)), now=NOW)
        self.assertEqual(other.reasons[0].who, "lot 3900 (P1 ouvert)")

    def test_project_date_a_j_plus_1_depart_avant_j_moins_lead(self):
        due = NOW + 24 * H
        linked = lot(projects=(pd.ProjectDate("field-capture", "m1", due),))
        # B1 mty-amh-qa-01 : ni 28 h ni 5 h avant, seulement à J − lead (4 h)
        for early in (28 * H, 5 * H):
            with self.subTest(early=early):
                self.assertFalse(pd.decide(RULES, facts(linked), now=due - early).departs)
        decision = pd.decide(RULES, facts(linked), now=due - 4 * H)
        self.assertEqual(decision.reasons[0].kind, "project-delivery")
        self.assertEqual(decision.reasons[0].due_ts, due - 4 * H)
        self.assertIn("Project field-capture", pd.describe(decision, ZONE))
        # en retard : le départ tient toujours
        self.assertTrue(pd.decide(RULES, facts(linked), now=due + H).departs)

    def test_prevision_sans_date_laisse_lire_la_cible(self):
        from unittest import mock
        target = {"precision": "day", "value": "2027-01-03"}
        status = {"delivery_milestone": "m1", "milestones": [
            {"id": "m1", "initial_target": target, "forecast": {"precision": "unknown"},
             "actual": None}]}
        with mock.patch("ameesh.storage.postgres.roadmap_project_links.work_rows",
                        return_value=[{"project_id": "p", "lot_id": 3801, "milestone": None},
                                      {"project_id": "q", "lot_id": 3807, "milestone": None}]), \
                mock.patch("ameesh.roadmap_project_lifecycle.read",
                           side_effect=lambda db, ident: status if ident == "p"
                           else {"milestones": []}):
            dates, linked = pd.project_links(None, [3801, 3807], ZONE)
        self.assertEqual(dates[3801][0].due_ts, pd.period_start(target, ZONE))
        self.assertNotIn(3807, dates)
        self.assertEqual(linked, {3801, 3807})

    def test_24_h_depassees_depart_max_wait(self):
        decision = pd.decide(RULES, facts(lot(), lot(3807, ready_ts=NOW - 25 * H)), now=NOW)
        self.assertEqual([r.kind for r in decision.reasons], ["max-wait"])
        self.assertIn("lot 3807, prêt depuis 25 h", pd.describe(decision))

    def test_demande_humaine(self):
        decision = pd.decide(RULES, facts(lot(human="human:alice")), now=NOW)
        self.assertEqual(decision.reasons[0].kind, "human-request")
        self.assertEqual(pd.human_of({"source": "demande owner 02/01/2027 (#276812)"}), "owner")
        self.assertEqual(pd.human_of({"source": "x", "events": [
            {"note": "decision #12 answered by human:bob (signed): option a"}]}), "human:bob")
        self.assertEqual(pd.human_of({"source": "panne observée"}), "")

    def test_demande_de_prod_seulement_pour_un_lot_lie_a_un_project(self):
        soon = NOW + 2 * H
        self.assertFalse(pd.decide(RULES, facts(lot(), prod_request_ts=soon), now=NOW).departs)
        linked = lot(projects=(pd.ProjectDate("p", "m", NOW + 900 * H),))
        decision = pd.decide(RULES, facts(linked, prod_request_ts=soon), now=NOW)
        self.assertEqual(decision.reasons[0].kind, "prod-request")
        # B2 mty-amh-qa-01 : lié à un Project sans date acceptée
        undated = pd.decide(RULES, facts(lot(linked=True), prod_request_ts=soon), now=NOW)
        self.assertEqual(undated.reasons[0].kind, "prod-request")

    def test_raison_non_declaree_ne_fait_pas_partir(self):
        rules = mechanics.PacketDeparture(mode="named-wait", reasons=("max-wait",))
        self.assertFalse(pd.decide(rules, facts(lot(priority=1)), now=NOW).departs)

    def test_motif_sans_numero_de_lot_a_diese(self):
        decision = pd.decide(RULES, facts(lot(priority=1), target_red="ci run #1"), now=NOW)
        self.assertNotIn("#", pd.describe(decision))

    def test_dates_acceptees(self):
        self.assertEqual(pd.period_start({"precision": "day", "value": "2027-01-03"}, ZONE),
                         1798930800.0)
        self.assertIsNone(pd.period_start({"precision": "unknown"}, ZONE))


class CanonTest(unittest.TestCase):
    def test_bloc_lu_alias_et_refus(self):
        value = {"mode": "named-wait", "max_wait_hours": 24, "project_lead_hours": 4,
                 "reasons": ["incident", "project-delivery", "human-request",
                             "prod-request", "max-wait"]}
        self.assertEqual(mechanics._departure(value, "x"), RULES)
        for bad in ({**value, "mode": "cadence"}, {**value, "reasons": ["soon"]},
                    {**value, "reasons": ["max-wait", "max-wait"]},
                    {**value, "reasons": []}, {**value, "max_wait_hours": 0},
                    {**value, "extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(mechanics.MechanicsError):
                mechanics._departure(bad, "x")

    def test_departure_refuse_dans_un_projet(self):
        with self.assertRaises(mechanics.MechanicsError):
            mechanics._packets({"cutoffs": ["00:00"], "departure": {}}, "p", departure=False)


class ComposeGateTest(Base):
    def test_sans_bloc_depart_inchange(self):
        self.shell.items[4000] = carrier()
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertNotIn("--departure", auto)

    def test_retenu_sans_attente(self):
        self.ctx.departure = RULES
        self.ctx.departure_facts = lambda ready, red: facts(*(lot(n) for n in ready))
        self.assertIn("paquet retenu (packets.departure)", ph.tick(self.ctx))
        self.assertEqual(self.shell.ran("work", "add"), [])

    def test_depart_motif_au_porteur_et_au_manifeste(self):
        self.shell.items[4000] = carrier()
        self.ctx.departure = RULES
        self.ctx.departure_facts = lambda ready, red: facts(
            *(lot(n, ready_ts=NOW - 30 * H) for n in ready))
        self.assertIn("ci-full demandée", ph.tick(self.ctx))
        add = self.shell.ran("work", "add")[0]
        self.assertIn("Départ (§11 bis) : max-wait", add[add.index("--body") + 1])
        notes = [n["note"] for n in self.shell.items[4000]["events"]]
        self.assertTrue(any(n.startswith(pd.NOTE_PREFIX + "max-wait") for n in notes))
        auto = [c for c in self.shell.calls if "paquet-auto.py" in " ".join(c)][0]
        self.assertTrue(auto[auto.index("--departure") + 1].startswith("max-wait"))

    def test_faits_illisibles_ne_retiennent_rien(self):
        self.shell.items[4000] = carrier()
        self.ctx.departure = RULES

        def broken(ready, red):
            raise RuntimeError("base absente")
        self.ctx.departure_facts = broken
        self.assertIn("ci-full demandée", ph.tick(self.ctx))


class ManifestTest(unittest.TestCase):
    def test_manifeste_avec_motif(self):
        sha = "a" * 40
        text = paquet_auto.build_manifest(
            name="h-20270102-05", target="main", base_sha=sha, carrier=4000,
            composition=paquet_auto.Composition(
                units=[paquet_auto.Unit(3801, sha, "b" * 40)], discarded=[], head=sha),
            table="", tests=None, freeze_seconds=1.0,
            departure="max-wait : lot 3801, prêt depuis 25 h, pour immédiat")
        self.assertIn("## Motif de départ", text)
        self.assertIn("- max-wait : lot 3801", text)


if __name__ == "__main__":
    unittest.main()
