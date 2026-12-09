# SPDX-License-Identifier: AGPL-3.0-only
"""#9928 : one-shot notices of an application, without an open state.

`ameesh notify raise` models a durable condition: it stays open until
`resolve`, and the condition leaving the open set pushes a `resolved` line.
A deadline digest, a human action or an event is not a condition. These
witnesses cover `ameesh notify send`: the same canonical validation and
refusals as `raise`, one delivery through the same deliverer (avatar, route,
quiet hours, rate limit, retries, ledger), no open alert and no resolution,
and the optional keyed deduplication while pending and after delivery.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from unittest import mock

from ameesh import app_alerts, app_notices, mail, notify, quiet_hours, registry

from . import test_8344_app_alerts as t8344
from .test_8344_app_alerts import ALICE, APP, _PgCase


class _NoticeCase(_PgCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("DELETE FROM app_notices")

    def send_(self, **kwargs):
        if "route" not in kwargs:
            kwargs.setdefault("to", ALICE)
        kwargs.setdefault("text", "3 deadlines due this week")
        return app_notices.send_notice(
            self.db, self.cfg, app=APP, type=kwargs.pop("kind", "triage_stalled"),
            actor="contoso-agent", now=self.now, **kwargs)

    def pending_(self):
        return app_notices.pending(self.db)

    def notices_(self):
        return self.db.query("SELECT id, state, delivered_at, failed_at, text,"
                             " key, recipient, route FROM app_notices ORDER BY id")

    def titles(self):
        return [message.title for _name, message in self.sender.sent]


class SendTest(_NoticeCase):
    def test_send_n_ouvre_aucune_alerte_et_ne_produit_aucune_resolution(self):
        row = self.send_(key="digest")
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["delivered_ts"])
        self.assertEqual(app_alerts.listing(self.db, open_only=False), [])
        self.assertEqual(app_alerts.alerts(self.db), [])
        self.pass_()
        self.assertEqual(self.titles(), ["contoso: notice — triage stalled (digest)"])
        self.assertNotIn("resolved", " ".join(self.titles()))
        self.assertEqual(app_alerts.listing(self.db, open_only=False), [])
        self.assertEqual(self.notifier.state["active"], {})
        [notice] = self.notices_()
        self.assertEqual(notice["state"], "delivered")
        self.assertIsNotNone(notice["delivered_at"])
        # a second pass never re-sends and never resolves
        self.now += 60
        self.pass_()
        self.assertEqual(len(self.sender.sent), 1)
        self.assertNotIn("resolved", " ".join(self.titles()))

    def test_une_livraison_par_avis(self):
        self.send_(key="a")
        self.send_(key="b")
        self.pass_()
        self.assertEqual(sorted(self.titles()),
                         ["contoso: notice — triage stalled (a)",
                          "contoso: notice — triage stalled (b)"])
        self.assertEqual([row["state"] for row in self.notices_()],
                         ["delivered", "delivered"])

    def test_un_redemarrage_ne_renvoie_pas(self):
        self.send_(key="a")
        self.pass_()
        # a new notifier with an empty state still sees the delivered row in
        # the database: no duplicate
        self.pass_(self.make_notifier())
        self.assertEqual(len(self.sender.sent), 1)

    def test_l_avis_entre_au_registre_notified(self):
        self.send_(key="a")
        self.pass_()
        self.assertEqual(len(self.notifier.state["notified"]), 1)

    def test_un_avis_sans_cle_deux_fois_deux_livraisons(self):
        self.send_(text="first")
        self.send_(text="second")
        self.pass_()
        self.assertEqual(len(self.sender.sent), 2)
        self.assertEqual(len(self.notices_()), 2)
        self.assertEqual({row["key"] for row in self.notices_()}, {None})

    def test_le_texte_multi_ligne_est_garde(self):
        row = self.send_(text="due:\n- #1\n- #2")
        self.assertEqual(row["text"], "due:\n- #1\n- #2")
        self.pass_()
        self.assertIn("due:\n- #1\n- #2", self.sender.sent[0][1].body)

    def test_urgence_portee(self):
        self.send_(key="n")
        self.send_(key="u", kind="intake_down")
        self.pass_()
        urgent = {message.title: message.urgent for _name, message in self.sender.sent}
        self.assertEqual(urgent, {"contoso: notice — triage stalled (n)": False,
                                  "contoso: notice — intake down (u)": True})

    def test_route_d_equipe(self):
        row = self.send_(route="triage-team", key=None)
        self.assertEqual((row["route"], row["recipient"]), ("triage-team", None))
        self.pass_()
        self.assertEqual(self.sender.sent[0][0], "team")
        [notice] = self.notices_()
        self.assertEqual(notice["state"], "delivered")


class DedupTest(_NoticeCase):
    def test_meme_cle_pendant_la_fenetre_puis_apres(self):
        self.send_(key="digest")
        self.pass_()
        [first] = self.notices_()
        self.now += 60
        again = self.send_(key="digest")
        self.assertEqual(again["state"], "deduplicated")
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(self.notices_()), 1)
        self.pass_()
        self.assertEqual(len(self.sender.sent), 1)
        # after the window the same key is a new notice
        self.now += int(app_notices.NOTICE_DEDUP_S) + 1
        again = self.send_(key="digest")
        self.assertEqual(again["state"], "queued")
        self.pass_()
        self.assertEqual(len(self.notices_()), 2)
        self.assertEqual(len(self.sender.sent), 2)

    def test_meme_cle_deja_en_attente_ne_cree_pas_de_doublon(self):
        self.assertEqual(self.send_(key="digest")["state"], "queued")
        self.assertEqual(self.send_(key="digest")["state"], "pending")
        self.assertEqual(len(self.notices_()), 1)
        self.pass_()
        self.assertEqual(len(self.sender.sent), 1)

    def test_une_cle_differente_est_un_autre_avis(self):
        self.send_(key="a")
        self.send_(key="b")
        self.pass_()
        self.assertEqual(len(self.notices_()), 2)

    def test_une_cle_sans_texte_est_refusee(self):
        with self.assertRaises(app_alerts.AppAlertRefused) as caught:
            self.send_(key="two\nlines")
        self.assertEqual(caught.exception.code, "bad_key")
        self.assertEqual(self.notices_(), [])

    def test_un_avis_echoue_ne_bloque_pas_la_meme_cle(self):
        sender = FailOnce()
        notifier = self.make_notifier()
        notifier.sender = sender
        self.send_(key="digest")
        self.pass_(notifier)
        [failed] = self.notices_()
        self.assertEqual(failed["state"], "pending")
        self.now += 5
        again = self.send_(key="digest")
        self.assertEqual(again["state"], "pending")   # still pending, not dedup
        self.pass_(notifier)
        self.assertEqual(len(self.notices_()), 1)
        self.assertEqual(self.notices_()[0]["state"], "delivered")


class FlakySender:
    """A channel that fails once, then delivers."""

    def __init__(self):
        self.sent = []
        self.failures = 1

    def send(self, channel, message):
        if self.failures:
            self.failures -= 1
            raise notify.ChannelError("temporary channel failure")
        self.sent.append((channel.name, message))


class FailOnce(FlakySender):
    pass


class RefusalTest(_NoticeCase):
    def test_les_refus_de_raise_sont_les_memes(self):
        cases = {
            "unknown_type": dict(kind="not_declared"),
            "unknown_route": dict(route="nope"),
            "bad_recipient": dict(to="alice"),
            "bad_key": dict(key="two\nlines"),
            "bad_text": dict(text="   "),
        }
        for code, kwargs in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(app_alerts.AppAlertRefused) as caught:
                    self.send_(**kwargs)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(app_alerts.AppAlertRefused) as caught:
            app_notices.send_notice(self.db, self.cfg, app="other", type="x",
                                    text="t", to=ALICE)
        self.assertEqual(caught.exception.code, "unknown_app")
        with self.assertRaises(app_alerts.AppAlertRefused) as caught:
            app_notices.send_notice(self.db, self.cfg, app=APP,
                                    type="triage_stalled", text="t", to=ALICE,
                                    route="triage-team")
        self.assertEqual(caught.exception.code, "bad_recipient")
        self.assertEqual(self.notices_(), [])

    def test_require_live_refuse_sans_ecrire(self):
        with self.assertRaises(app_alerts.AppAlertRefused) as caught:
            self.send_(require_live=True)
        self.assertEqual(caught.exception.code, "no_live_deliverer")
        self.assertEqual(self.notices_(), [])

    def test_sans_live_l_avis_est_ecrit_et_le_dit(self):
        row = self.send_()
        self.assertIs(row["deliverer"]["live"], False)


class RetryTest(_NoticeCase):
    def test_une_panne_temporaire_est_reprise_au_passage_suivant(self):
        sender = FlakySender()
        notifier = self.make_notifier()
        notifier.sender = sender
        self.send_(key="a")
        self.pass_(notifier)
        self.assertEqual(sender.sent, [])
        [notice] = self.notices_()
        self.assertEqual(notice["state"], "pending")
        self.now += 60
        self.pass_(notifier)
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(self.notices_()[0]["state"], "delivered")

    def test_les_reprises_epuisees_ferment_l_avis_sans_resolution(self):
        sender = FlakySender()
        sender.failures = 100
        notifier = self.make_notifier(
            ncfg=self.notify_config(max_attempts=1))
        notifier.sender = sender
        self.send_(key="a")
        self.pass_(notifier)
        [notice] = self.notices_()
        self.assertEqual(notice["state"], "failed")
        self.assertIsNotNone(notice["failed_at"])
        self.assertEqual(self.sender.sent, [])
        self.assertNotIn("resolved", " ".join(self.logs))


class QuietTest(_NoticeCase):
    def setUp(self) -> None:
        super().setUp()
        self.quiet = True
        state = quiet_hours.State(
            active=True, window=quiet_hours.Window("22:00", "07:00"),
            timezone="UTC", source="test",
            ends_at=datetime.fromtimestamp(self.now + 3600, timezone.utc))
        self.quiet_state = state
        self.notifier._quiet_state = lambda human, now: (
            self.quiet_state if self.quiet else quiet_hours.State(
                active=False, source="test"))

    def test_non_urgent_retenu_puis_resume_a_la_sortie(self):
        self.send_(key="digest")
        self.pass_()
        self.assertEqual(self.sender.sent, [])
        [entry] = self.notifier.state["notices"].values()
        self.assertEqual(entry["status"], "resumee")
        self.assertEqual(self.notices_()[0]["state"], "pending")
        # the window closes: the summary carries the notice
        self.quiet = False
        self.now += 3600
        self.pass_()
        self.assertEqual(len(self.sender.sent), 1)
        self.assertIn("held during quiet hours", self.sender.sent[0][1].title)
        self.assertIn("app_notice", self.sender.sent[0][1].body)
        self.assertEqual(self.notices_()[0]["state"], "delivered")
        self.assertNotIn("resolved", " ".join(self.titles()))

    def test_urgent_traverse_la_fenetre(self):
        self.send_(key="u", kind="intake_down")
        self.pass_()
        self.assertEqual(self.titles(), ["contoso: notice — intake down (u)"])
        self.assertEqual(self.notices_()[0]["state"], "delivered")


class RateTest(_NoticeCase):
    def test_la_limite_par_humain_resume_et_livre_l_avis(self):
        notifier = self.make_notifier(ncfg=self.notify_config(rate_per_minute=1))
        self.send_(key="a")
        self.send_(key="b")
        self.pass_(notifier)
        self.assertEqual(len([title for title in self.titles()
                              if title.startswith("contoso: notice")]), 1)
        self.assertIn("app_notice", " ".join(
            message.body for _name, message in self.sender.sent))
        self.assertEqual([row["state"] for row in self.notices_()],
                         ["delivered", "delivered"])


class AvatarTest(_NoticeCase):
    avatar = True

    def setUp(self) -> None:
        super().setUp()
        registry.upsert(self.db, "bureau", harness="claude", host=self.cfg.host)
        self.assertIsNotNone(registry.claim(self.db, "bureau", "runner-9928", 3600))

    def mails(self) -> list:
        return [row["payload"] for row in self.db.query(
            "SELECT payload FROM agent_mailbox WHERE recipient = 'bureau' ORDER BY id")
            if (row["payload"] or {}).get("notice")]

    def test_avatar_pour_to_et_livraison_marquee_une_fois(self):
        self.send_(key="a")
        self.pass_()
        [payload] = self.mails()
        self.assertTrue(payload["notice"])
        self.assertEqual((payload["app"], payload["notice_id"]),
                         (APP, self.notices_()[0]["id"]))
        self.assertEqual(self.notices_()[0]["state"], "delivered")
        self.assertEqual(self.sender.sent, [])  # #10102: no signal yet
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 3600.0):
            self.now += notify.AVATAR_SIGNAL_S + 1
            self.pass_()
        self.assertEqual(len(self.sender.sent), 1)      # the signal only
        self.assertNotIn("deadlines", self.sender.sent[0][1].body)

    def test_une_route_n_a_pas_d_avatar(self):
        self.send_(route="triage-team")
        self.pass_()
        self.assertEqual(self.mails(), [])
        self.assertEqual(self.sender.sent[0][0], "team")

    def test_avatar_non_lu_replie_apres_le_delai_une_seule_fois(self):
        """#9928 (relecture cx2/auditeur) : le dépôt ne vaut pas lecture."""
        self.send_(key="a")
        self.pass_()
        self.assertEqual(len(self.mails()), 1)
        [entry] = self.notifier.state["notices"].values()
        self.assertEqual(entry["status"], "avatar")
        signal = len(self.sender.sent)                 # le signal court seul
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 60.0):
            self.now += 61.0
            self.pass_()
        self.assertEqual(len(self.sender.sent), signal + 1)
        self.assertIn("deadlines", self.sender.sent[-1][1].body)
        self.assertEqual(self.notifier.state["notices"], {})
        self.assertEqual(self.notices_()[0]["state"], "delivered")
        # une passe plus tard : rien de plus, ni dépôt ni repli
        self.now += 61.0
        self.pass_()
        self.assertEqual(len(self.sender.sent), signal + 1)
        self.assertEqual(len(self.mails()), 1)

    def test_avatar_non_lu_replie_apres_redemarrage(self):
        self.send_(key="a")
        self.pass_()
        self.assertEqual(len(self.mails()), 1)
        state = copy.deepcopy(self.notifier.state)
        restarted = self.make_notifier(state=state)
        signal = len(self.sender.sent)
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 60.0):
            self.now += 61.0
            self.pass_(restarted)
        self.assertEqual(len(self.mails()), 1)          # pas de second dépôt
        self.assertEqual(len(self.sender.sent), signal + 1)
        self.assertIn("deadlines", self.sender.sent[-1][1].body)
        self.assertEqual(restarted.state["notices"], {})

    def test_avatar_lecture_clot_le_suivi_sans_repli(self):
        self.send_(key="a")
        self.pass_()
        [entry] = self.notifier.state["notices"].values()
        self.assertTrue(mail.mark_delivered(self.db, [entry["avatar_mail_id"]]))
        signal = len(self.sender.sent)
        with mock.patch.object(notify, "AVATAR_FALLBACK_S", 60.0):
            self.now += 61.0
            self.pass_()
        self.assertEqual(len(self.sender.sent), signal)  # pas de repli
        self.assertEqual(self.notifier.state["notices"], {})
        self.assertEqual(self.notices_()[0]["state"], "delivered")


class ListTest(_NoticeCase):
    run_cli = t8344.CliTest.run_cli

    def test_notify_list_ne_montre_pas_un_avis_comme_alerte(self):
        self.send_(key="a")
        self.pass_()
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])


class CliTest(_NoticeCase):
    run_cli = t8344.CliTest.run_cli

    def test_envoyer_lister_et_refuser(self):
        base = ("send", "--app", APP, "--type", "triage_stalled", "--key", "q1",
                "--to", ALICE, "--text", "deadline digest")
        code, out, _ = self.run_cli(*base)
        self.assertEqual(code, 0)
        self.assertIn("queued", out)
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(json.loads(out), [])
        self.pass_()
        code, out, err = self.run_cli(*base, "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "deduplicated")
        code, _, err = self.run_cli("send", "--app", APP, "--type", "unknown",
                                    "--to", ALICE, "--text", "t")
        self.assertEqual(code, 2)
        self.assertIn("unknown_type", err)

    def test_require_live_et_avertissement(self):
        base = ("send", "--app", APP, "--type", "triage_stalled",
                "--to", ALICE, "--text", "digest")
        code, _, err = self.run_cli(*base, "--require-live")
        self.assertEqual(code, 2)
        self.assertIn("no_live_deliverer", err)
        code, out, err = self.run_cli(*base, "--json")
        self.assertEqual(code, 0)
        self.assertIs(json.loads(out)["deliverer"]["live"], False)
        self.assertIn("warning: no live `ameesh notify` covers human:alice", err)


if __name__ == "__main__":
    import unittest
    unittest.main()
