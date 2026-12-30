# SPDX-License-Identifier: AGPL-3.0-only
"""#804 : la prise au repos est déclenchée par l'exécuteur de l'agent, pour ses
propres agents (canon « Processus de lot » §4) — mêmes garde-fous que L119 et
L165, la distribution ne dépend plus d'un `ameesh notify` central."""
from __future__ import annotations

import contextlib
import threading
import unittest
from unittest import mock

from ameesh import backlog, runner, sous_utilisation, storage, work

from .test_l119_backlog import HEURE, _Base


class _Lots(_Base):
    def lot(self, title, *, app="nexlink", age_s=HEURE, **kw):
        item = work.add(self.db, title=title, app=app, **kw)
        # created_at croissant avec l'ordre de création (l'ancienneté départage)
        self.db.execute("UPDATE work_items SET created_at = created_at - make_interval("
                        "secs => %s) WHERE id = %s", (age_s, item["id"]))
        return item

    def settings(self, **kw):
        out = {"idle_s": backlog.DEFAULT_TAKE_IDLE_S,
               "max_per_hour": backlog.DEFAULT_TAKE_MAX_PER_HOUR,
               "lot_idle_s": backlog.DEFAULT_LOT_IDLE_S,
               "lot_max_per_hour": backlog.DEFAULT_LOT_MAX_PER_HOUR}
        out.update(kw)
        return out

    def take(self, agents, **kw):
        kw.setdefault("orchestras", ["orchestrateur"])
        kw.setdefault("now", self.now)
        kw.setdefault("paid", ("deepseek",))
        kw.setdefault("budget_check", lambda agent: "")
        return runner.local_take(self.db, self.cfg, agents, self.settings(), **kw)


class PriseDeLExecuteurTest(_Lots):
    def test_seuls_les_agents_de_l_executeur_prennent(self):
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.agent("a2", team="nexlink", since_s=2 * HEURE)
        un = self.lot("un")
        deux = self.lot("deux")
        out = self.take({"a1"})
        self.assertEqual([(t["agent"], t["item"]["id"], t["kind"]) for t in out],
                         [("a1", un["id"], "lot")])
        self.assertEqual(work.get(self.db, un["id"])["assignee"], "a1")
        self.assertIsNone(work.get(self.db, deux["id"])["assignee"])
        # l'exécuteur de l'autre agent prend le lot restant ; le premier, qui
        # a maintenant un lot et du courrier, ne reprend rien.
        out = self.take({"a2"})
        self.assertEqual([(t["agent"], t["item"]["id"]) for t in out], [("a2", deux["id"])])
        self.assertEqual(self.take({"a1", "a2"}), [])

    def test_ensemble_vide_ou_inconnu(self):
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        lot = self.lot("un")
        self.assertEqual(self.take(set()), [])
        self.assertEqual(self.take({"absente"}), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

    def test_orchestrateur_local_ne_se_sert_pas(self):
        # L165 : un orchestrateur répartit, il ne se sert jamais lui-même —
        # même quand il est le seul agent de l'exécuteur.
        self.agent("orchestrateur", team="nexlink", since_s=3 * HEURE)
        lot = self.lot("un")
        self.assertEqual(self.take({"orchestrateur"}), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

    def test_garde_fous_conserves(self):
        # #1677 (b) : le temps depuis le dernier tour ne borne plus la prise
        # quand le relevé porte `actionable_lots` — un agent sans lot
        # actionnable est au repos (même adaptation que test_l119_backlog).
        self.agent("a1", team="nexlink", since_s=60)
        trop_tot = self.lot("trop tôt")
        self.assertEqual([t["item"]["id"] for t in self.take({"a1"}, idle_s=2 * HEURE)],
                         [trop_tot["id"]])
        # zéro reste l'interrupteur qui désactive la prise
        self.assertEqual(self.take({"a1"}, idle_s=0), [])
        # plafond de budget atteint pour cet agent
        self.agent("a2", team="nexlink", since_s=2 * HEURE)
        self.lot("sous plafond")
        self.assertEqual(self.take({"a2"}, budget_check=lambda agent: "plafond"), [])
        # hôte en pause : l'alerte locale de l'exécuteur écarte ses agents
        self.assertEqual(self.take({"a2"}, alerts=[{"type": "host_pressure",
                                                    "host": self.cfg.host}]), [])
        # les deux prises coupées (seuils nuls) : rien
        self.agent("a3", team="nexlink", since_s=2 * HEURE)
        self.lot("seuils nuls")
        self.assertEqual(self.take({"a3"}, idle_s=0, max_per_hour=0,
                                   lot_idle_s=0, lot_max_per_hour=0), [])

    def test_plafond_par_passage_sans_memoire_d_heure(self):
        # #11506 : le plafond L165 borne un passage, plus une heure glissante
        # — un second passage, même dans la même heure, a sa place neuve.
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.agent("a2", team="nexlink", since_s=3 * HEURE)
        self.lot("un")
        self.lot("deux")
        self.assertEqual(len(self.take({"a1", "a2"}, lot_max_per_hour=1,
                                       lot_per_agent=0)), 1)
        self.assertEqual(len(self.take({"a1", "a2"}, lot_max_per_hour=1,
                                       lot_per_agent=0)), 1)

    def test_plafond_propre_a_chaque_passage(self):
        # #11506 : chaque passage compte ses propres prises ; un passage
        # concurrent qui prend un lot pendant la sélection n'entame pas la
        # place du nôtre.
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.agent("a2", team="nexlink", since_s=3 * HEURE)
        self.lot("un")
        self.lot("deux")
        premier = {"fait": False}

        def budget_check(agent):
            if not premier["fait"]:
                premier["fait"] = True
                # un autre passage prend un lot pendant que celui-ci sélectionne
                self.take({"a2"}, lot_max_per_hour=1, lot_per_agent=0,
                          budget_check=lambda a: "")
            return ""

        self.assertEqual(len(self.take({"a1"}, lot_max_per_hour=1, lot_per_agent=0,
                                       budget_check=budget_check)), 1)
        prises = self.db.query("SELECT 1 FROM work_item_events WHERE note LIKE %s",
                               (backlog.LOT_TAKE_NOTE + "%",))
        self.assertEqual(len(prises), 2)

    def test_l540_agent_avec_lot_non_demarre_ne_prend_pas(self):
        # #540 (porté de #555) : entre la sélection et l'écriture, un lot non
        # démarré a été posé à l'agent (orchestrateur, courrier, autre
        # exécuteur) — la prise le refuse, sous le verrou de l'agent.
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        un = self.lot("un")
        deux = self.lot("deux")
        pose = {"fait": False}

        def budget_check(agent):
            if not pose["fait"]:
                pose["fait"] = True
                # écriture directe : le contrôle de la file d'équipe (#555)
                # n'existe pas encore dans `work.assign`
                storage.of(self.db).work.assign(deux["id"], "a1", current=None,
                                                note="posé pendant la sélection",
                                                actor="test")
            return ""

        self.assertEqual(self.take({"a1"}, budget_check=budget_check), [])
        self.assertIsNone(work.get(self.db, un["id"])["assignee"])
        self.assertEqual(work.get(self.db, deux["id"])["assignee"], "a1")

    def test_la_passe_ouvre_la_fenetre_des_routes_humaines(self):
        """#7943 N2 : la fenêtre des routes humaines couvre la passe entière,
        de la sélection à la dernière prise."""
        from ameesh import planned_waits
        events = []

        @contextlib.contextmanager
        def window():
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        def take(*args, **kwargs):
            events.append("take")
            return []

        with mock.patch.object(planned_waits, "human_routes_cache", window), \
                mock.patch.object(backlog, "auto_take", side_effect=take):
            self.take({"a1"})
        self.assertEqual(events, ["enter", "take", "exit"])


class _Worker:
    def __init__(self, alive=True):
        self._alive = alive

    def is_alive(self):
        return self._alive


class _FauxRunner:
    """Ce que `Runner.take_pass` lit de l'exécuteur, sans baux ni harnais."""

    once = False
    mediated = False
    dry_run = False
    #: pas de filtre d'admission dans les cas nominaux
    agents_filter = None
    #: seuils de `balance_low` (`--balance-*`), vides : les défauts partagés
    take_balance: dict = {}

    def __init__(self, db, cfg, take, workers):
        self.db, self.cfg, self.take = db, cfg, take
        self.workers = workers
        self.lock = threading.Lock()
        self.host = cfg.host

    def host_pressure(self, now=None):
        return {"blocked": False}


class TakePassTest(_Lots):
    def test_prend_pour_les_workers_vivants_seulement(self):
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.agent("a2", team="nexlink", since_s=2 * HEURE)
        un = self.lot("un")
        deux = self.lot("deux")
        faux = _FauxRunner(self.db, self.cfg, self.settings(),
                           {"a1": _Worker(), "a2": _Worker(False)})
        out = runner.Runner.take_pass(faux)
        self.assertEqual([(t["agent"], t["item"]["id"]) for t in out], [("a1", un["id"])])
        self.assertIsNone(work.get(self.db, deux["id"])["assignee"])
        # l'agent a un lot et du courrier : la passe suivante ne reprend rien
        self.assertEqual(runner.Runner.take_pass(faux), [])

    def test_worker_retire_de_l_admission_ne_prend_pas(self):
        # #3972 : un worker retiré de la liste d'admission reste vivant
        # jusqu'à la fin de son tour ; il ne prend pas de lot entre-temps.
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.agent("a2", team="nexlink", since_s=3 * HEURE)  # plus ancien au repos
        un = self.lot("un")
        faux = _FauxRunner(self.db, self.cfg, self.settings(),
                           {"a1": _Worker(), "a2": _Worker()})
        faux.agents_filter = ["a1"]
        out = runner.Runner.take_pass(faux)
        self.assertEqual([(t["agent"], t["item"]["id"]) for t in out], [("a1", un["id"])])
        self.assertEqual(work.get(self.db, un["id"])["assignee"], "a1")
        # liste vide : personne ne prend, même avec des workers vivants
        deux = self.lot("deux")
        faux.agents_filter = []
        self.assertEqual(runner.Runner.take_pass(faux), [])
        self.assertIsNone(work.get(self.db, deux["id"])["assignee"])

    def test_passe_coupee(self):
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        self.lot("un")
        faux = _FauxRunner(self.db, self.cfg, None, {"a1": _Worker()})
        self.assertEqual(runner.Runner.take_pass(faux), [])
        faux.take = self.settings()
        faux.once = True
        self.assertEqual(runner.Runner.take_pass(faux), [])
        faux.once = False
        faux.mediated = True
        self.assertEqual(runner.Runner.take_pass(faux), [])

    def test_hote_sous_pression_ecarte_la_prise(self):
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        lot = self.lot("un")
        faux = _FauxRunner(self.db, self.cfg, self.settings(), {"a1": _Worker()})
        faux.host_pressure = lambda now=None: {"blocked": True}
        self.assertEqual(runner.Runner.take_pass(faux), [])
        self.assertIsNone(work.get(self.db, lot["id"])["assignee"])

    def test_balance_low_ecarte_la_prise_au_token(self):
        # #754 (owner, 13/10) : un agent au token ne prend jamais sous
        # `balance_low` ; l'exécuteur relit le solde avec les mêmes seuils que
        # les alertes, il ne se contente pas de la pression de l'hôte.
        # #935 : le refus doit porter sur un candidat libre — deepseek2 est
        # dans les workers, le relevé bas est le plus récent, et le témoin
        # rougit si l'on retire l'alerte. Le budget est neutralisé ici : la
        # baisse 100 → 5 déduit 95 $/h des relevés, au-dessus du plafond de
        # 10 $/h, et masquerait la garde testée.
        self.db.execute("TRUNCATE provider_balances RESTART IDENTITY")
        self.agent("deepseek1", "deepseek", team="nexlink", since_s=2 * HEURE)
        self.agent("deepseek2", "deepseek", team="nexlink", since_s=2 * HEURE)
        un = self.lot("un")
        faux = _FauxRunner(self.db, self.cfg,
                           self.settings(budget_check=lambda agent: ""),
                           {"deepseek1": _Worker(), "deepseek2": _Worker()})
        # solde au-dessus des seuils : la prise a lieu — deepseek1, premier par
        # ordre de nom à repos égal
        self.db.execute("INSERT INTO provider_balances (provider, currency, total,"
                        " observed_at) VALUES ('deepseek', 'USD', 100,"
                        " now() - interval '10 minutes')")
        self.assertEqual([(t["agent"], t["item"]["id"])
                          for t in runner.Runner.take_pass(faux)],
                         [("deepseek1", un["id"])])
        # le solde passe sous le seuil, relevé plus récent que le précédent :
        # plus de prise au token, y compris pour le candidat libre deepseek2
        deux = self.lot("deux")
        self.db.execute("INSERT INTO provider_balances (provider, currency, total,"
                        " observed_at) VALUES ('deepseek', 'USD', 5, now())")
        self.assertEqual(runner.Runner.take_pass(faux), [])
        self.assertIsNone(work.get(self.db, deux["id"])["assignee"])
        # témoin rouge (#935) : sans l'alerte, le candidat libre prend le lot —
        # c'est bien `balance_low`, et non un autre garde-fou, qui l'écartait
        with mock.patch.object(runner, "local_balance_alerts", return_value=[]):
            self.assertEqual([(t["agent"], t["item"]["id"])
                              for t in runner.Runner.take_pass(faux)],
                             [("deepseek2", deux["id"])])

    def test_solde_illisible_retient_le_token_sans_priver_le_forfait(self):
        # #804 R1 : solde illisible, on ne devine pas — l'agent au token est
        # retenu (il pourrait être sous le seuil), le forfait passe : il ne
        # dépense pas ce solde.
        self.agent("deepseek1", "deepseek", team="nexlink", since_s=2 * HEURE)
        self.agent("claude1", team="nexlink", since_s=2 * HEURE)
        un = self.lot("un")
        faux = _FauxRunner(self.db, self.cfg, self.settings(),
                           {"deepseek1": _Worker(), "claude1": _Worker()})
        with mock.patch.object(runner, "local_balance_alerts",
                               side_effect=RuntimeError("balance illisible")):
            out = runner.Runner.take_pass(faux)
        self.assertEqual([(t["agent"], t["item"]["id"]) for t in out],
                         [("claude1", un["id"])])

    def test_canon_en_sous_repertoire_coupe_la_passe_sans_bruit(self):
        # #8268 (manaty/ameesh#6474) : `mechanics.configured` refuse un canon
        # en sous-répertoire ; la passe n'échoue plus chaque minute, elle se
        # coupe avec une ligne et revient d'elle-même au canon à la racine.
        self.agent("a1", team="nexlink", since_s=2 * HEURE)
        lot = self.lot("un")
        faux = _FauxRunner(self.db, self.cfg, self.settings(), {"a1": _Worker()})
        prefixes = iter(["ameesh", "ameesh", "ameesh", ""])
        with mock.patch("ameesh.mechanics.canon_prefix",
                        side_effect=lambda cfg: next(prefixes)), \
                mock.patch.object(runner, "log_async") as log, \
                mock.patch.object(runner, "local_take", wraps=runner.local_take) as take:
            for _ in range(3):
                self.assertEqual(runner.Runner.take_pass(faux), [])
            take.assert_not_called()
            self.assertEqual([c.args[0] for c in log.call_args_list],
                             ["auto-take off: canon under a sub-directory (ameesh)"])
            self.assertIsNone(work.get(self.db, lot["id"])["assignee"])
            out = runner.Runner.take_pass(faux)
        self.assertEqual([(t["agent"], t["item"]["id"]) for t in out], [("a1", lot["id"])])
        self.assertEqual(log.call_args_list[1].args[0], "auto-take on: canon at the Git root")


class CanonPrefixTest(unittest.TestCase):
    def test_prefixe_de_la_premiere_source_git(self):
        from types import SimpleNamespace as NS
        from ameesh import mechanics

        def canons(*sources):
            return mock.patch("ameesh.canon.load_configured",
                              return_value=[NS(sources=list(sources))])
        with canons(NS(mode="git", prefix="ameesh")):
            self.assertEqual(mechanics.canon_prefix(object()), "ameesh")
        with canons(NS(mode="git", prefix="")):
            self.assertEqual(mechanics.canon_prefix(object()), "")
        with canons(NS(mode="path", prefix="x")):
            self.assertEqual(mechanics.canon_prefix(object()), "")
        with canons():
            self.assertEqual(mechanics.canon_prefix(object()), "")
        with mock.patch("ameesh.canon.load_configured", side_effect=OSError("x")):
            self.assertEqual(mechanics.canon_prefix(object()), "")
        self.assertEqual(mechanics.canon_prefix(None), "")


class ReglagesTest(unittest.TestCase):
    def test_options_et_variables_des_reglages(self):
        parser = runner.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.take_interval, runner.TAKE_INTERVAL_S)
        self.assertEqual(runner._take_settings(args),
                         {"idle_s": backlog.DEFAULT_TAKE_IDLE_S,
                          "max_per_hour": backlog.DEFAULT_TAKE_MAX_PER_HOUR,
                          "lot_idle_s": backlog.DEFAULT_LOT_IDLE_S,
                          "lot_max_per_hour": backlog.DEFAULT_LOT_MAX_PER_HOUR,
                          # #1738 (N3) : l'exécuteur relaie aussi l'interrupteur
                          # des propositions de relecture/correction.
                          "review_max_per_hour": backlog.REVIEW_PROPOSAL_MAX_PER_HOUR})
        # #1738 (N3) : l'interrupteur de l'exécuteur est celui du produit.
        self.assertEqual(runner._take_settings(
            parser.parse_args(["--take-review-max-per-hour", "0"]))
            ["review_max_per_hour"], 0)
        # #754 : la prise au token est acquise, `allow_paid` n'a plus d'objet
        self.assertNotIn("allow_paid", runner._take_settings(args))
        # les deux prises coupées : aucune prise à déclencher
        off = parser.parse_args(["--take-idle", "0", "--take-lot-idle", "0"])
        self.assertIsNone(runner._take_settings(off))
        # l'exécuteur peut être coupé seul, sans toucher aux réglages du mesh
        self.assertEqual(parser.parse_args(["--take-interval", "0"]).take_interval, 0.0)
        # une seule prise coupée : l'autre reste
        self.assertEqual(runner._take_settings(parser.parse_args(["--take-idle", "0"]))
                         ["idle_s"], 0.0)

    def test_seuils_balance_low_partages(self):
        # #754 : l'exécuteur refuse la prise au token sous `balance_low`, avec
        # les seuils d'`ameesh alerts` / `ameesh notify` (mêmes options, mêmes
        # variables d'environnement — une seule déclaration).
        parser = runner.build_parser()
        self.assertEqual(runner._take_balance(parser.parse_args([])),
                         {"hours": sous_utilisation.DEFAULT_BALANCE_HOURS,
                          "min_usd": sous_utilisation.DEFAULT_BALANCE_MIN_USD,
                          "window_s": sous_utilisation.DEFAULT_BALANCE_WINDOW_S})
        args = parser.parse_args(["--balance-hours", "12", "--balance-min", "5",
                                  "--balance-window", "600"])
        self.assertEqual(runner._take_balance(args),
                         {"hours": 12.0, "min_usd": 5.0, "window_s": 600.0})


if __name__ == "__main__":
    unittest.main()
