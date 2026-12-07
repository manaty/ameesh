# SPDX-License-Identifier: AGPL-3.0-only
"""#9789 (manaty/ameesh#7042) : trois manques de `ameesh notify raise`.

Constat de Contoso (contoso/contoso-agent#1804) : une levée était
acceptée sans aucun livreur vivant ; un livreur sans canon sur disque ne
résolvait ni les routes d'application ni les avatars ; le texte perdait ses
retours à la ligne. Ces témoins couvrent la liveness rapportée et
`--require-live`, la livraison depuis ce que la levée a lu au canon (canaux de
route, avatar vérifié au registre), et le texte multi-ligne jusqu'au canal.
"""
from __future__ import annotations

import dataclasses
import json
from unittest import mock

from ameesh import app_alerts, avatars, notify, notify_gap, registry, storage

from . import test_8344_app_alerts as t8344
from .test_8344_app_alerts import ALICE, APP, _PgCase

#: #50707 : la levée de la version N-1 (avant 0639), telle que `raise_alert`
#: l'écrivait : une alerte résolue est rouverte (épisode + 1), sans instantané.
N1_RAISE = (
    "insert into app_alerts (app, type, key, recipient, route, urgent, text,"
    " raised_by)"
    " values (%s, %s, %s, %s, %s, %s, %s, %s)"
    " on conflict (app, type, key) do update set"
    " recipient = excluded.recipient, route = excluded.route,"
    " urgent = excluded.urgent, text = excluded.text,"
    " raised_by = excluded.raised_by, raised_at = clock_timestamp(),"
    " episode = app_alerts.episode + 1,"
    " resolved_at = null, resolved_by = null"
    " where app_alerts.resolved_at is not null"
    " returning app")
ADDED_0639 = ("route_channels", "avatar", "snapshot_episode")


class TextTest(_PgCase):
    def test_les_retours_a_la_ligne_restent(self):
        text = "3 lots stalled:\r\n  - #1 triage\n\x07- #2 intake   \n\n\n\n- #3 review\n\n"
        self.assertEqual(app_alerts.normalize_text(text),
                         "3 lots stalled:\n  - #1 triage\n - #2 intake\n\n- #3 review")

    def test_un_texte_trop_long_le_dit(self):
        body = app_alerts.normalize_text("x" * (app_alerts.TEXT_MAX + 10))
        self.assertEqual(len(body), app_alerts.TEXT_MAX)
        self.assertTrue(body.endswith("…"))

    def test_le_canal_recoit_la_liste(self):
        row = self.raise_(text="stalled:\n- #1\n- #2")
        self.assertEqual(row["text"], "stalled:\n- #1\n- #2")
        self.pass_()
        [(_, message)] = self.sender.sent
        self.assertIn("stalled:\n- #1\n- #2\n", message.body)


class LivenessTest(_PgCase):
    def beat(self, human=ALICE, age=0.0):
        storage.of(self.db).notify_liveness.beat("post", [human], now=self.now - age)

    def test_sans_battement_la_levee_le_dit(self):
        row = self.raise_()
        self.assertEqual(row["state"], "raised")
        self.assertIs(row["deliverer"]["live"], False)

    def test_battement_frais_de_l_humain(self):
        self.beat()
        row = self.raise_(now=self.now)
        self.assertEqual((row["deliverer"]["live"], row["deliverer"]["host"]),
                         (True, "post"))

    def test_require_live_refuse_sans_ecrire(self):
        self.beat(age=notify_gap.ALIVE_S + 60)          # périmé
        self.beat(human="human:bob")                    # frais, autre humain
        with self.assertRaises(app_alerts.AppAlertRefused) as caught:
            self.raise_(require_live=True, now=self.now)
        self.assertEqual(caught.exception.code, "no_live_deliverer")
        self.assertEqual(app_alerts.listing(self.db, open_only=False), [])

    def test_route_un_battement_humain_ne_prouve_pas_son_canal(self):
        """B cx2 : un livreur qui bat pour alice (desktop) sans canal `team`."""
        self.beat()
        with self.assertRaises(app_alerts.AppAlertRefused) as caught:
            self.raise_(route="triage-team", require_live=True, now=self.now)
        self.assertEqual(caught.exception.code, "no_live_deliverer")
        self.assertIn("route triage-team (channels: team)", str(caught.exception))
        self.assertEqual(app_alerts.listing(self.db, open_only=False), [])

    def test_route_livreur_de_canal_sans_humain(self):
        """B cx2, cas inverse : le livreur de la route ne joint aucun humain."""
        ncfg = notify.parse_config({"channels": {"team": {"type": "app"}}})
        self.assertEqual(notify_gap.beat(self.cfg, self.db, ncfg, now=self.now), 0)
        notify_gap.beat_channels(self.cfg, self.db, ncfg, now=self.now)
        row = self.raise_(route="triage-team", require_live=True, now=self.now)
        self.assertEqual((row["state"], row["deliverer"]["channel"]), ("raised", "team"))

    def test_la_passe_bat_ses_canaux_hors_des_ecarts(self):
        self.pass_()
        beats = {row["human"] for row in storage.of(self.db).notify_liveness.latest()}
        self.assertTrue({"channel:team", "channel:app", "channel:desktop",
                         "channel:slack", ALICE} <= beats, beats)
        # un battement de canal n'est ni un humain couvert ni un notificateur
        # vivant pour les écarts de décision (#3007)
        rows = [{"host": "post", "human": "channel:team", "seen_ts": self.now}]
        self.assertEqual(notify_gap.gaps_for(
            [{"id": 1, "owner": "human:bob", "created_ts": self.now - 3600}],
            rows, self.now), [])

    def test_liveness_illisible_refuse_avec_require_live(self):
        with mock.patch.object(type(storage.of(self.db).notify_liveness), "latest",
                               side_effect=RuntimeError("x")):
            with self.assertRaises(app_alerts.AppAlertRefused) as caught:
                self.raise_(require_live=True)
            self.assertIn("unreadable", str(caught.exception))
            self.assertIsNone(self.raise_()["deliverer"]["live"])


class LivenessCliTest(_PgCase):
    run_cli = t8344.CliTest.run_cli

    def test_avertissement_et_refus(self):
        base = ("raise", "--app", APP, "--type", "triage_stalled", "--key", "q1",
                "--to", ALICE, "--text", "stalled")
        code, _, err = self.run_cli(*base, "--require-live")
        self.assertEqual(code, 2)
        self.assertIn("no_live_deliverer", err)
        code, out, err = self.run_cli(*base, "--json")
        self.assertEqual(code, 0)
        self.assertIs(json.loads(out)["deliverer"]["live"], False)
        self.assertIn("warning: no live `ameesh notify` covers human:alice", err)


class _NoCanonCase(_PgCase):
    """La levée lit le canon ; le livreur, lui, n'en a pas."""

    def deliverer(self, **ncfg):
        cfg = dataclasses.replace(self.cfg, canon="")
        return notify.Notifier(cfg, notify.parse_config(ncfg) if ncfg else self.ncfg,
                               notify.empty_state(), sender=self.sender,
                               log=self.logs.append, clock=lambda: self.now)


class RouteSnapshotTest(_NoCanonCase):
    def test_route_livree_sans_canon(self):
        row = self.raise_(route="triage-team")
        self.assertEqual(row["route_channels"], ["team"])
        notifier = self.deliverer()
        self.assertEqual(app_alerts.route_channels(notifier.cfg), {})
        self.pass_(notifier)
        self.assertEqual(self.sent(), [("team", "contoso: triage stalled (q1)")])
        self.resolve()
        self.now += 60
        self.pass_(notifier)
        self.assertEqual(self.sent()[-1], ("team", "contoso: resolved — triage stalled (q1)"))

    def test_le_canon_du_livreur_prime(self):
        self.raise_(route="triage-team")
        self.db.execute("UPDATE app_alerts SET route_channels = ARRAY['ailleurs']")
        self.pass_()                                    # livreur AVEC canon
        self.assertEqual(self.sent(), [("team", "contoso: triage stalled (q1)")])

    def n1_raise(self, *, to=None, route=None, key="q1"):
        self.previous_write(N1_RAISE, (APP, "triage_stalled", key, to, route, False,
                                       "stalled again", "contoso-n1"), added=ADDED_0639)

    def test_levee_n_1_neuve_sans_instantane_attend(self):
        self.n1_raise(route="triage-team")
        [alert] = app_alerts.alerts(self.db)
        self.assertIsNone(alert["route_channels"])
        notifier = self.deliverer()
        self.pass_(notifier)
        self.assertEqual(self.sender.sent, [])
        [entry] = notifier.state["active"].values()
        self.assertEqual(entry["status"], "sans_canal")

    def test_reouverture_n_1_vers_une_autre_route_ignore_l_ancien_instantane(self):
        """B N-1 #50707 : l'épisode 2, rouvert par l'ancien écrivain vers
        `other`, ne part jamais sur le canal `team` lu pour l'épisode 1."""
        self.assertEqual(self.raise_(route="triage-team")["route_channels"], ["team"])
        self.resolve()
        self.n1_raise(route="other")
        [alert] = app_alerts.alerts(self.db)
        self.assertEqual((alert["route"], alert["app_episode"], alert["route_channels"]),
                         ("other", 2, None))
        self.assertEqual(self.db.query(
            "SELECT route_channels, snapshot_episode FROM app_alerts")[0],
            {"route_channels": ["team"], "snapshot_episode": 1})
        notifier = self.deliverer()
        self.pass_(notifier)
        self.assertEqual(self.sender.sent, [])
        [entry] = notifier.state["active"].values()
        self.assertEqual((entry["human"], entry["status"]),
                         ("route:contoso/other", "sans_canal"))

    def test_une_levee_neuve_apres_n_1_reprend_l_instantane(self):
        self.raise_(route="triage-team")
        self.resolve()
        self.n1_raise(route="triage-team")
        self.resolve()
        row = self.raise_(route="triage-team")
        self.assertEqual((row["episode"], row["route_channels"]), (3, ["team"]))

    def test_reouverture_n_1_n_emprunte_pas_l_episode_livre_en_etat(self):
        """B #50724 : l'épisode 1, livré sur `team` et gardé dans l'état du
        livreur, ne prête pas ses canaux à l'épisode 2 rouvert par l'ancien
        écrivain sur la même route (canon passé à `other` entre-temps)."""
        notifier = self.deliverer()
        self.raise_(route="triage-team")
        self.pass_(notifier)
        self.assertEqual(self.sent(), [("team", "contoso: triage stalled (q1)")])
        self.resolve()
        self.now += 60
        self.pass_(notifier)
        self.assertEqual(self.sent()[-1], ("team", "contoso: resolved — triage stalled (q1)"))
        t8344._canon(self.root, t8344.ALERTS_BLOCK.replace("[team]", "[other]"))
        self.n1_raise(route="triage-team")
        self.now += 60
        sent = len(self.sender.sent)
        self.pass_(notifier)
        self.assertEqual(self.sender.sent[sent:], [])
        [entry] = notifier.state["active"].values()
        self.assertEqual((entry["alert"]["app_episode"], entry["status"]), (2, "sans_canal"))

    def test_deux_alertes_meme_route_deux_versions_du_canon(self):
        """B #50725 : chaque alerte part sur les canaux de SA levée."""
        notifier = self.deliverer(channels={"team": {"type": "app"},
                                            "other": {"type": "app"}})
        self.raise_(key="a", route="triage-team")
        t8344._canon(self.root, t8344.ALERTS_BLOCK.replace("[team]", "[other]"))
        self.assertEqual(self.raise_(key="b", route="triage-team")["route_channels"],
                         ["other"])
        self.pass_(notifier)
        self.assertEqual(sorted(self.sent()), [("other", "contoso: triage stalled (b)"),
                                               ("team", "contoso: triage stalled (a)")])

    def test_resumes_de_route_par_ensemble_de_canaux_et_reprise(self):
        """B #50727 (cx2) : débit dépassé sur une route, deux versions du canon.
        Chaque ensemble de canaux a son débit et son résumé : rien n'est perdu,
        aucun résumé ne mélange les membres de l'autre ; une reprise depuis
        l'état persisté ne renvoie rien."""
        ncfg = {"channels": {"team": {"type": "app"}, "other": {"type": "app"}},
                "rate_per_minute": 1}
        notifier = self.deliverer(**ncfg)
        self.raise_(key="a", route="triage-team")
        self.raise_(key="b", route="triage-team")
        t8344._canon(self.root, t8344.ALERTS_BLOCK.replace("[team]", "[other]"))
        self.raise_(key="c", route="triage-team")
        self.raise_(key="d", route="triage-team")
        self.pass_(notifier)
        by_channel: dict = {}
        for name, message in self.sender.sent:
            by_channel.setdefault(name, []).append(message.title)
        self.assertEqual(sorted(by_channel), ["other", "team"])
        self.assertIn("contoso: triage stalled (a)", by_channel["team"])
        self.assertIn("contoso: triage stalled (c)", by_channel["other"])
        for name in ("team", "other"):
            self.assertEqual(len(by_channel[name]), 2, by_channel)   # alerte + résumé
        self.assertFalse([line for line in self.logs if "lost" in line], self.logs)
        humans = {e["alert"]["app_key"]: e["human"]
                  for e in notifier.state["active"].values()}
        self.assertEqual(humans, {"a": "route:contoso/triage-team#team",
                                  "b": "route:contoso/triage-team#team",
                                  "c": "route:contoso/triage-team#other",
                                  "d": "route:contoso/triage-team#other"})
        self.assertEqual(sorted(notifier.state["last_summary"]), sorted(set(humans.values())))
        sent = len(self.sender.sent)
        state = json.loads(json.dumps(notifier.state))
        self.now += 120
        self.pass_(notifier.__class__(
            notifier.cfg, notify.parse_config(ncfg), state, sender=self.sender,
            log=self.logs.append, clock=lambda: self.now))
        self.assertEqual(self.sender.sent[sent:], [])

    def test_le_canon_du_livreur_garde_l_identite_de_route(self):
        self.raise_(route="triage-team")
        self.pass_()
        [entry] = self.notifier.state["active"].values()
        self.assertEqual(entry["human"], "route:contoso/triage-team")
        self.assertEqual(app_alerts.split_route("route:contoso/r#team,other"),
                         ("route:contoso/r", ("team", "other")))
        self.assertEqual(app_alerts.route_recipient("route:contoso/r", None), "route:contoso/r")


class AvatarSnapshotTest(_NoCanonCase):
    avatar = True

    def setUp(self) -> None:
        super().setUp()
        registry.upsert(self.db, "bureau", harness="claude", host=self.cfg.host)
        self.db.execute("UPDATE agent_registry SET responsible = %s WHERE name = 'bureau'",
                        (ALICE,))

    def mails(self) -> list:
        return [row["payload"] for row in self.db.query(
            "SELECT payload FROM agent_mailbox WHERE recipient = 'bureau' ORDER BY id")
            if (row["payload"] or {}).get("alert") == app_alerts.ALERT_TYPE]

    def test_avatar_lu_a_la_levee(self):
        self.assertEqual(self.raise_()["avatar"], "bureau")
        notifier = self.deliverer()
        self.assertEqual(avatars.configured(notifier.cfg), {})
        self.pass_(notifier)
        [payload] = self.mails()
        self.assertEqual(payload["avatar"], "bureau")

    def test_avatar_que_le_registre_ne_reconnait_pas(self):
        self.raise_()
        self.db.execute("UPDATE agent_registry SET responsible = 'human:bob'"
                        " WHERE name = 'bureau'")
        self.pass_(self.deliverer())
        self.assertEqual(self.mails(), [])
        self.assertIn("triage queue stalled", self.sender.sent[0][1].body)

    def test_reouverture_n_1_ignore_l_ancien_avatar(self):
        """B N-1 #50707, côté avatar : l'épisode rouvert par l'ancien écrivain
        n'hérite pas de l'avatar lu pour l'épisode précédent."""
        self.assertEqual(self.raise_()["avatar"], "bureau")
        self.resolve()
        self.previous_write(N1_RAISE, (APP, "triage_stalled", "q1", "human:bob", None,
                                       False, "stalled again", "contoso-n1"),
                            added=ADDED_0639)
        [alert] = app_alerts.alerts(self.db)
        self.assertEqual((alert["responsible"], alert["avatar"]), ("human:bob", None))
        self.assertEqual(app_alerts.get(self.db, APP, "triage_stalled", "q1")["avatar"],
                         None)

    def test_pas_d_avatar_pour_une_route(self):
        self.assertIsNone(self.raise_(route="triage-team")["avatar"])


if __name__ == "__main__":
    import unittest
    unittest.main()
