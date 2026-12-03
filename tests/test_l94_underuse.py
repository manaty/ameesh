# SPDX-License-Identifier: AGPL-3.0-only
"""L94 : la sous-utilisation alerte autant que la surcharge — `plan_underused`,
`idle_capacity`, `orchestrator_held`, `host_underused`, leur envoi par
`ameesh notify` et leurs seuils réglables."""
from __future__ import annotations

import dataclasses
import time
import types
import unittest
from unittest import mock

from ameesh import (debit, exploitation, mail, notify, plan, registry, roadmap, storage,
                    sous_utilisation, work, work_dependencies)

from .support import PgTestCase

HEURE = 3600.0
JOUR = 86400.0


def _seuils(**kw):
    """Seuils d'`alerts()` : les défauts, les autres alertes neutralisées."""
    args = exploitation.build_parser().parse_args(["alerts"])
    out = exploitation.thresholds(args)
    out.update(kw)
    return out


def _types(alertes, *types):
    return [a for a in alertes if a["type"] in types]


class _Base(PgTestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE quota_gauge_readings, host_resources, turn_costs, "
                        "provider_balances RESTART IDENTITY")
        self.now = time.time()

    # -- jauges --------------------------------------------------------------
    def jauge(self, harness, key, used, resets_in, window_s, account=None):
        storage.of(self.db).operations.record_gauges([{
            "harness": harness, "key": key, "used": used,
            "resets_at": self.now + resets_in, "window_s": window_s, "account": account}])

    # -- agents --------------------------------------------------------------
    def agent(self, name, harness="claude", *, status="idle", owner=None, since_s=2 * HEURE,
              host=None, responsible="human:proprio"):
        registry.upsert(self.db, name, harness=harness, host=host or self.cfg.host)
        self.db.execute(
            "UPDATE agent_registry SET status = %s, lease_owner = %s,"
            " lease_expires_at = CASE WHEN %s THEN now() + interval '1 hour' END,"
            " responsible = %s WHERE name = %s",
            (status, owner if owner is not None else "runner-%s@h" % name,
             owner != "", responsible, name))
        self.db.execute("UPDATE agent_registry SET status_since = now() - make_interval("
                        "secs => %s), last_turn_at = now() - make_interval(secs => %s)"
                        " WHERE name = %s", (since_s, since_s, name))

    def listing(self):
        return storage.of(self.db).operations.listing()


class PlanUnderusedTest(_Base):
    def alertes(self, **kw):
        return _types(exploitation.alerts(self.cfg, self.db, now=self.now, **_seuils(**kw)),
                      "plan_underused")

    def test_sous_rythme_sur_sept_jours(self):
        # 3 jours écoulés sur 7 : rythme permis 53 %, moins les 10 points de
        # réserve des non-critiques = 43 % ; 10 % utilisés → écart 33
        self.jauge("codex", "codex-10080min", 0.10, 4 * JOUR, 7 * JOUR, account="primaire")
        self.jauge("codex", "codex-10080min", 0.45, 4 * JOUR, 7 * JOUR, account="secondaire")
        out = self.alertes()
        self.assertEqual([(a["account"], a["reason"]) for a in out],
                         [("primaire", "sous_rythme")])
        alerte = out[0]
        self.assertEqual((alerte["harness"], alerte["gauge"], alerte["value"]),
                         ("codex", "codex-10080min", 90))
        self.assertAlmostEqual(alerte["lost"], 0.9)
        self.assertAlmostEqual(alerte["pace_cap"], 3 / 7, places=2)
        # la projection au rythme actuel : 10 % en 3/7 → 23 % à l'échéance
        self.assertAlmostEqual(alerte["lost_at_pace"], 1 - 0.1 * 7 / 3, places=2)
        self.assertIn("estimated loss", alerte["detail"])
        self.assertIn("projected loss 77 %", alerte["detail"])
        # `since` : le début de la fenêtre — stable tant qu'elle dure
        self.assertAlmostEqual(alerte["since"], self.now + 4 * JOUR - 7 * JOUR, places=0)
        # seuil réglable, et 0 désactive
        self.assertEqual(self.alertes(plan_pace_gap_pct=80), [])
        self.assertEqual(self.alertes(plan_pace_gap_pct=0), [])

    def test_le_multiplicateur_ne_change_pas_la_projection_reelle(self):
        # #2757 : la capacité permise ne prédit pas le débit réel.
        self.jauge("codex", "codex-10080min", 0.45, 4 * JOUR, 7 * JOUR, account="primaire")
        self.assertEqual(self.alertes(), [])
        cfg = dataclasses.replace(self.cfg, accounts={"codex": [
            {"name": "primaire", "pace_multiplier": 2.0}, {"name": "secondaire"}]})
        out = _types(exploitation.alerts(cfg, self.db, now=self.now, **_seuils()),
                     "plan_underused")
        self.assertEqual(out, [])

    def test_debut_de_fenetre_et_fenetre_courte_hors_rythme(self):
        # 10 % écoulés seulement : l'écart ne dit encore rien
        self.jauge("claude", "seven_day", 0.0, 6.3 * JOUR, 7 * JOUR, account="primaire")
        # fenêtre de 5 h : jamais jugée au rythme, seulement en fin de fenêtre
        self.jauge("claude", "five_hour", 0.05, 3 * HEURE, 5 * HEURE, account="primaire")
        self.assertEqual(self.alertes(), [])

    def test_fin_de_fenetre(self):
        self.jauge("claude", "five_hour", 0.10, 30 * 60, 5 * HEURE, account="primaire")
        # 5/7 écoulés : la réserve des non-critiques plafonne le rythme à 71 %.
        # 60 % laissent la fenêtre de 5 h utilisable sans alerte de sous-rythme
        # (écart 11 points, sous le seuil de 25) ; 70 % la bloqueraient.
        self.jauge("claude", "seven_day", 0.60, 2 * JOUR, 7 * JOUR, account="primaire")
        out = self.alertes()
        self.assertEqual([(a["gauge"], a["reason"]) for a in out],
                         [("five_hour", "fin_de_fenetre")])
        self.assertIn("resets in 30 min", out[0]["detail"])
        self.assertEqual(out[0]["value"], 90)
        # au-dessus du seuil d'utilisation, ou réglage plus court : rien
        self.assertEqual(self.alertes(plan_used_pct=10), [])
        self.assertEqual(self.alertes(plan_tail_s=600), [])

    def test_fenetre_bloquee_par_une_autre_au_seuil(self):
        # la fenêtre de 7 jours est au seuil : la capacité de 5 h n'est pas
        # utilisable, rien n'est perdu par négligence
        self.jauge("claude", "five_hour", 0.10, 30 * 60, 5 * HEURE, account="primaire")
        self.jauge("claude", "seven_day", 0.95, 2 * JOUR, 7 * JOUR, account="primaire")
        self.assertEqual(self.alertes(), [])

    def test_seau_de_modele_au_seuil_ne_bloque_pas_la_fenetre_generale(self):
        """#1789/N6 : un seau propre à un modèle (#1580, clé `seven_day@fable`)
        au seuil ne rend pas la capacité **générale** du compte inutilisable —
        l'alerte de fin de fenêtre de la fenêtre de 5 h reste due."""
        self.jauge("claude", "five_hour", 0.10, 30 * 60, 5 * HEURE, account="primaire")
        self.jauge("claude", "seven_day@fable", 0.95, 2 * JOUR, 7 * JOUR,
                   account="primaire")
        out = self.alertes()
        self.assertEqual([(a["gauge"], a["reason"]) for a in out],
                         [("five_hour", "fin_de_fenetre")])

    def test_releve_echu_et_releves_sans_compte(self):
        # fenêtre échue : la suivante ne court qu'au premier usage
        self.jauge("codex", "codex-300min", 0.0, -60, 5 * HEURE, account="secondaire")
        # relevé sans compte d'un harnais qui a des comptes : c'est le défaut,
        # déjà compté
        self.jauge("codex", "codex-10080min", 0.20, 4 * JOUR, 7 * JOUR)
        self.jauge("codex", "codex-10080min", 0.10, 4 * JOUR, 7 * JOUR, account="primaire")
        self.assertEqual([a["account"] for a in self.alertes()], ["primaire"])

    def test_sans_comptes_et_contexte(self):
        self.jauge("claude", "seven_day", 0.10, 3 * JOUR, 7 * JOUR)
        self.agent("claude1")
        self.agent("deepseek1", "deepseek", status="running")
        self.db.execute("INSERT INTO turn_costs (agent, harness, model, usd) "
                        "VALUES ('deepseek1', 'deepseek', 'deepseek-pro', 12.5)")
        out = self.alertes()
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0]["account"])
        self.assertEqual(out[0]["idle_agents"], ["claude1"])
        self.assertEqual(out[0]["responsible"], "human:proprio")
        self.assertIn("idle claude agents: claude1", out[0]["detail"])
        # #325: without a balance reading, the figure is ameesh's estimate
        self.assertIn("about $12.50 estimated per token over 24 h (no usable balance reading)",
                      out[0]["detail"])
        self.assertNotIn("paid per token", out[0]["detail"])
        self.assertEqual(exploitation._format_alert(out[0])[:33],
                         "[plan_underused] claude/default: ")

    def test_paid_spend_comes_from_balances(self):
        # #325: the money paid is the fall of the provider's balance (4.00
        # here), not the ledger's estimate (12.50)
        self.jauge("claude", "seven_day", 0.10, 3 * JOUR, 7 * JOUR)
        self.agent("claude1")
        self.agent("deepseek1", "deepseek", status="running")
        self.db.execute("INSERT INTO turn_costs (agent, harness, model, usd) "
                        "VALUES ('deepseek1', 'deepseek', 'deepseek-pro', 12.5)")
        self.db.execute("INSERT INTO provider_balances (provider, currency, total, observed_at) "
                        "VALUES ('deepseek', 'USD', 50.0, now() - interval '3 hours'), "
                        "('deepseek', 'USD', 46.0, now() - interval '1 hour')")
        [alerte] = self.alertes()
        self.assertIn("$4.00 paid per token over 24 h (provider balances)", alerte["detail"])
        self.assertNotIn("12.50", alerte["detail"])

    def test_estimate_stays_when_balances_fail(self):
        # #325: unreadable balances leave the labelled estimate, not nothing
        self.jauge("claude", "seven_day", 0.10, 3 * JOUR, 7 * JOUR)
        self.agent("claude1")
        self.agent("deepseek1", "deepseek", status="running")
        self.db.execute("INSERT INTO turn_costs (agent, harness, model, usd) "
                        "VALUES ('deepseek1', 'deepseek', 'deepseek-pro', 12.5)")
        with mock.patch("ameesh.balance.compare", side_effect=RuntimeError("unreadable")):
            [alerte] = self.alertes()
        self.assertIn("about $12.50 estimated per token over 24 h", alerte["detail"])

    def test_cle_de_dedoublonnage_par_compte(self):
        self.jauge("codex", "codex-10080min", 0.10, 4 * JOUR, 7 * JOUR, account="primaire")
        self.jauge("codex", "codex-10080min", 0.10, 4 * JOUR, 7 * JOUR, account="secondaire")
        out = self.alertes()
        self.assertEqual(len({exploitation.alert_key(a) for a in out}), 2)
        # les clés des autres alertes ne changent pas (état de notify)
        autre = {"type": "host_pressure", "agent": None, "host": "h", "since": None}
        self.assertEqual(len(exploitation.alert_key(autre)), 6)


class IdleCapacityTest(_Base):
    def alertes(self, **kw):
        return _types(exploitation.alerts(self.cfg, self.db, now=self.now, **_seuils(**kw)),
                      "idle_capacity", "orchestrator_held")

    def test_lot_planifie_suit_l_horloge_de_l_alerte(self):
        from ameesh import plan
        self.agent("claude1")
        lot = work.add(self.db, title="lot planifie")
        libre = work.add(self.db, title="libre")
        jour = time.strftime("%Y-%m-%d", time.localtime(self.now + 3 * JOUR))
        self.db.execute("UPDATE work_items SET planned_start = %s WHERE id = %s",
                        (jour, lot["id"]))
        debut = plan.day_start_ts(jour)
        listing = self.listing()
        # L'horloge du passage franchit la date, celle du poste reste avant :
        # le lot est retenu par son début prévu (#1625), donc pas démarrable ;
        # #1608 : l'alerte le dit et nomme l'attente au lieu de se taire.
        with mock.patch("ameesh.planned_waits.time.time", return_value=debut - JOUR):
            avant = sous_utilisation.idle_capacity(
                self.db, listing, debut - JOUR, [], paid=("deepseek",))
            # #2337 B1 : le lot planifié n'est pas démarrable, mais `libre`
            # l'est — l'alerte se lève sur le seul lot à confier.
            self.assertEqual(sorted(avant[0]["lots"]), sorted([lot["id"], libre["id"]]))
            self.assertEqual(avant[0]["startable_lots"], [libre["id"]])
            self.assertEqual(avant[0]["blocked_lots"],
                             {str(lot["id"]): {"what": "scheduled", "start": jour}})
            out = sous_utilisation.idle_capacity(
                self.db, listing, debut, [], paid=("deepseek",))
        self.assertEqual(sorted(out[0]["startable_lots"]), sorted([lot["id"], libre["id"]]))
        self.assertEqual(out[0]["blocked_lots"], {})

    def test_lots_sans_assigne(self):
        self.agent("claude1")
        self.agent("codex2", "codex")
        self.agent("frais", since_s=60)                     # sans lot actionnable
        self.agent("arrete", status="stopped", owner="")    # pas réveillable
        self.assertEqual(self.alertes(), [])                # rien n'attend
        lot = work.add(self.db, title="à prendre")
        out = self.alertes()
        self.assertEqual(len(out), 1)
        alerte = out[0]
        # #1677 (b) : `frais` n'a aucun lot actionnable — le temps depuis son
        # dernier tour (1 min) ne l'écarte plus du repos.
        self.assertEqual((alerte["reason"], alerte["agents"], alerte["lots"]),
                         ("travail_en_attente", ["claude1", "codex2", "frais"],
                          [lot["id"]]))
        self.assertIn("Action: dispatch", alerte["detail"])
        self.assertEqual(alerte["responsible"], "human:proprio")
        # un agent avec un lot assigné ou du courrier n'est pas « au repos sans lot »
        work.assign(self.db, lot["id"], "claude1")
        self.assertEqual(self.alertes(), [])
        self.assertEqual(self.alertes(idle_capacity_s=0), [])

    def test_lots_tous_bloques_ne_levent_pas(self):
        """#2337 B1 : des lots sans assigné tous retenus par une dépendance ne
        sont pas du travail à confier ; sans lot démarrable, pas d'alerte (les
        bloqués restent le détail d'une alerte levée autrement)."""
        self.agent("claude1")
        self.agent("claude2", status="running", since_s=60)
        bloqueur = work.add(self.db, title="bloqueur")
        work.assign(self.db, bloqueur["id"], "claude2")
        for i in range(3):
            lot = work.add(self.db, title="bloqué %d" % i)
            work_dependencies.add(self.db, lot["id"], bloqueur["id"], actor="test")
        self.assertEqual(sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=()), [])

    def test_auditeur_au_repos_n_est_pas_une_capacite(self):
        """#5694 : l'auditeur est un rôle critique, hors du prédicat de
        réveillabilité du débit (`file_decoupage.wakeable`) ; l'alerte ne le
        compte pas, même quand un lot démarrable attend."""
        self.agent("auditeur")
        # #7661 : le rôle se lit sur la fiche, pas sur le nom de la persona.
        self.db.execute("UPDATE agent_registry SET roles = ARRAY['auditeur']"
                        " WHERE name = 'auditeur'")
        work.add(self.db, title="à prendre")
        self.assertEqual(self.alertes(), [])
        self.assertEqual(sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=()), [])

    def test_orchestrateur_du_canon_au_repos_n_est_pas_compte(self):
        """#5694 : le rôle critique se lit sur la fiche du canon, comme pour
        le débit ; l'alerte et le débit donnent le même compte."""
        self.agent("orchestrateur")
        self.agent("claude1")
        work.add(self.db, title="à prendre")
        canon = types.SimpleNamespace(
            agents=[types.SimpleNamespace(title="orchestrateur",
                                          roles=["orchestrateur"])])
        alerte = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=(), canons=[canon])[0]
        self.assertEqual(alerte["agents"], ["claude1"])
        cap = debit.capacity(agents=self.listing(), now=self.now,
                             window_s=6 * HEURE, repos_part=None, repos_s=None,
                             canons=[canon], configured=True)
        self.assertEqual(cap["mesh"]["idle"], 1)

    def test_lot_d_un_autre_projet_ne_leve_pas(self):
        """#2337 B4 : cinq agents Nexlink au repos ne sont pas une capacité
        pour un lot ameesh ; l'alerte ne se lève que sur un couple possible
        (projet du lot dans ceux d'un agent au repos)."""
        self.agent("claude1")
        self.db.execute("UPDATE agent_registry SET team = 'nexlink' WHERE name = 'claude1'")
        lot = work.add(self.db, title="lot ameesh", app="ameesh")
        self.assertEqual(sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=()), [])
        # contre-épreuve : un agent du projet du lot rend le couple possible
        self.agent("claude2")
        self.db.execute("UPDATE agent_registry SET team = 'ameesh' WHERE name = 'claude2'")
        alerte = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=())[0]
        self.assertEqual(alerte["startable_lots"], [lot["id"]])

    def test_cle_stable_quand_forfait_bascule(self):
        """#2337 B2 : `aggravating` bascule à chaque début/fin de tour d'un
        agent payé ; la raison ne change pas la clé — un seul courrier."""
        self.agent("claude1")
        self.agent("deepseek1", "deepseek", status="running", since_s=60)
        work.add(self.db, title="à prendre")
        avec = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=("deepseek",))[0]
        self.assertEqual(avec["reason"], "forfait_au_repos")
        envois = []

        class Faux:
            def send(self, channel, message):
                envois.append(message)

        ncfg = notify.parse_config({"default": ["desktop"]})
        notifier = notify.Notifier(self.cfg, ncfg, sender=Faux(), log=lambda t: None,
                                   clock=lambda: self.now)
        records = notifier.run_pass(self.db, thresholds=_seuils())
        self.assertEqual([(r["type"], r["event"]) for r in records
                          if r["type"] == "idle_capacity"],
                         [("idle_capacity", "raised")])
        # fin de tour de l'agent payé : `aggravating` devient faux ; la
        # situation des agents au repos, elle, n'a pas changé.
        self.db.execute("UPDATE agent_registry SET status = 'idle', status_since = now()"
                        " - interval '2 hours' WHERE name = 'deepseek1'")
        sans = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=("deepseek",))[0]
        self.assertEqual(sans["reason"], "travail_en_attente")
        self.assertEqual(notify.key_of(avec), notify.key_of(sans))
        records = notifier.run_pass(self.db, thresholds=_seuils())
        self.assertEqual([r for r in records if r["type"] == "idle_capacity"], [])

    def test_lot_bloque_n_est_pas_propose_au_dispatch(self):
        """#1608 : un lot sans assigné qui attend une dépendance n'est pas
        proposé ; le brief nomme le bloqueur et ne propose que le démarrable."""
        self.agent("claude1")
        self.agent("claude2")
        self.agent("orch")
        bloqueur = work.add(self.db, title="bloqueur")
        work.assign(self.db, bloqueur["id"], "claude2")      # hors des lots à confier
        attente = work.add(self.db, title="à prendre")
        work_dependencies.add(self.db, attente["id"], bloqueur["id"], actor="test")
        libre = work.add(self.db, title="libre")
        alerte = _types(self.alertes(), "idle_capacity")[0]
        self.assertEqual(sorted(alerte["lots"]), sorted([attente["id"], libre["id"]]))
        self.assertEqual(alerte["startable_lots"], [libre["id"]])
        self.assertEqual(alerte["blocked_lots"][str(attente["id"])],
                         {"what": "dependency", "lots": [bloqueur["id"]]})
        self.assertIn("#%d waits on #%d" % (attente["id"], bloqueur["id"]), alerte["detail"])
        self.assertIn("1 startable now: #%d" % libre["id"], alerte["detail"])

        briefs = sous_utilisation.orchestrator_briefs(
            {**alerte, "orchestrators": ["orch"]}, self.listing(),
            {attente["id"]: "à prendre", libre["id"]: "libre"})
        texte = briefs["orch"]
        self.assertIn('Open lots without an agent: #%d "libre"' % libre["id"], texte)
        self.assertNotIn('#%d "à prendre"' % attente["id"], texte)
        self.assertIn("Waiting for a prerequisite: #%d waits on #%d"
                      % (attente["id"], bloqueur["id"]), texte)
        self.assertIn("Give them work tied to a lot", texte)
        # #2337 B3 : le brief ne promet plus une durée de repos (le repos se
        # lit sur les lots actionnables depuis #1677).
        self.assertIn("without an actionable lot", texte)
        self.assertNotIn("for more than", texte)

    def test_aucun_lot_demarrable_le_dit(self):
        """#1608 : sans lot démarrable, le brief le dit et écarte le dispatch.
        #2337 B1 : l'alerte ne se lève plus pour un lot bloqué seul — ici le
        forfait au repos la lève, et le brief garde le texte sans dispatch."""
        self.agent("claude1")
        self.agent("claude2")
        self.agent("orch")
        self.agent("deepseek1", "deepseek", status="running", since_s=60)
        bloqueur = work.add(self.db, title="bloqueur")
        work.assign(self.db, bloqueur["id"], "claude2")
        attente = work.add(self.db, title="à prendre")
        work_dependencies.add(self.db, attente["id"], bloqueur["id"], actor="test")
        alerte = _types(self.alertes(), "idle_capacity")[0]
        self.assertEqual(alerte["lots"], [attente["id"]])
        self.assertEqual(alerte["startable_lots"], [])
        self.assertNotIn("ameesh work assign", alerte["detail"])
        briefs = sous_utilisation.orchestrator_briefs(
            {**alerte, "orchestrators": ["orch"]}, self.listing(),
            {attente["id"]: "à prendre"})
        texte = briefs["orch"]
        self.assertIn("No startable open lot without an agent: #%d waits on #%d"
                      % (attente["id"], bloqueur["id"]), texte)
        self.assertIn("Do not assign a lot that waits", texte)
        self.assertNotIn("Give them work tied to a lot", texte)

    def test_bloqueur_de_feuille_de_route_hors_liste_affichee(self):
        """La liste bornée des candidats ne borne pas la vérité des dépendances."""
        self.agent("claude1")
        self.agent("deepseek1", "deepseek", status="running", since_s=60)
        attente = work.add(self.db, title="à prendre")
        bloqueur = work.add(self.db, title="hors de la liste affichée")
        roadmap.add_commitment(self.db, "release", due="2999-01-01", lot=attente["id"],
                               depends_on=["#%d" % bloqueur["id"]])
        # #2337 B1 : le lot bloqué ne lève plus l'alerte à lui seul ; le forfait
        # au repos la lève, et le détail garde le bloqueur hors liste.
        alerte = sous_utilisation.idle_capacity(
            self.db, self.listing(), self.now, [], paid=("deepseek",),
            lots=[attente])[0]
        self.assertEqual(alerte["startable_lots"], [])
        self.assertEqual(alerte["blocked_lots"][str(attente["id"])]["lots"], [bloqueur["id"]])
        self.assertNotIn("ameesh work assign", alerte["detail"])

    def test_demarrage_planifie_suit_l_instant_evalue(self):
        self.agent("claude1")
        attente = work.add(self.db, title="planifié")
        storage.of(self.db).roadmap.plan_item(
            attente["id"], {"start": "2999-01-01"}, source="test", actor="test")
        debut = plan.day_start_ts("2999-01-01")
        with mock.patch("ameesh.planned_waits.time.time", return_value=debut - 1):
            alerte = sous_utilisation.idle_capacity(
                self.db, self.listing(), debut, [], lots=[attente])[0]
        self.assertEqual(alerte["startable_lots"], [attente["id"]])

    def test_forfait_au_repos_pendant_que_le_token_travaille(self):
        self.agent("claude1")
        self.agent("deepseek1", "deepseek", status="running", since_s=60)
        out = self.alertes()
        self.assertEqual([(a["reason"], a["paid_working"]) for a in out],
                         [("forfait_au_repos", ["deepseek1"])])
        self.assertIn("per-token agents are working (deepseek1)", out[0]["detail"])

    def test_courrier_en_souffrance_chez_un_agent_occupe(self):
        self.agent("claude1")
        self.agent("claude2", status="running", since_s=60)
        mail.send(self.db, "x", "claude2", "à traiter")
        self.db.execute("UPDATE agent_mailbox SET created_at = now() - interval '2 hours'")
        out = self.alertes()
        self.assertEqual([a["reason"] for a in out if a["type"] == "idle_capacity"],
                         ["travail_en_attente"])
        self.assertIn("mail waiting at claude2", out[0]["detail"])

    def test_orchestrateur_tenu_par_attach(self):
        self.agent("claude1")
        self.agent("orch", status="running", owner="attach:proprio@poste", since_s=3 * HEURE)
        work.add(self.db, title="à répartir")
        mail.send(self.db, "claude1", "orch", "fini, la suite ?")
        # non déclaré, ni rôle, ni lot confié : pas un orchestrateur connu
        self.assertEqual([a["type"] for a in self.alertes()], ["idle_capacity"])
        out = self.alertes(orchestrators_declared=("orch",))
        tenu = _types(out, "orchestrator_held")
        self.assertEqual([(a["agent"], a["value"], a["owner"]) for a in tenu],
                         [("orch", 1, "attach:proprio@poste")])
        self.assertIn("it no longer dispatches", tenu[0]["detail"])
        repos = _types(out, "idle_capacity")[0]
        self.assertIn("wake the orchestrator: orch is held", repos["detail"])
        # seuil plus long que la tenue : rien
        self.assertEqual(_types(self.alertes(orchestrators_declared=("orch",),
                                             orchestrator_held_s=4 * HEURE),
                                "orchestrator_held"), [])
        # courrier lu : rien
        self.db.execute("UPDATE agent_mailbox SET delivered_at = now()")
        self.assertEqual(_types(self.alertes(orchestrators_declared=("orch",)),
                                "orchestrator_held"), [])

    def test_orchestrateur_reconnu_a_ses_assignations(self):
        self.agent("claude1")
        self.agent("orch", status="running", owner="attach:proprio@poste", since_s=3 * HEURE)
        lot = work.add(self.db, title="lot")
        work.assign(self.db, lot["id"], "claude1", actor="agent:orch")
        self.assertEqual(sous_utilisation.orchestrators(self.cfg, self.db, self.listing()),
                         ["orch"])
        # l'assigné qui se prend lui-même un lot n'est pas un orchestrateur
        autre = work.add(self.db, title="autre")
        work.assign(self.db, autre["id"], "orch", actor="orch")
        self.assertEqual(sous_utilisation.orchestrators(self.cfg, self.db, self.listing()),
                         ["orch"])

    def test_destinataires_d_alerte_sans_role_par_historique(self):
        # #1114 : l'historique des lots confiés (30 j) ne confère pas le rôle
        # de destinataire d'alerte ; le modèle de rôle (`orchestrators`) le
        # garde pour l'autorité (correction, plan, analyse).
        self.agent("claude1")
        self.agent("autre")
        self.agent("orch", status="running", owner="attach:proprio@poste", since_s=3 * HEURE)
        lot = work.add(self.db, title="lot")
        work.assign(self.db, lot["id"], "autre", actor="agent:orch")
        work.add(self.db, title="à prendre")       # lot ouvert sans agent : idle_capacity

        class Fiche:
            def __init__(self, data):
                self.data = data

        class Agent:
            def __init__(self, title, roles):
                self.title, self.fiche = title, Fiche({"roles": roles})

        class Canon:
            agents = [Agent("orch", ["implementation"])]

        class CanonOrch:
            agents = [Agent("orch", ["orchestrateur"])]

        # L242c (#424 r1) : un rôle déclaré (même non orchestrateur) coupe la
        # déduction par l'historique des lots confiés.
        self.assertEqual(sous_utilisation.orchestrators(self.cfg, self.db, self.listing(),
                                                        canons=[Canon()]), [])
        # sans aucun rôle déclaré, le modèle de rôle garde l'historique (L94) ;
        # le chemin d'alerte ne le fait pas (#1114).
        self.assertEqual(sous_utilisation.orchestrators(self.cfg, self.db, self.listing(),
                                                        canons=[]), ["orch"])
        self.assertEqual(sous_utilisation.alert_orchestrators(
            self.cfg, self.db, self.listing(), canons=[]), [])
        self.assertEqual(sous_utilisation.alert_orchestrators(
            self.cfg, self.db, self.listing(), canons=[Canon()]), [])
        # le rôle déclaré au canon, lui, reste admis
        self.assertEqual(sous_utilisation.alert_orchestrators(
            self.cfg, self.db, self.listing(), canons=[CanonOrch()]), ["orch"])
        # claude1 est au repos sans lot : l'alerte ne prend pas l'assigneur
        repos = _types(self.alertes(), "idle_capacity")
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0]["orchestrators"], [])
        # déclaré explicitement (hub sans équipe) : destinataire, et pas par historique
        repos = _types(self.alertes(orchestrators_declared=("orch",)), "idle_capacity")
        self.assertEqual(repos[0]["orchestrators"], ["orch"])


class HostUnderusedTest(_Base):
    def releve(self, host, *, load, cpus=4, turns=0, ago_s=0, mem=8 * 1024 ** 3,
               now=None):
        # #9710 : le relevé est daté depuis l'instant que juge `alerts()`
        # (self.now), comme sa fenêtre ; une part lente ne fait plus sortir
        # les relevés de la fenêtre par l'écart avec l'horloge de la base.
        self.db.execute(
            "INSERT INTO host_resources (host, sampled_at, mem_available_bytes, "
            "swap_used_bytes, load1, cpu_count, disk_free_bytes, turns_in_progress) "
            "VALUES (%s, to_timestamp(%s) - make_interval(secs => %s), "
            "%s, 0, %s, %s, %s, %s)",
            (host, self.now if now is None else now, ago_s, mem, load, cpus,
             50 * 1024 ** 3, turns))

    def alertes(self, **kw):
        return _types(exploitation.alerts(self.cfg, self.db, now=self.now, **_seuils(**kw)),
                      "host_underused")

    def test_hote_a_vide_pendant_qu_un_autre_est_sous_pression(self):
        for ago in (3500, 2400, 1200, 10):
            self.releve("vm", load=0.1, ago_s=ago)
        self.releve("poste", load=2.0, cpus=12, turns=8, mem=100 * 1024 ** 2)
        out = self.alertes()
        self.assertEqual([(a["host"], a["reason"], a["pressured"]) for a in out],
                         [("vm", "pression_ailleurs", ["poste"])])
        self.assertIn("nothing is moved automatically", out[0]["detail"])
        self.assertIn("ameesh placement check", out[0]["detail"])
        # une seule pointe au-dessus du seuil de charge : pas à vide
        self.releve("vm", load=2.0, ago_s=600)
        self.assertEqual(self.alertes(), [])
        self.assertEqual(len(self.alertes(host_underused_load=0.6)), 1)

    def test_une_part_lente_garde_les_releves_dans_sa_fenetre(self):
        # #9710 : le nocturne du 03/12 a laissé 2210 s s'écouler dans la part ;
        # l'ancienne fenêtre se fermait à now() de la base et le plus ancien
        # relevé (3500 s) en sortait, alors que la couverture se juge depuis
        # self.now figé. Cinq minutes d'écart suffisent à rejouer le rouge.
        now = self.now - 300
        for ago in (3500, 2400, 1200, 10):
            self.releve("vm", load=0.1, ago_s=ago, now=now)
        self.releve("poste", load=2.0, cpus=12, turns=8,
                    mem=100 * 1024 ** 2, now=now)
        out = _types(exploitation.alerts(self.cfg, self.db, now=now, **_seuils()),
                     "host_underused")
        self.assertEqual([(a["host"], a["reason"]) for a in out],
                         [("vm", "pression_ailleurs")])
        self.releve("vm", load=2.0, ago_s=600, now=now)
        out = _types(exploitation.alerts(self.cfg, self.db, now=now,
                                         **_seuils(host_underused_load=0.6)),
                     "host_underused")
        self.assertEqual(len(out), 1)

    def test_un_releve_posterieur_a_l_instant_juge_ne_fausse_pas_la_fenetre(self):
        # #9712 : la fenêtre se ferme AUSSI en haut à l'instant jugé. Un relevé
        # postérieur (horloge de la base en avance, insertion pendant le
        # calcul, évaluation historique) ne participe ni au pic ni à la
        # moyenne, et le relevé courant reste celui d'avant `now`.
        hosts = storage.of(self.db).hosts
        for ago in (3500, 2400, 1200, 10):
            self.releve("vm", load=0.1, ago_s=ago)
        self.releve("poste", load=2.0, cpus=12, turns=8, mem=100 * 1024 ** 2)
        avant = hosts.usage("vm", HEURE, now=self.now)
        self.assertEqual(avant["samples"], 4)
        # un pic postérieur à `now`, sous le seuil de pression de l'hôte (8
        # pour 4 CPU) pour ne pas l'écarter par le verdict : il ne doit pas
        # compter dans les agrégats, sinon l'alerte de sous-utilisation tombe.
        self.releve("vm", load=7.5, turns=3, ago_s=-600)
        apres = hosts.usage("vm", HEURE, now=self.now)
        self.assertEqual(apres["samples"], avant["samples"])
        self.assertEqual(apres["max_load_per_cpu"], avant["max_load_per_cpu"])
        self.assertEqual(apres["avg_load_per_cpu"], avant["avg_load_per_cpu"])
        self.assertEqual(apres["max_turns"], avant["max_turns"])
        self.assertEqual(apres["avg_turns"], avant["avg_turns"])
        self.assertEqual(apres["first_ts"], avant["first_ts"])
        self.assertEqual(apres["last_ts"], avant["last_ts"])
        self.assertLessEqual(apres["last_ts"], self.now)
        self.assertEqual([(a["host"], a["reason"]) for a in self.alertes()],
                         [("vm", "pression_ailleurs")])
        # un relevé exactement à l'instant jugé reste courant : la borne
        # supérieure est incluse (les relevés `ago_s=0` restent comptés).
        self.releve("vm", load=0.1, ago_s=0)
        courant = hosts.usage("vm", HEURE, now=self.now)
        self.assertEqual(courant["samples"], avant["samples"] + 1)
        self.assertAlmostEqual(courant["last_ts"], self.now, places=3)

    def test_un_releve_posterieur_ne_change_pas_la_pression_lue(self):
        # #9712 : le relevé courant se lit à ou avant `now`. Un relevé futur
        # relâché ne doit pas effacer la pression réelle (et taire l'alerte de
        # l'autre hôte) ; un relevé futur sous pression ne doit pas écarter un
        # hôte réellement à vide.
        for ago in (3500, 2400, 1200, 10):
            self.releve("vm", load=0.1, ago_s=ago)
        self.releve("poste", load=2.0, cpus=12, turns=8, mem=100 * 1024 ** 2)
        self.assertEqual([(a["host"], a["reason"], a["pressured"]) for a in self.alertes()],
                         [("vm", "pression_ailleurs", ["poste"])])
        # futur relâché du poste : à `now`, il est toujours sous pression
        self.releve("poste", load=0.1, cpus=12, turns=0, ago_s=-600)
        self.assertEqual([(a["host"], a["reason"], a["pressured"]) for a in self.alertes()],
                         [("vm", "pression_ailleurs", ["poste"])])
        # futur sous pression de vm (9 > 2 × 4 CPU) : à `now`, vm est à vide
        self.releve("vm", load=9.0, cpus=4, turns=0, ago_s=-600)
        self.assertEqual([(a["host"], a["reason"], a["pressured"]) for a in self.alertes()],
                         [("vm", "pression_ailleurs", ["poste"])])
        # le relevé courant lui-même est celui d'avant `now`, pas le futur
        (courant,) = storage.of(self.db).hosts.current("vm", now=self.now)
        self.assertAlmostEqual(courant["sampled_ts"], self.now - 10, delta=1)

    def test_rien_sans_pression_ni_attente_ni_fenetre_couverte(self):
        for ago in (3500, 10):
            self.releve("vm", load=0.1, ago_s=ago)
        self.releve("poste", load=1.0, cpus=12)
        self.assertEqual(self.alertes(), [])
        # des agents attendent ailleurs (en pause) : suggestion
        self.agent("claude1", status="blocked", host="poste")
        self.assertEqual([a["reason"] for a in self.alertes()], ["agents_en_attente"])
        # fenêtre plus longue que les relevés : on ne conclut pas
        self.assertEqual(self.alertes(host_underused_s=4 * HEURE), [])
        self.assertEqual(self.alertes(host_underused_s=0), [])


class BalanceLowTest(_Base):
    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE provider_balances RESTART IDENTITY")

    def solde(self, total, ago_s, provider="deepseek", currency="USD"):
        self.db.execute(
            "INSERT INTO provider_balances (provider, currency, total, observed_at) "
            "VALUES (%s, %s, %s, now() - make_interval(secs => %s))",
            (provider, currency, total, ago_s))

    def alertes(self, **kw):
        return _types(exploitation.alerts(self.cfg, self.db, now=self.now, **_seuils(**kw)),
                      "balance_low")

    def test_autonomie_au_rythme_reel_recharges_ignorees(self):
        # 4 h de relevés : 40 → 36 (−4), recharge +50, 86 → 84 (−2) : 6 USD en
        # 4 h, soit 1,5 USD/h ; 84 USD tiennent 56 h
        for total, ago in ((40, 4 * HEURE), (36, 3 * HEURE), (86, 2 * HEURE),
                           (84, 0)):
            self.solde(total, ago)
        self.agent("deepseek1", "deepseek")
        self.assertEqual(self.alertes(), [])
        out = self.alertes(balance_hours=60)
        self.assertEqual(len(out), 1)
        alerte = out[0]
        self.assertEqual((alerte["provider"], alerte["causes"], alerte["urgent"]),
                         ("deepseek", ["autonomie"], False))
        self.assertAlmostEqual(alerte["rate_per_h"], 1.5, places=2)
        self.assertAlmostEqual(alerte["autonomy_h"], 56.0, places=1)
        self.assertAlmostEqual(alerte["empty_ts"], self.now + 56 * HEURE, delta=120)
        self.assertEqual(alerte["responsible"], "human:proprio")
        for texte in ("84.00 USD", "1.50 USD/h", "runway ≈ 2 d 8 h", "expected to run out"):
            self.assertIn(texte, alerte["detail"])
        self.assertEqual(self.alertes(balance_hours=50), [])

    def test_solde_bas_et_urgence(self):
        self.solde(30, 2 * HEURE)
        self.solde(18, 0)            # 6 USD/h : 3 h d'autonomie
        out = self.alertes()
        self.assertEqual((out[0]["causes"], out[0]["urgent"]), (["autonomie", "solde"], True))
        message = notify.render(out[0], "raised", self.now)
        self.assertTrue(message.urgent)
        self.assertEqual(message.title, "ameesh: low balance (deepseek)")
        # seuils réglables, 0 désactive
        self.assertEqual(self.alertes(balance_hours=0, balance_min_usd=0), [])
        out = self.alertes(balance_hours=0)
        self.assertEqual((out[0]["causes"], out[0]["urgent"]), (["solde"], True))

    def test_sans_depense_ni_releves_suffisants(self):
        self.solde(19, 60)           # un seul relevé : rythme inconnu, solde bas
        out = self.alertes()
        self.assertEqual((out[0]["causes"], out[0]["urgent"], out[0]["rate_per_h"]),
                         (["solde"], False, None))
        self.assertIn("actual rate unknown", out[0]["detail"])
        # autre devise : pas de plancher en USD, et sans dépense pas d'autonomie
        self.db.execute("TRUNCATE provider_balances")
        self.solde(10, 2 * HEURE, currency="CNY")
        self.solde(10, 0, currency="CNY")
        self.assertEqual(self.alertes(), [])


class NotifyTest(_Base):
    def test_types_par_defaut_texte_et_resume(self):
        for kind in sous_utilisation.UNDERUSE_TYPES:
            if kind in ('host_idle_reserved', 'baseline_oversized'):
                self.assertNotIn(kind, notify.DEFAULT_TYPES)  # #4151: agents only
            else:
                self.assertIn(kind, notify.DEFAULT_TYPES)
            self.assertIn(kind, exploitation.ALERT_TYPES)
        alerte = {"type": "plan_underused", "agent": None, "harness": "codex",
                  "account": "secondaire", "gauge": "codex-10080min", "since": self.now - JOUR,
                  "detail": "perte estimée : 86 %"}
        message = notify.render(alerte, "raised", self.now)
        self.assertEqual(message.title, "ameesh: underused plan (codex/secondaire)")
        self.assertIn("account codex/secondaire · window codex-10080min", message.body)
        self.assertFalse(message.urgent)
        resume = notify.render_summary({"raised": {"plan_underused": 2, "idle_capacity": 1,
                                                   "orphan_lot": 1}, "resolved": 0},
                                       "poste")
        self.assertIn("underuse: 3 (1 idle capacity, 2 underused plan)",
                      resume.body)

    def test_envoi_puis_resolution(self):
        # #2648 : 3/7 écoulés, rythme 53 % − 10 points = 43 % ; 10 % utilisés.
        self.jauge("codex", "codex-10080min", 0.10, 4 * JOUR, 7 * JOUR, account="primaire")
        self.agent("codex2", "codex")
        envois = []

        class Faux:
            def send(self, channel, message):
                envois.append(message)

        ncfg = notify.parse_config({"default": ["desktop"]})
        notifier = notify.Notifier(self.cfg, ncfg, sender=Faux(), log=lambda t: None,
                                   clock=lambda: self.now)
        records = notifier.run_pass(self.db, thresholds=_seuils())
        levees = [r for r in records if r["type"] == "plan_underused"]
        self.assertEqual([(r["event"], r["human"], r["delivery"]) for r in levees],
                         [("raised", "human:proprio", "envoyee")])
        self.assertEqual(notifier.run_pass(self.db, thresholds=_seuils()), [])
        # le compte reprend du service : résolue
        self.jauge("codex", "codex-10080min", 0.45, 4 * JOUR, 7 * JOUR, account="primaire")
        records = notifier.run_pass(self.db, thresholds=_seuils())
        self.assertEqual([(r["type"], r["event"]) for r in records],
                         [("plan_underused", "resolved")])
        self.assertIn("resolved", envois[-1].title)


class OptionsTest(unittest.TestCase):
    def test_seuils_par_defaut_et_options(self):
        args = exploitation.build_parser().parse_args(["alerts"])
        seuils = exploitation.thresholds(args)
        self.assertEqual((seuils["plan_tail_s"], seuils["plan_used_pct"],
                          seuils["plan_pace_gap_pct"], seuils["idle_capacity_s"],
                          seuils["orchestrator_held_s"], seuils["host_underused_s"],
                          seuils["host_underused_load"], seuils["host_underused_turns"]),
                         (86400.0, 50.0, 25.0, 1800.0, 1800.0, 3600.0, 0.25, 1.0))
        args = exploitation.build_parser().parse_args(
            ["alerts", "--plan-pace-gap", "10", "--orchestrators", "orch, coord"])
        seuils = exploitation.thresholds(args)
        self.assertEqual((seuils["plan_pace_gap_pct"], seuils["orchestrators_declared"]),
                         (10.0, ("orch", "coord")))


if __name__ == "__main__":
    unittest.main()
