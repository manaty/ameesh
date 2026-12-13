# SPDX-License-Identifier: AGPL-3.0-only
"""#10396 — R2 : clé de cause bornée et version installée des alertes.

Témoins du lot : clé stable pour une même cause, bornée, sans donnée brute ;
hôte sans version connue = inconnu ; l'adaptateur d'alerte transmet les champs
nouveaux ; un reçu N-1 (sans ces champs) reste lisible ; U4 corrèle la version
à l'hôte émetteur. R2 ne crée aucun lot et ne répare rien.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ameesh import (events, exploitation, host_capacity_alerts, notify,
                    process_identity, repair_signals)

from .test_6323_repair_report_raccord import (END, KEY, SHA, active, alert_row,
                                               build, capability)


def alert(**changes):
    values = {"type": "auth_blocked", "host": "ameesh-agents-3",
              "harness": "codex", "account": "primaire", "agent": "mty-a",
              "since": 1797050337.0, "detail": "SECRET-DETAIL"}
    values.update(changes)
    return values


class CauseKeyTest(unittest.TestCase):
    """La clé vient du type et du sujet, pas de l'épisode ni du texte."""

    def test_same_cause_is_stable_across_episode_fields(self):
        first = alert()
        second = alert(since=1797059999.0, detail="autre texte",
                       value=12, threshold=1)
        self.assertEqual(exploitation.alert_cause_key(first),
                         exploitation.alert_cause_key(second))
        self.assertEqual(exploitation.alert_cause_key(first),
                         "auth_blocked:ameesh-agents-3:codex:primaire")

    def test_episode_timestamp_is_not_a_cause(self):
        first = alert(type="mail_undeliverable", since=1796502398.0,
                      agent="a", host="h", reason="arrete")
        second = dict(first, since=1796509999.0)
        key = exploitation.alert_cause_key(first)
        self.assertEqual(key, exploitation.alert_cause_key(second))
        self.assertNotIn("1796502398", key)
        self.assertIn("mail_undeliverable", key)
        self.assertIn("arrete", key)

    def test_no_raw_data_enters_the_key(self):
        key = exploitation.alert_cause_key({
            "type": "orphan_resource", "agent": "agent-x", "host": "host-1",
            "path": "/home/ameesh/SECRET-PATH",
            "reason": "free text with spaces and a SECRET",
            "detail": "SECRET-DETAIL", "title": "SECRET-TITLE"})
        for marker in ("SECRET", "/home", "free text", " "):
            self.assertNotIn(marker, key)
        self.assertEqual(key, "orphan_resource:agent-x:host-1")

    def test_urls_and_query_strings_do_not_carry_a_secret(self):
        # une clé d'alerte qui contient une URL (source de relevé) ne doit
        # pas recopier ses paramètres, où peut vivre un jeton de lecture.
        key = exploitation.alert_cause_key({
            "type": "fingerprints_source_failing", "project": "ameesh",
            "url": "https://example.test/releve?token=SECRET-TOKEN",
            "since": 1796502398.0})
        for marker in ("SECRET", "token", "example.test"):
            self.assertNotIn(marker, key)
        self.assertEqual(key, "fingerprints_source_failing:ameesh")

    def test_type_alone_is_a_bounded_cause(self):
        self.assertEqual(
            exploitation.alert_cause_key({"type": "github_quota_low"}),
            "github_quota_low")

    def test_an_alert_without_type_has_no_key(self):
        self.assertEqual(exploitation.alert_cause_key({}), "")
        self.assertEqual(exploitation.alert_cause_key({"type": "a:b"}), "")

    def test_normalizer_bounds_a_long_subject(self):
        parts = ["part-%02d-%s" % (index, "x" * 24) for index in range(12)]
        key = repair_signals.cause_key("alert_type", parts)
        self.assertLessEqual(len(key), repair_signals.MAX_CAUSE)
        self.assertTrue(key.startswith("alert_type:"))
        # le digest garde la distinction de deux sujets différents
        other = repair_signals.cause_key("alert_type", parts[:-1] + ["y" * 30])
        self.assertNotEqual(key, other)

    def test_the_type_is_normalized(self):
        self.assertEqual(
            repair_signals.cause_key(" Auth_Blocked ", ["host"]),
            "auth_blocked:host")


class AnnotateTest(unittest.TestCase):
    """Le producteur joint les deux champs, sans écraser un producteur qui sait."""

    def test_every_alert_receives_cause_and_installed_version(self):
        alerts = [alert(), {"type": "github_quota_low"}]
        out = exploitation.annotate_alerts(
            alerts, installed_version="abc1234", emitter_host="host-1")
        self.assertEqual(out[0]["cause_key"],
                         "auth_blocked:ameesh-agents-3:codex:primaire")
        self.assertEqual(out[0]["observed_version"], "abc1234")
        self.assertEqual(out[0]["emitter_host"], "host-1")
        self.assertEqual(out[1]["cause_key"], "github_quota_low")

    def test_producer_values_are_preserved(self):
        given = alert(cause_key="producer:cause", observed_version="deadbee",
                      emitter_host="producer-host")
        out = exploitation.annotate_alerts(
            [given], installed_version="abc1234", emitter_host="host-1")
        self.assertEqual(out[0]["cause_key"], "producer:cause")
        self.assertEqual(out[0]["observed_version"], "deadbee")
        self.assertEqual(out[0]["emitter_host"], "producer-host")

    def test_unknown_installed_version_stays_unknown(self):
        with mock.patch.object(process_identity, "installed_commit",
                               return_value=""):
            out = exploitation.annotate_alerts(
                [{"type": "github_quota_low"}], emitter_host="host-1")
        self.assertEqual(out[0]["observed_version"], "")
        self.assertNotIn("unknown", out[0]["observed_version"])


class AlertAdapterTest(unittest.TestCase):
    """U2 transmet les champs de l'alerte, sans schéma nouveau."""

    def signal(self, payload):
        return repair_signals.from_alert(
            payload, project="ameesh", environment="staging",
            received_at="2026-12-13T03:00:00Z")

    def test_adapter_transmits_producer_fields(self):
        signal = self.signal({
            "schema": "ameesh-alert/1", "key": KEY, "project": "ameesh",
            "cause_key": "auth_blocked:host-1:codex:primaire",
            "observed_version": "abc1234"})
        record = signal.record()
        self.assertEqual(record["cause_key"],
                         "auth_blocked:host-1:codex:primaire")
        self.assertEqual(record["observed_version"], "abc1234")
        self.assertEqual(repair_signals.from_record(record), signal)

    def test_n_minus_one_alert_is_still_unknown_not_invented(self):
        signal = self.signal({"schema": "ameesh-alert/1", "key": KEY,
                              "project": "ameesh"})
        record = signal.record()
        self.assertEqual(record["cause_key"], "")
        self.assertEqual(record["observed_version"], "")

    def test_identity_does_not_depend_on_the_new_fields(self):
        bare = self.signal({"schema": "ameesh-alert/1", "key": KEY,
                            "project": "ameesh"})
        filled = self.signal({"schema": "ameesh-alert/1", "key": KEY,
                              "project": "ameesh", "cause_key": "c",
                              "observed_version": "abc1234"})
        self.assertEqual(bare.id, filled.id)
        self.assertEqual(bare.native_id, filled.native_id)

    def test_an_invalid_cause_is_refused_without_echoing_it(self):
        with self.assertRaises(repair_signals.SignalError) as caught:
            self.signal({"schema": "ameesh-alert/1", "key": KEY,
                         "project": "ameesh",
                         "cause_key": "bad\nvalue SECRET"})
        self.assertNotIn("SECRET", str(caught.exception))


class FakeNotifier:
    """Le strict nécessaire de `Notifier._event`, sans base ni livraison."""

    dry_run = False

    def _effects_open(self):
        return True

    def log(self, text):
        raise AssertionError(text)


class EventForwardingTest(unittest.TestCase):
    """Les deux écrivains d'`alert.raised` recopient les champs."""

    def test_notify_event_carries_cause_version_and_emitter(self):
        payload = alert(cause_key="auth_blocked:h:codex",
                        observed_version="abc1234", emitter_host="host-1")
        with mock.patch.object(events, "record") as record:
            notify.Notifier._event(FakeNotifier(), object(), "alert.raised",
                                   "alert-key", payload)
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["cause_key"], "auth_blocked:h:codex")
        self.assertEqual(kwargs["observed_version"], "abc1234")
        self.assertEqual(kwargs["emitter_host"], "host-1")

    def test_notify_event_omits_unknown_values(self):
        payload = alert(cause_key="", observed_version="", emitter_host="")
        with mock.patch.object(events, "record") as record:
            notify.Notifier._event(FakeNotifier(), object(), "alert.raised",
                                   "alert-key", payload)
        kwargs = record.call_args.kwargs
        for name in ("cause_key", "observed_version", "emitter_host"):
            self.assertNotIn(name, kwargs)

    def test_capacity_journal_carries_the_same_fields(self):
        data = host_capacity_alerts._event_data({
            "type": "host_idle_reserved", "host": "h", "since": 1.0,
            "cause_key": "host_idle_reserved:h",
            "observed_version": "abc1234", "emitter_host": "host-1"})
        self.assertEqual(data["cause_key"], "host_idle_reserved:h")
        self.assertEqual(data["observed_version"], "abc1234")
        self.assertEqual(data["emitter_host"], "host-1")


class ReportRaccordTest(unittest.TestCase):
    """A1 lit la clé et A4 corrèle la version à l'hôte émetteur."""

    def test_report_reads_cause_key_and_emitter_version(self):
        row = alert_row(cle_cause="auth_blocked:h:codex",
                        hote="subject-host", hote_emetteur="emitter-host",
                        version_observee=SHA)
        report = build(signal_alerts=[row],
                       active=active(SHA, host="emitter-host"))
        a1 = capability(report, "A1")["counters"]
        self.assertEqual(a1["signaux_sans_cle_cause"], 0)
        self.assertEqual(a1["signaux_sans_version_observee"], 0)
        a4 = capability(report, "A4")["counters"]
        self.assertEqual(a4["correlations_par_verdict"], {"version-active": 1})
        self.assertEqual(a4["correlations_inconnues"], 0)

    def test_emitter_host_is_the_correlation_scope(self):
        row = alert_row(cle_cause="auth_blocked:h:codex",
                        hote="subject-host", hote_emetteur="emitter-host",
                        version_observee=SHA)
        # seule la version du sujet est attestée : l'hôte émetteur, lui, n'a
        # aucune preuve ; U4 ne doit pas emprunter l'attestation du sujet.
        report = build(signal_alerts=[row],
                       active=active(SHA, host="subject-host"))
        a4 = capability(report, "A4")["counters"]
        self.assertEqual(a4["correlations_inconnues"], 1)
        self.assertNotIn("version-active", a4["correlations_par_verdict"])

    def test_n_minus_one_row_stays_unknown(self):
        report = build(signal_alerts=[alert_row()], active=active(SHA))
        a1 = capability(report, "A1")["counters"]
        self.assertEqual(a1["signaux_sans_cle_cause"], 1)
        self.assertEqual(a1["signaux_sans_version_observee"], 1)


if __name__ == "__main__":
    unittest.main()
