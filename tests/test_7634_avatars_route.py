# SPDX-License-Identifier: AGPL-3.0-only
"""#7634 : joindre un humain, c'est écrire à son avatar.

L'avatar est une fiche Agent du canon qui porte un bloc ``avatar`` et dont
``responsible`` est l'humain visé. Le cœur ne connaît aucun nom d'avatar :
``notify`` dépose l'alerte dans sa boîte, sans pousser le canal direct ; si
l'avatar est arrêté ou injoignable au-delà du délai, la route directe de
l'humain reprend, avec un événement ``avatar.fallback`` au journal. Un humain
sans avatar garde la route directe d'avant.
"""
from __future__ import annotations

import ast
import dataclasses
import os
import shutil
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from ameesh import (alert_briefs, avatars, canon as canon_mod, config, db_sante,
                    debit, mail, migration_alerts, notify, pgbouncer_local,
                    registry)

from .support import PgTestCase


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _card(title: str, human: str = "smichea", *, block: bool = True) -> str:
    lines = ["---", "type: Agent", "title: " + title,
             "responsible: human:" + human]
    if block:
        lines += ["avatar:", "  conversation: portable"]
    lines += ["---", ""]
    return "\n".join(lines)


class _CanonCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="canon-7634-")
        self.addCleanup(shutil.rmtree, self.root, True)
        _write(os.path.join(self.root, "membres", "smichea.md"),
               "---\ntype: Member\ntitle: smichea\n---\n")
        self.cfg = dataclasses.replace(config.load(env={}), canon=self.root,
                                       canon_untrusted=True, canon_ref="")

    def avatar(self, title: str, *, block: bool = True,
               human: str = "smichea") -> None:
        _write(os.path.join(self.root, "agents", title + ".md"),
               _card(title, human, block=block))


class AvatarCanonTest(_CanonCase):
    """La résolution : un avatar par humain, lu à la fiche, jamais au nom."""

    def test_un_avatar_par_humain(self):
        self.avatar("bureau")
        self.assertEqual(avatars.configured(self.cfg),
                         {"human:smichea": "bureau"})
        self.assertEqual(avatars.name_for(self.cfg, "human:smichea"), "bureau")
        self.assertTrue(avatars.is_avatar(self.cfg, "bureau"))
        self.assertEqual(avatars.human_of(self.cfg, "bureau"), "human:smichea")
        self.assertFalse(avatars.is_avatar(self.cfg, "autre"))

    def test_une_fiche_sans_bloc_n_est_pas_un_avatar(self):
        self.avatar("bureau", block=False)
        self.assertEqual(avatars.configured(self.cfg), {})

    def test_deux_avatars_du_meme_humain_sont_ecartes(self):
        self.avatar("bureau")
        self.avatar("autre-bureau")
        self.assertEqual(avatars.configured(self.cfg), {})

    def test_un_canon_illisible_ne_devine_aucun_avatar(self):
        cfg = dataclasses.replace(self.cfg,
                                  canon=os.path.join(self.root, "absent"))
        self.assertEqual(avatars.configured(cfg), {})
        self.assertIsNone(avatars.name_for(cfg, "human:smichea"))

    def test_un_responsable_sans_membre_ne_fait_pas_un_avatar(self):
        self.avatar("bureau", human="inconnu")
        self.assertEqual(avatars.configured(self.cfg), {})

    def test_les_routes_humaines_du_debit_lisent_canon_et_registre(self):
        """#7634 : le nom historique n'est une route que lu au runtime."""
        self.avatar("bureau")
        canons = canon_mod.load_configured(self.cfg)
        rows = [{"name": "bureau", "responsible": "human:smichea",
                 "mode": "externe"}]
        self.assertEqual(debit.human_route_names(self.cfg, rows, canons),
                         {"bureau"})
        # sans canon, le `report` configuré et le `responsible` du registre
        # suffisent ; un agent externe non rattaché n'entre pas.
        cfg = dataclasses.replace(
            self.cfg, canon="",
            release={"projects": {"ameesh": {"report": "bureau"}}})
        self.assertEqual(debit.human_route_names(cfg, rows, []), {"bureau"})
        self.assertEqual(debit.human_route_names(
            cfg, [{"name": "bureau2", "mode": "externe"}], []), set())


class NotifyAvatarRouteTest(PgTestCase):
    """La route de `notify` : la boîte de l'avatar, puis la route directe."""

    def setUp(self) -> None:
        super().setUp()
        self.root = tempfile.mkdtemp(prefix="canon-7634-notify-")
        self.addCleanup(shutil.rmtree, self.root, True)
        _write(os.path.join(self.root, "membres", "smichea.md"),
               "---\ntype: Member\ntitle: smichea\n---\n")
        _write(os.path.join(self.root, "agents", "bureau.md"),
               _card("bureau"))
        self.cfg = dataclasses.replace(self.cfg, canon=self.root,
                                       canon_untrusted=True, canon_ref="")
        registry.upsert(self.db, "bureau", harness="claude", host=self.cfg.host)
        self.assertIsNotNone(registry.claim(self.db, "bureau", "runner-7634", 3600))
        self.now = time.time()
        self.ncfg = notify.parse_config({
            "default_human": "human:smichea",
            "routes": {"human:smichea": ["app"]},
            "types": ["mail_undeliverable"],
        })
        self.sender = notify.DrySender()
        self.notifier = notify.Notifier(
            self.cfg, self.ncfg, notify.empty_state(), sender=self.sender,
            log=lambda text: None, clock=lambda: self.now)

    def alert(self) -> dict:
        return {"type": "mail_undeliverable", "agent": "claude3",
                "responsible": "human:smichea", "value": 1, "threshold": 900,
                "reason": "arrete", "senders": ["claude1"],
                "since": self.now - 1200, "detail": "undeliverable",
                "urgent": True}

    def mails(self, name: str) -> list:
        return self.db.query(
            "SELECT body, payload FROM agent_mailbox WHERE recipient = %s"
            " ORDER BY id", (name,))

    def alerts(self, name: str) -> list:
        """Les courriers qui portent l'alerte elle-même.

        La boîte reçoit aussi les briefs d'escalade du même type (le desk est
        l'avatar ici) : les tests de route comptent les alertes, pas les
        briefs qui les nomment. Seul le dépôt chez l'avatar porte `human`."""
        return [row for row in self.mails(name)
                if (row["payload"] or {}).get("alert") == "mail_undeliverable"
                and (row["payload"] or {}).get("human")]

    def entry(self) -> dict:
        [entry] = self.notifier.state["active"].values()
        return entry

    def events(self, kind: str, alert: dict) -> list:
        return self.db.query(
            "SELECT type FROM ameesh_events WHERE type = %s"
            " AND data->>'key' = %s", (kind, notify.key_of(alert)))

    def test_l_alerte_arrive_dans_la_boite_de_l_avatar_sans_canal_direct(self):
        alert = self.alert()
        before = len(self.events("avatar.routed", alert))
        self.notifier.run_pass(self.db, current=[alert])
        [sent] = self.alerts("bureau")
        self.assertIn("undeliverable mail", sent["body"])
        self.assertEqual(sent["payload"]["human"], "human:smichea")
        # #10102 : rien ne sonne au dépôt ; l'avatar a le temps de lire.
        self.assertEqual(self.sender.sent, [])
        entry = self.entry()
        self.assertEqual((entry["status"], entry["avatar"]), ("avatar", "bureau"))
        self.assertEqual(len(self.events("avatar.routed", alert)), before + 1)

    def test_11277_depot_sans_marque_humaine_et_resolution_sans_reveil(self):
        """#11277 : `human` d'un dépôt chez l'avatar nomme l'humain visé, ce
        n'est pas un message humain (ni réveil immédiat, ni remise en cours
        de tour) ; la résolution ne demande aucun geste : passive."""
        alert = self.alert()
        alert.pop("urgent")
        self.notifier.run_pass(self.db, current=[alert])
        [raised] = self.alerts("bureau")
        self.assertEqual(raised["payload"]["human"], "human:smichea")
        row = dict(raised, sender="ameesh")
        self.assertFalse(mail.is_human(row))
        self.assertFalse(mail.mid_turn(row))
        self.assertEqual(mail.passive_reason(row), "")   # l'alerte réveille
        self.now += 60
        self.notifier.run_pass(self.db, current=[])
        [_raised, resolved] = self.alerts("bureau")
        self.assertIn("resolved", resolved["body"])
        self.assertEqual(mail.passive_reason(dict(resolved, sender="ameesh")),
                         "info")

    def test_11277_constat_d_etat_depose_sans_reveil_ni_signal(self):
        """#11277 (voie (c)) : un constat d'état n'attend de l'avatar ni
        geste ni décision : dépôt passif, aucun signal court à son humain ;
        la route directe ne reprend qu'après `AVATAR_INFO_FALLBACK_S`."""
        self.ncfg = notify.parse_config({
            "default_human": "human:smichea",
            "routes": {"human:smichea": ["app"]},
            "types": ["backlog_empty"],
        })
        self.notifier = notify.Notifier(
            self.cfg, self.ncfg, notify.empty_state(), sender=self.sender,
            log=lambda text: None, clock=lambda: self.now)
        alert = {"type": "backlog_empty", "responsible": "human:smichea",
                 "since": self.now - 1200, "detail": "file vide"}
        self.notifier.run_pass(self.db, current=[alert])
        [raised] = [row for row in self.mails("bureau")
                    if (row["payload"] or {}).get("alert") == "backlog_empty"]
        self.assertEqual(mail.passive_reason(dict(raised, sender="ameesh")),
                         "info")
        self.assertTrue(self.entry()["avatar_info"])
        self.now += notify.AVATAR_FALLBACK_S + 1.0
        self.notifier.run_pass(self.db, current=[alert])
        self.assertEqual(self.sender.sent, [])        # ni signal ni repli
        self.now += notify.AVATAR_INFO_FALLBACK_S
        self.notifier.run_pass(self.db, current=[alert])
        self.assertTrue(self.entry()["avatar_fallback"])
        self.assertEqual(self.signals(), [])
        self.assertEqual([name for name, _ in self.sender.sent], ["app"])

    def test_11277_urgence_et_alerte_actionnable_gardent_le_reveil(self):
        self.assertFalse(notify._avatar_passive(self.alert()))
        self.assertFalse(notify._avatar_passive(
            {"type": "decision_overdue", "responsible": "human:smichea"}))
        self.assertFalse(notify._avatar_passive(
            {"type": "roadmap_exhausted", "critical": True}))
        self.assertTrue(notify._avatar_passive({"type": "plan_underused"}))

    def test_avatar_arrete_replie_apres_le_delai_et_journalise(self):
        alert = self.alert()          # le `since` ne bouge pas d'une passe à l'autre
        self.notifier.run_pass(self.db, current=[alert])
        self.assertEqual(len(self.alerts("bureau")), 1)
        self.db.execute("UPDATE agent_registry SET status = 'stopped'"
                        " WHERE name = 'bureau'")
        before = len(self.events("avatar.fallback", alert))
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 60.0):
            self.now += 61.0
            self.notifier.run_pass(self.db, current=[alert])
        self.assertEqual(len(self.alerts("bureau")), 1)   # pas de doublon
        # #10102 : repli avant le délai du signal : le texte entier seul
        self.assertEqual([name for name, _ in self.sender.sent], ["app"])
        self.assertIn("undeliverable", self.sender.sent[0][1].body)
        self.assertTrue(self.entry()["avatar_fallback"])
        self.assertEqual(len(self.events("avatar.fallback", alert)), before + 1)

    def test_avatar_joignable_garde_l_alerte_dans_sa_boite(self):
        alert = self.alert()
        self.notifier.run_pass(self.db, current=[alert])
        entry = self.entry()
        # l'avatar a remis (lu) son courrier : pas de repli, même longtemps après
        self.assertTrue(mail.mark_delivered(self.db, [entry["avatar_mail_id"]]))
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 60.0):
            self.now += 3600.0
            self.notifier.run_pass(self.db, current=[alert])
        # #10102 : lu à temps : ni signal ni repli
        self.assertEqual(self.sender.sent, [])
        self.assertFalse(self.entry()["avatar_fallback"])

    def test_avatar_externe_joignable_mais_non_remis_replie(self):
        """#7634 (relecture auditeur) : un externe joignable mais non lu."""
        self.db.execute("UPDATE agent_registry SET mode = 'externe'"
                        " WHERE name = 'bureau'")
        alert = self.alert()
        self.notifier.run_pass(self.db, current=[alert])
        self.assertEqual(len(self.alerts("bureau")), 1)
        before = len(self.events("avatar.fallback", alert))
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 60.0):
            self.now += 61.0
            self.notifier.run_pass(self.db, current=[alert])
        self.assertTrue(self.entry()["avatar_fallback"])
        self.assertEqual(len(self.events("avatar.fallback", alert)), before + 1)
        self.assertIn("undeliverable", self.sender.sent[-1][1].body)

    def signals(self) -> list:
        return [m for _, m in self.sender.sent
                if m.title == "Ton avatar a besoin de toi"]

    def other_alert(self, agent: str) -> dict:
        alert = self.alert()
        alert.update(agent=agent, senders=[agent + "-x"])
        return alert

    def test_10102_non_lu_apres_le_delai_un_signal_sans_contenu(self):
        alert = self.alert()
        self.notifier.run_pass(self.db, current=[alert])
        self.now += notify.AVATAR_SIGNAL_S - 1.0
        self.notifier.run_pass(self.db, current=[alert])
        self.assertEqual(self.signals(), [])
        self.now += 2.0
        self.notifier.run_pass(self.db, current=[alert])
        [signal] = self.signals()
        self.assertIn("mail_undeliverable", signal.body)
        self.assertNotIn("undeliverable mail", signal.body)
        self.assertNotIn("claude3", signal.body)
        self.assertEqual(self.entry()["status"], "avatar")
        # passe suivante, puis redémarrage sur l'état persisté : pas de doublon
        self.now += 10.0
        self.notifier.run_pass(self.db, current=[alert])
        restarted = notify.Notifier(
            self.cfg, self.ncfg, self.notifier.state, sender=self.sender,
            log=lambda text: None, clock=lambda: self.now)
        restarted.run_pass(self.db, current=[alert])
        self.assertEqual(len(self.signals()), 1)

    def test_10102_lu_avant_le_delai_aucun_signal(self):
        alert = self.alert()
        self.notifier.run_pass(self.db, current=[alert])
        self.assertTrue(mail.mark_delivered(self.db, [self.entry()["avatar_mail_id"]]))
        self.now += notify.AVATAR_SIGNAL_S + 1.0
        self.notifier.run_pass(self.db, current=[alert])
        self.assertEqual(self.signals(), [])

    def test_10102_plusieurs_alertes_un_signal_par_fenetre(self):
        alerts = [self.other_alert("claude%d" % i) for i in range(3)]
        self.notifier.run_pass(self.db, current=alerts)
        self.assertEqual(len(self.notifier.state["active"]), 3)
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 10 * 3600.0):
            self.now += notify.AVATAR_SIGNAL_S + 1.0
            self.notifier.run_pass(self.db, current=alerts)
            [signal] = self.signals()
            self.assertIn("3 alertes", signal.body)
            self.assertIn("mail_undeliverable ×3", signal.body)
            # une alerte de plus dans la fenêtre : aucun second signal
            later = alerts + [self.other_alert("claude9")]
            self.notifier.run_pass(self.db, current=later)
            self.now += notify.AVATAR_SIGNAL_S + 1.0
            self.notifier.run_pass(self.db, current=later)
            self.assertEqual(len(self.signals()), 1)
            # fenêtre suivante : un second signal, pour la seule nouvelle
            self.now += notify.AVATAR_SIGNAL_WINDOW_S
            self.notifier.run_pass(self.db, current=later)
            self.assertEqual(len(self.signals()), 2)
            self.assertIn("Une alerte", self.signals()[1].body)

    def test_humain_sans_avatar_garde_la_route_directe(self):
        os.unlink(os.path.join(self.root, "agents", "bureau.md"))
        self.notifier.run_pass(self.db, current=[self.alert()])
        self.assertEqual(self.mails("bureau"), [])
        self.assertEqual([name for name, _ in self.sender.sent], ["app"])

    def test_passe_locale_sans_base_livre_directement_sans_avatar(self):
        """#7634 (relecture cx1) : la passe locale n'a pas de `db`.

        Levée, retry et résolution y restent directes : ni NameError, ni
        tentative d'écriture dans une boîte avatar inaccessible."""
        ncfg = notify.parse_config({
            "default_human": "human:smichea",
            "routes": {"human:smichea": ["app"]},
            "types": ["pgbouncer_pool_waiting"],
        })
        sender = notify.DrySender()
        notifier = notify.Notifier(
            self.cfg, ncfg, notify.empty_state(), sender=sender,
            log=lambda text: None, clock=lambda: self.now)
        alert = {"type": "pgbouncer_pool_waiting", "host": self.cfg.host,
                 "responsible": "human:smichea", "since": self.now - 900,
                 "detail": "pool waiting"}
        with mock.patch.object(pgbouncer_local, "probe", return_value=[alert]), \
                mock.patch.object(migration_alerts, "local",
                                  return_value=([], [])), \
                mock.patch.object(db_sante, "local", return_value=([], [])):
            records = notifier.run_local_pass()
        self.assertEqual([name for name, _ in sender.sent], ["app"])
        self.assertIn("pool waiting", sender.sent[0][1].body)
        self.assertEqual([row["event"] for row in records], ["raised"])
        [entry] = notifier.state["active"].values()
        self.assertNotEqual(entry["status"], "avatar")
        self.assertNotIn("avatar_mail_id", entry)
        self.assertEqual(self.mails("bureau"), [])
        # La console se calme : la résolution locale part aussi, sans base.
        with mock.patch.object(pgbouncer_local, "probe", return_value=[]), \
                mock.patch.object(migration_alerts, "local",
                                  return_value=([], [])), \
                mock.patch.object(db_sante, "local", return_value=([], [])):
            records = notifier.run_local_pass()
        self.assertEqual([name for name, _ in sender.sent], ["app", "app"])
        self.assertEqual([row["event"] for row in records], ["resolved"])
        self.assertEqual(notifier.state["active"], {})
        self.assertEqual(self.mails("bureau"), [])

    def test_passe_locale_sans_base_retente_sans_nameerror(self):
        """#7634 (relecture cx1) : le retry local ne lit pas une base absente."""
        class _FailFirst(notify.DrySender):
            def __init__(self):
                super().__init__()
                self.failed = False

            def send(self, channel, message):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("boom")
                super().send(channel, message)

        ncfg = notify.parse_config({
            "default_human": "human:smichea",
            "routes": {"human:smichea": ["app"]},
            "types": ["pgbouncer_pool_waiting"],
        })
        sender = _FailFirst()
        notifier = notify.Notifier(
            self.cfg, ncfg, notify.empty_state(), sender=sender,
            log=lambda text: None, clock=lambda: self.now)
        alert = {"type": "pgbouncer_pool_waiting", "host": self.cfg.host,
                 "responsible": "human:smichea", "since": self.now - 900,
                 "detail": "pool waiting"}

        def run_local():
            with mock.patch.object(pgbouncer_local, "probe",
                                   return_value=[alert]), \
                    mock.patch.object(migration_alerts, "local",
                                      return_value=([], [])), \
                    mock.patch.object(db_sante, "local", return_value=([], [])):
                return notifier.run_local_pass()

        run_local()
        [key] = list(notifier.state["active"])
        self.assertEqual(notifier.state["active"][key]["status"], "envoi")
        self.assertTrue(notifier._pending(notifier.state["active"][key]))
        run_local()
        self.assertEqual([name for name, _ in sender.sent], ["app"])
        self.assertFalse(notifier._pending(notifier.state["active"][key]))


class DeskReplacementTest(unittest.TestCase):
    """Le libellé de route est réécrit, jamais le titre du lot (#7634)."""

    def test_un_titre_qui_parle_d_avatar_reste_intact(self):
        alert = {"lot": 7634, "level": 3, "step": "blocked_freeze",
                 "blocked_by": "auditeur", "agent": "mty-amh-impl-08",
                 "lot_state": "qa", "value": 1200, "threshold": 600,
                 "title": "Joindre un humain, c'est écrire à son avatar"}
        text = alert_briefs._slo_breach(alert, desk="bureau")
        self.assertIn("écrire à son avatar", text)
        self.assertIn("bureau or auditor", text)
        self.assertNotIn("écrire à son bureau", text)


class CoreHasNoDeskNameTest(unittest.TestCase):
    """Le nom du bureau Manaty ne reste pas dans le cœur (#7634).

    Les notes (docstrings et commentaires) gardent l'histoire et les constats
    cités ; ce qui décide — les chaînes exécutées (messages, rôles, regex,
    destinations) — ne nomme plus aucun avatar.
    """

    def test_aucune_chaine_du_coeur_ne_nomme_le_bureau(self):
        root = pathlib.Path(__file__).resolve().parents[1] / "src" / "ameesh"
        offenders = []
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            docstrings = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef,
                                     ast.AsyncFunctionDef, ast.ClassDef)):
                    if ast.get_docstring(node, clean=False):
                        body = node.body[0]
                        docstrings.add((body.lineno, body.col_offset))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and "bureau" in node.value.lower()
                        and (node.lineno, node.col_offset) not in docstrings):
                    offenders.append("%s:%d" % (path.relative_to(root.parent),
                                                node.lineno))
        self.assertEqual(offenders, [])
