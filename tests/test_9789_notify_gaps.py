# SPDX-License-Identifier: AGPL-3.0-only
"""#9789 (manaty/ameesh#7042) : trois manques de `ameesh notify raise`.

Constat d'IMA (thepackengers/issue-manager-agent#1804) : une levée était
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
        self.assertEqual(self.sent(), [("team", "ima: triage stalled (q1)")])
        self.resolve()
        self.now += 60
        self.pass_(notifier)
        self.assertEqual(self.sent()[-1], ("team", "ima: resolved — triage stalled (q1)"))

    def test_le_canon_du_livreur_prime(self):
        self.raise_(route="triage-team")
        self.db.execute("UPDATE app_alerts SET route_channels = ARRAY['ailleurs']")
        self.pass_()                                    # livreur AVEC canon
        self.assertEqual(self.sent(), [("team", "ima: triage stalled (q1)")])

    def test_levee_n_1_sans_instantane_attend(self):
        self.raise_(route="triage-team")
        self.db.execute("UPDATE app_alerts SET route_channels = NULL")
        notifier = self.deliverer()
        self.pass_(notifier)
        self.assertEqual(self.sender.sent, [])
        [entry] = notifier.state["active"].values()
        self.assertEqual(entry["status"], "sans_canal")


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

    def test_pas_d_avatar_pour_une_route(self):
        self.assertIsNone(self.raise_(route="triage-team")["avatar"])


if __name__ == "__main__":
    import unittest
    unittest.main()
