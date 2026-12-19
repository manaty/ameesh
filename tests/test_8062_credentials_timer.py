# SPDX-License-Identifier: AGPL-3.0-only
"""#8062 — échéances d'identifiants muettes sur le mesh.

Quatre pièces, sans hôte réel (le trigger 0604 est rejoué sur le banc) :

* `credential_probe_stale` : une alerte par (hôte, harnais, compte) dont le
  dernier relevé de `credential_health` dépasse trois périodes de la sonde
  (30 min) ; la relecture d'une même clé ne refait pas un courrier ;
* le battement de la sonde : un échec maintenu (`kept_failure`) est relu à
  chaque passage et `checked_at` est touché, sinon la paire paraîtrait muette
  alors que la sonde tourne (`Credentials.touch`) ;
* le trigger 0604 : il date la sonde d'un écrivain N-1 depuis `checked_at`,
  préserve la date à travers les écritures `turn`, et n'invente pas de date
  pour un report `failing` N-1 (un échec maintenu n'écrit rien) ; pendant la
  fenêtre bornée qui suit la migration, une ligne en échec sans battement
  est lue comme la transition N-1 (`credential_failing` la nomme) ; après,
  le silence est nommé et l'alerte persiste jusqu'à un relevé ;
* l'installation et le contrôle : la mise à jour d'hôte pose et active
  `ameesh-credentials.timer` (unité utilisateur sur une VM ou le poste, unité
  système sur le serveur), et `ameesh doctor` la vérifie (KO si absente ou
  arrêtée) — le silence ne doit plus être vert.
"""
from __future__ import annotations

import datetime
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ameesh import exploitation, hostcheck, migrations, notify, sentinel
from ameesh.storage.postgres.credentials import Credentials

from . import support  # noqa: F401 — isole l'environnement agent de l'hôte
from .support import PgTestCase

NOW = 1_800_000_000.0
PERIOD = sentinel.PERIOD_S
LIMIT = PERIOD * sentinel.PROBE_SILENCE_PERIODS
ROOT = Path(__file__).resolve().parents[1]


def _db_time(offset: float = 0.0) -> datetime.datetime:
    """Horodatage du banc, relatif à l'instant réel, sans jour calendaire."""
    return datetime.datetime.fromtimestamp(time.time() + offset,
                                        datetime.timezone.utc)


class CredentialProbeAlertsTest(unittest.TestCase):
    def _alerts(self, rows, now=NOW, cfg=None, hosts=(),
                transition_at=NOW - exploitation.PROBE_N1_TRANSITION_S - 1):
        creds = mock.Mock()
        creds.listing.return_value = rows
        creds.probe_transition.return_value = transition_at
        store = SimpleNamespace(
            credentials=creds,
            hosts=SimpleNamespace(current=mock.Mock(return_value=list(hosts))))
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            return exploitation._credential_probe_alerts(object(), now, cfg)

    def _row(self, **kw):
        row = {"host": "h1", "harness": "claude", "account": "a", "state": "healthy",
               "reason": "", "source": "sentinel", "checked_ts": NOW - 60,
               "probed_ts": NOW - 60, "probe_missing_ts": None,
               "failing_since_ts": None, "expires_ts": None}
        row.update(kw)
        return row

    def test_a_stale_pair_alerts_once_per_profile(self):
        # #10831 : la clé de l'alerte est celle de l'enregistrement des
        # sondes (hôte, harnais, compte) ; un profil ne masque pas l'autre.
        stale = NOW - LIMIT - 5
        alerts = self._alerts([self._row(account="a", probed_ts=stale,
                                         checked_ts=stale),
                               self._row(account="b", probed_ts=stale - 10,
                                         checked_ts=stale - 10)])
        by_account = {alert["account"]: alert for alert in alerts}
        self.assertEqual(sorted(by_account), ["a", "b"])
        alert = by_account["a"]
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual((alert["host"], alert["harness"]), ("h1", "claude"))
        self.assertEqual(alert["account"], "a")
        self.assertEqual(alert["since"], stale)           # le plus récent du profil
        self.assertEqual(alert["threshold"], LIMIT)
        self.assertGreaterEqual(alert["value"], LIMIT)
        self.assertIn("claude/a", alert["detail"])
        self.assertIn("ameesh-credentials.timer", alert["detail"])
        self.assertIn("deploy/mise-a-jour", alert["detail"])
        self.assertNotEqual(exploitation.alert_key(by_account["a"]),
                            exploitation.alert_key(by_account["b"]))

    def test_one_fresh_account_does_not_vouch_for_another_profile(self):
        # #10831 : un profil frais ne cache plus un autre profil muet.
        [alert] = self._alerts([
            self._row(account="a", probed_ts=NOW - LIMIT - 5,
                      checked_ts=NOW - LIMIT - 5),
            self._row(account="b", probed_ts=NOW - 60, checked_ts=NOW - 60),
        ])
        self.assertEqual(alert["account"], "a")

    def test_a_probe_skipped_row_does_not_alert(self):
        # #10831 : un harnais/profil que la sentinelle ne sonde pas sur cet
        # hôte (binaire absent, outil hors `probes`, profil retiré) est marqué
        # `probe_skipped` ; sa date ancienne ne prouve pas un arrêt.
        stale = NOW - LIMIT - 5
        self.assertEqual(self._alerts([
            self._row(account="a", probed_ts=stale, checked_ts=stale,
                      probe_skipped=True),
            self._row(harness="gh", account="", probed_ts=None,
                      probe_missing_ts=stale, checked_ts=stale,
                      probe_skipped=True),
        ]), [])

    def test_the_limit_is_three_probe_periods(self):
        [alert] = self._alerts([self._row(probed_ts=NOW - LIMIT,
                                          checked_ts=NOW - LIMIT)])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(self._alerts([self._row(probed_ts=NOW - LIMIT + 1,
                                                 checked_ts=NOW - LIMIT + 1)]), [])

    def test_relay_harnesses_are_not_periodic_readings(self):
        # `deepseek` n'écrit une ligne qu'à la récupération d'une clé : son
        # ancienneté ne prouve pas que la sonde s'est tue.
        self.assertEqual(self._alerts([self._row(harness="deepseek",
                                                 probed_ts=NOW - 30 * 86400)]), [])

    def test_an_n1_sentinel_write_without_probed_at_is_a_heartbeat(self):
        # 0604 peut être appliquée avant le code qui écrit probed_at : la
        # sonde N-1 écrit checked_at et source=sentinel, c'est une lecture.
        self.assertEqual(self._alerts([self._row(probed_ts=None,
                                                 checked_ts=NOW - 60)]), [])

    def test_an_n1_sentinel_write_wins_over_an_older_probe_date(self):
        # Une lecture N-1 (`checked_at`) plus récente qu'un `probed_at`
        # antérieur est le vrai battement ; le maximum des deux compte.
        self.assertEqual(self._alerts([self._row(
            probed_ts=NOW - 2 * LIMIT, checked_ts=NOW - 60)]), [])

    def test_an_n1_sentinel_silence_still_alerts(self):
        # La compatibilité n'éteint pas la garde : sans écriture récente de
        # sonde, l'alerte reste.
        [alert] = self._alerts([self._row(probed_ts=None,
                                          checked_ts=NOW - LIMIT - 5)])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], NOW - LIMIT - 5)

    def test_turn_failures_do_not_refresh_the_probe_heartbeat(self):
        # #8042/#8062 B : `Credentials.report(source='turn')` écrit aussi
        # checked_at ; des échecs de tour répétés ne doivent pas masquer une
        # sonde arrêtée.
        stale = NOW - LIMIT - 5
        row = self._row(source="turn", state="failing",
                        checked_ts=NOW - 60, probed_ts=stale)
        [alert] = self._alerts([row])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], stale)
        # Pendant la transition N-1, la ligne est lue comme un échec maintenu
        # (fenêtre bornée) ; l'alerte revient et persiste après la fenêtre.
        self.assertEqual(self._alerts([row], transition_at=NOW - 60), [])
        [later] = self._alerts([row], now=NOW + 3600)
        self.assertEqual(later["type"], "credential_probe_stale")
        self.assertGreater(later["value"], alert["value"])

    def test_a_fresh_probe_survives_a_turn_write_on_the_same_row(self):
        # #230300 : un seul compte, sondé il y a une minute, puis un échec
        # source=turn sur la même ligne : la date de sonde reste, aucune
        # alerte avant trois périodes.
        self.assertEqual(self._alerts([self._row(
            source="turn", state="failing", probed_ts=NOW - 60,
            checked_ts=NOW - 5)]), [])

    def test_a_failing_row_without_a_probe_date_is_quiet_during_the_transition(self):
        # #45274 : un échec maintenu N-1 ne fait aucun report et `annotate`
        # ne touche pas checked_at ; sans date de sonde, la ligne est déjà
        # nommée par `credential_failing` pendant la transition bornée.
        for source in ("turn", "sentinel"):
            with self.subTest(source=source):
                row = self._row(source=source, state="failing", probed_ts=None,
                                probe_missing_ts=NOW - 2 * 3600,
                                checked_ts=NOW - 60)
                self.assertEqual(
                    self._alerts([row], transition_at=NOW - 60), [])

    def test_a_failing_row_without_a_probe_date_alerts_after_the_transition(self):
        # La transition est bornée : après elle, une sonde qui ne date plus
        # l'échec est un vrai silence, et l'alerte persiste.
        row = self._row(source="turn", state="failing", probed_ts=None,
                        probe_missing_ts=NOW - 2 * 3600, checked_ts=NOW - 60)
        [alert] = self._alerts([row])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], NOW - 2 * 3600)
        self.assertIn("no probe reading", alert["detail"])
        [later] = self._alerts([row], now=NOW + 6 * 3600)
        self.assertEqual(later["type"], "credential_probe_stale")
        self.assertGreater(later["value"], alert["value"])

    def test_a_static_failing_row_is_quiet_during_the_transition(self):
        # #45274 : la sonde N-1 active garde l'échec sans écrire ; la ligne a
        # cessé de bouger (dernier écrivain : l'échec, il y a plus de trois
        # périodes). La date de sonde antérieure n'est pas un battement.
        row = self._row(source="turn", state="failing",
                        probed_ts=NOW - 2 * LIMIT,
                        checked_ts=NOW - LIMIT - 5)
        self.assertEqual(self._alerts([row], transition_at=NOW - 60), [])

    def test_a_static_failing_row_alerts_after_the_transition(self):
        # Passé la fenêtre bornée, le même silence est nommé et le reste :
        # aucune reprise de sonde ne le fait disparaître.
        row = self._row(source="turn", state="failing",
                        probed_ts=NOW - 2 * LIMIT,
                        checked_ts=NOW - LIMIT - 5)
        [alert] = self._alerts([row])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], NOW - 2 * LIMIT)
        [later] = self._alerts([row], now=NOW + 3600)
        self.assertEqual(later["type"], "credential_probe_stale")
        self.assertGreater(later["value"], alert["value"])

    def test_a_new_sentinel_heartbeat_on_a_failing_row_ages(self):
        # Une sonde nouvelle (`touch`) écrit les deux dates ; si elle s'arrête,
        # la ligne ne bouge plus mais la date est bien un relevé de sonde.
        stale = NOW - LIMIT - 5
        [alert] = self._alerts([self._row(state="failing", probed_ts=stale,
                                          checked_ts=stale)])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], stale)

    def test_a_failing_row_does_not_hide_a_stale_healthy_sibling(self):
        # La ligne en échec est écartée, pas la paire : un autre compte sain
        # sans relevé prouve toujours que la minuterie s'est tue.
        rows = [
            self._row(account="a", source="turn", state="failing",
                      probed_ts=None, probe_missing_ts=NOW - 5,
                      checked_ts=NOW - 5),
            self._row(account="b", state="healthy", probed_ts=NOW - LIMIT - 5,
                      checked_ts=NOW - LIMIT - 5),
        ]
        [alert] = self._alerts(rows)
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], NOW - LIMIT - 5)

    def test_a_pair_without_a_probe_is_not_named_immediately(self):
        # Une paire jamais sondée reçoit une ancre à la première écriture ;
        # elle n'est pas nommée « jamais sondée » dans la foulée.
        self.assertEqual(self._alerts([self._row(
            source="manual", probed_ts=None, probe_missing_ts=NOW - 60,
            checked_ts=NOW - 5)]), [])

    def test_a_pair_without_a_probe_is_named_once_the_anchor_is_old(self):
        row = self._row(source="manual", probed_ts=None,
                        probe_missing_ts=NOW - 60, checked_ts=NOW - 5)
        [alert] = self._alerts([row], now=NOW + LIMIT)
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], NOW - 60)
        self.assertIn("no probe reading", alert["detail"])

    def test_repeated_writes_do_not_move_the_missing_probe_anchor(self):
        # #230332 : une paire jamais sondée dont les écritures se répètent ne
        # doit pas repousser indéfiniment l'alerte ; seule l'ancre compte.
        row = self._row(source="manual", probed_ts=None,
                        probe_missing_ts=NOW - 2 * 3600, checked_ts=NOW - 5)
        [alert] = self._alerts([row])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], NOW - 2 * 3600)
        self.assertIn("no probe reading", alert["detail"])

    def test_an_n1_probe_date_survives_a_later_turn_write(self):
        # #230332, le rejeu exact : sonde N-1 il y a 2 h (le trigger 0604 la
        # date depuis checked_at), puis un turn il y a 1 min. La date de sonde
        # reste celle d'il y a 2 h et l'alerte part sans attendre un silence.
        stale = NOW - 2 * 3600
        [alert] = self._alerts([self._row(source="turn", state="failing",
                                          probed_ts=stale,
                                          checked_ts=NOW - 60)])
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertEqual(alert["since"], stale)
        self.assertIn("last reading", alert["detail"])

    def test_a_pre_migration_row_gets_a_grace(self):
        # Ligne existante sans date de sonde au moment de 0604 : l'ancre est
        # l'instant de la migration, pas le checked_at ancien de la ligne.
        row = self._row(source="manual", probed_ts=None,
                        probe_missing_ts=NOW - 5, checked_ts=NOW - 3 * 3600)
        self.assertEqual(self._alerts([row]), [])
        [alert] = self._alerts([row], now=NOW + LIMIT)
        self.assertEqual(alert["since"], NOW - 5)

    def test_alert_identity_stays_stable_while_the_silence_grows(self):
        row = self._row(probed_ts=NOW - LIMIT - 5, checked_ts=NOW - LIMIT - 5)
        first = self._alerts([row])[0]
        later = self._alerts([row], now=NOW + 4 * PERIOD)[0]
        self.assertEqual(exploitation.alert_key(first), exploitation.alert_key(later))
        other = self._alerts([self._row(harness="codex",
                                        probed_ts=row["probed_ts"],
                                        checked_ts=row["checked_ts"])])[0]
        self.assertNotEqual(exploitation.alert_key(first), exploitation.alert_key(other))

    def test_the_type_is_declared_pushed_and_labelled(self):
        self.assertIn("credential_probe_stale", exploitation.ALERT_TYPES)
        self.assertIn("credential_probe_stale", notify.DEFAULT_TYPES)
        self.assertIn("credential_probe_stale", notify.TYPE_LABELS)

    def test_an_unreadable_listing_does_not_hide_the_other_families(self):
        from ameesh import db as db_mod
        creds = mock.Mock()
        creds.listing.side_effect = db_mod.DbError("gone")
        with mock.patch.object(exploitation.storage, "of",
                               return_value=SimpleNamespace(credentials=creds)):
            self.assertEqual(exploitation._credential_probe_alerts(object(), NOW), [])
        creds.listing.side_effect = db_mod.Unavailable("down")
        with mock.patch.object(exploitation.storage, "of",
                               return_value=SimpleNamespace(credentials=creds)):
            with self.assertRaises(db_mod.Unavailable):
                exploitation._credential_probe_alerts(object(), NOW)


def _canon(**policy):
    card = SimpleNamespace(policy=SimpleNamespace(**policy))
    return SimpleNamespace(id="c", host=lambda _name: card)


class QuietHostsTest(unittest.TestCase):
    """#5207 × #8062 : un poste éteint (`intermittent`) ou un hôte retiré
    (`max_agents: 0`) ne fait pas pousser une alerte de sonde muette."""

    HOST = "pc-smichea"
    OFF = {"host": HOST, "sampled_ts": NOW - 4 * 86400}
    ON = {"host": HOST, "sampled_ts": NOW - 30}

    def _quiet(self, policy, readings, controls=()):
        store = SimpleNamespace(
            hosts=SimpleNamespace(
                current=mock.Mock(return_value=list(readings))),
            host_lifecycle=SimpleNamespace(
                listing=mock.Mock(return_value=list(controls))))
        with mock.patch("ameesh.canon.load_configured",
                        return_value=[_canon(**policy)]), \
                mock.patch.object(exploitation, "host_unsampled_after_s",
                                  return_value=3600), \
                mock.patch.object(exploitation.storage, "of", return_value=store):
            return exploitation._probe_quiet_hosts(
                SimpleNamespace(), object(), {self.HOST}, NOW)

    def test_an_intermittent_host_off_is_quiet(self):
        self.assertEqual(self._quiet({"intermittent": True, "max_agents": 27},
                                     [self.OFF]), {self.HOST})

    def test_a_purged_reading_changes_nothing(self):
        self.assertEqual(self._quiet({"intermittent": True, "max_agents": 27},
                                     []), {self.HOST})

    def test_its_probe_alerts_come_back_when_it_is_on(self):
        self.assertEqual(self._quiet({"intermittent": True, "max_agents": 27},
                                     [self.ON]), set())

    def test_a_retired_host_is_quiet_even_when_its_row_stays(self):
        self.assertEqual(self._quiet({"intermittent": False, "max_agents": 0},
                                     [self.OFF]), {self.HOST})

    def test_an_ordinary_host_still_alerts(self):
        self.assertEqual(self._quiet({"intermittent": False, "max_agents": 27},
                                     [self.OFF]), set())

    def test_the_server_publish_reading_is_not_a_retirement(self):
        # #5559/#5857 : `max_agents: 0` avec un relevé `publish@` = serveur
        # sans exécuteur, pas hôte retiré : sa sonde doit parler.
        reading = dict(self.OFF, runner_id="publish@%s" % self.HOST)
        self.assertEqual(self._quiet({"intermittent": False, "max_agents": 0},
                                     [reading]), set())

    def _control(self, **kw):
        control = {"host": self.HOST, "mode": "draining", "generation": 10,
                   "release_epoch": 14, "release_state": "idle-drained",
                   "hook_state": "idle-drained", "claims_open": False,
                   "hook_attempt_state": None, "hook_attempt_generation": None,
                   "hook_attempt_epoch": None, "hook_wait_state": None,
                   "hook_wait_generation": None, "hook_wait_epoch": None}
        control.update(kw)
        return control

    def test_a_host_released_by_the_adapter_is_quiet(self):
        # #9981 : l'adaptateur VM a drainé puis arrêté l'hôte burst ; sa
        # sonde d'identifiants s'est arrêtée avec lui, sans relevé frais.
        self.assertEqual(
            self._quiet({"intermittent": False, "max_agents": 20},
                        [self.OFF], [self._control()]), {self.HOST})

    def test_a_released_host_speaks_again_once_it_has_a_fresh_reading(self):
        # Même règle qu'un poste intermittent : rallumé, un relevé frais
        # rend la parole même si la release n'est pas encore refermée.
        self.assertEqual(
            self._quiet({"intermittent": False, "max_agents": 20},
                        [self.ON], [self._control()]), set())

    def test_a_lost_host_is_not_quieted_by_a_previous_release(self):
        # `lost` n'est jamais une libération voulue : la panne doit parler.
        self.assertEqual(
            self._quiet({"intermittent": False, "max_agents": 20},
                        [self.OFF], [self._control(mode="lost")]), set())

    def test_a_settled_adapter_stop_is_quiet_before_the_release_state(self):
        # #5932 : la requête d'arrêt `idle-drained` est soldée pour la vague
        # courante, même si la release n'a pas encore été acquittée.
        control = self._control(release_state="draining",
                                hook_state="draining")
        with mock.patch("ameesh.storage.postgres.vm_adapter.Queue.status",
                        return_value="done"):
            self.assertEqual(
                self._quiet({"intermittent": False, "max_agents": 20},
                            [self.OFF], [control]), {self.HOST})

    def test_an_old_adapter_wave_does_not_silence_the_probe(self):
        # Une intention d'arrêt d'une vague révolue ne prouve rien de la
        # vague courante.
        control = self._control(
            release_state="draining", hook_state="draining",
            hook_attempt_state="idle-drained",
            hook_attempt_generation=9, hook_attempt_epoch=13)
        with mock.patch("ameesh.storage.postgres.vm_adapter.Queue.status",
                        return_value=None):
            self.assertEqual(
                self._quiet({"intermittent": False, "max_agents": 20},
                            [self.OFF], [control]), set())

    def _alerts(self, rows, policy, readings, controls=(), presence=(),
                now=NOW, history=()):
        creds = mock.Mock()
        creds.listing.return_value = rows
        creds.probe_transition.return_value = (
            NOW - exploitation.PROBE_N1_TRANSITION_S - 1)
        store = SimpleNamespace(
            credentials=creds,
            hosts=SimpleNamespace(
                current=mock.Mock(return_value=list(readings)),
                presence_sessions=mock.Mock(return_value=list(presence)),
                since=(mock.Mock(side_effect=history)
                       if isinstance(history, Exception)
                       else mock.Mock(return_value=list(history)))),
            host_lifecycle=SimpleNamespace(
                listing=mock.Mock(return_value=list(controls))))
        with mock.patch("ameesh.canon.load_configured",
                        return_value=[_canon(**policy)]), \
                mock.patch.object(exploitation, "host_unsampled_after_s",
                                  return_value=3600), \
                mock.patch.object(exploitation.storage, "of", return_value=store):
            return exploitation._credential_probe_alerts(
                SimpleNamespace(), now, SimpleNamespace())

    def _stale_row(self):
        return {"host": self.HOST, "harness": "claude", "account": "a",
                "state": "healthy", "reason": "", "source": "sentinel",
                "checked_ts": NOW - LIMIT - 5, "failing_since_ts": None,
                "expires_ts": None}

    def test_a_released_host_does_not_raise_the_probe_alert(self):
        # #9981 : le silence de la sonde d'un hôte idle-drained ne dit rien.
        self.assertEqual(
            self._alerts([self._stale_row()],
                         {"intermittent": False, "max_agents": 20},
                         [self.OFF], [self._control()]), [])

    def test_the_same_released_host_alerts_once_it_is_back_on(self):
        # Rallumé, un relevé frais rend la parole : une panne de minuterie
        # alors que l'hôte tourne alerte de nouveau.
        [alert] = self._alerts(
            [self._stale_row()], {"intermittent": False, "max_agents": 20},
            [self.ON], [self._control()])
        self.assertEqual(alert["type"], "credential_probe_stale")

    def _returned_row(self, probed=NOW - LIMIT - 5):
        row = self._stale_row()
        row["probed_ts"] = probed
        return row

    def test_a_host_back_from_a_release_gets_one_probe_period(self):
        # #10144 : premier relevé frais après la libération, `probed_at`
        # antérieur au retour. La minuterie n'a pas encore eu une période
        # pour tourner : aucune alerte à +60 s.
        presence = [{"host": self.HOST, "connected_since_ts": NOW}]
        policy = {"intermittent": False, "max_agents": 20}
        reading = {"host": self.HOST, "sampled_ts": NOW}
        self.assertEqual(
            self._alerts([self._returned_row()], policy, [reading],
                         [self._control()], presence=presence, now=NOW + 60), [])
        # Trois périodes sans sonde : la minuterie est réellement arrêtée.
        [alert] = self._alerts(
            [self._returned_row()], policy, [reading], [self._control()],
            presence=presence, now=NOW + 3 * PERIOD)
        self.assertEqual(alert["type"], "credential_probe_stale")

    def test_the_return_grace_ends_after_one_period_and_the_jitter(self):
        # La grâce est bornée : une période plus le jitter de la minuterie.
        presence = [{"host": self.HOST, "connected_since_ts": NOW}]
        policy = {"intermittent": False, "max_agents": 20}
        reading = {"host": self.HOST, "sampled_ts": NOW}
        self.assertEqual(
            self._alerts([self._returned_row()], policy, [reading],
                         [self._control()], presence=presence,
                         now=NOW + PERIOD + 29), [])
        [alert] = self._alerts(
            [self._returned_row()], policy, [reading], [self._control()],
            presence=presence, now=NOW + PERIOD + 31)
        self.assertEqual(alert["type"], "credential_probe_stale")

    def test_a_probe_written_after_the_return_ages_normally(self):
        # Seule une lecture antérieure au retour est couverte : une sonde qui
        # a tourné après le retour vieillit et alerte sans grâce.
        presence = [{"host": self.HOST, "connected_since_ts": NOW}]
        policy = {"intermittent": False, "max_agents": 20}
        reading = {"host": self.HOST, "sampled_ts": NOW}
        row = self._returned_row(probed=NOW + 60)
        self.assertEqual(
            self._alerts([row], policy, [reading], [self._control()],
                         presence=presence, now=NOW + 120), [])
        [alert] = self._alerts(
            [row], policy, [reading], [self._control()],
            presence=presence, now=NOW + 60 + LIMIT)
        self.assertEqual(alert["type"], "credential_probe_stale")

    def test_a_runner_restart_on_a_host_left_on_gets_no_grace(self):
        # #10145 : tous les exécuteurs redémarrent, la session recule, mais
        # les relevés n'ont pas cessé avant elle : pas de retour, pas de
        # grâce — une boucle de redémarrages ne masque pas la sonde arrêtée.
        presence = [{"host": self.HOST, "connected_since_ts": NOW}]
        policy = {"intermittent": False, "max_agents": 20}
        reading = {"host": self.HOST, "sampled_ts": NOW}
        history = [{"host": self.HOST, "sampled_ts": NOW - 60}, reading]
        [alert] = self._alerts(
            [self._returned_row()], policy, [reading], [self._control()],
            presence=presence, now=NOW + 60, history=history)
        self.assertEqual(alert["type"], "credential_probe_stale")

    def test_a_reading_gap_older_than_the_threshold_still_opens_the_grace(self):
        # Un relevé antérieur au seuil d'absence ne dément pas le retour.
        presence = [{"host": self.HOST, "connected_since_ts": NOW}]
        policy = {"intermittent": False, "max_agents": 20}
        reading = {"host": self.HOST, "sampled_ts": NOW}
        # `_alerts` fixe le seuil `host_unsampled` à 3600 s.
        history = [{"host": self.HOST, "sampled_ts": NOW - 3600 - 1},
                   reading]
        self.assertEqual(
            self._alerts([self._returned_row()], policy, [reading],
                         [self._control()], presence=presence, now=NOW + 60,
                         history=history), [])

    def test_unreadable_readings_prove_no_absence(self):
        presence = [{"host": self.HOST, "connected_since_ts": NOW}]
        policy = {"intermittent": False, "max_agents": 20}
        reading = {"host": self.HOST, "sampled_ts": NOW}
        [alert] = self._alerts(
            [self._returned_row()], policy, [reading], [self._control()],
            presence=presence, now=NOW + 60, history=RuntimeError("down"))
        self.assertEqual(alert["type"], "credential_probe_stale")

    def test_the_alert_itself_is_silent_while_the_poste_is_off(self):
        row = {"host": self.HOST, "harness": "claude", "account": "a",
               "state": "healthy", "reason": "", "source": "sentinel",
               "checked_ts": NOW - LIMIT - 5, "failing_since_ts": None,
               "expires_ts": None}
        self.assertEqual(self._alerts([row], {"intermittent": True,
                                              "max_agents": 27}, [self.OFF]), [])
        [alert] = self._alerts([row], {"intermittent": True, "max_agents": 27},
                               [self.ON])
        self.assertEqual(alert["type"], "credential_probe_stale")

class KeptFailureHeartbeatTest(unittest.TestCase):
    def _check(self, verdict, *, dry_run=False):
        current = {"a": {"state": "failing", "source": "turn", "failures": 1,
                         "failing_since_ts": NOW - 600, "checked_ts": NOW - 600,
                         "last_failure_ts": NOW - 600,
                         "failing_fingerprint": sentinel._digest("x")}}
        creds = mock.Mock()
        creds.health.return_value = current
        cfg = SimpleNamespace(host="h1", accounts={}, credential_sentinel={})
        with mock.patch.object(sentinel, "probe_all", return_value=[verdict]), \
                mock.patch("ameesh.storage.of",
                           return_value=SimpleNamespace(credentials=creds)):
            rows = sentinel.check(cfg, object(), now=NOW, dry_run=dry_run)
        return rows, creds

    def test_a_kept_failure_is_touched_at_each_probe(self):
        # #8062 : la sonde a relu l'identifiant, même si le verdict ne change
        # pas ; `checked_at` est son battement, pas le début de l'échec.
        rows, creds = self._check(sentinel.Verdict("claude", "a", "unknown",
                                                   "probe failed: Timeout"))
        creds.report.assert_not_called()
        creds.touch.assert_called_once_with("h1", "claude", "a", expect_failures=1)
        self.assertEqual(rows[0]["state"], "failing")

    def test_a_dry_run_writes_no_heartbeat(self):
        _rows, creds = self._check(sentinel.Verdict("claude", "a", "unknown",
                                                    "probe failed: Timeout"),
                                   dry_run=True)
        creds.touch.assert_not_called()
        creds.report.assert_not_called()


class TouchStorageTest(unittest.TestCase):
    def test_touch_stamps_checked_at_only_and_respects_the_failure_count(self):
        db = mock.Mock()
        db.query.return_value = [{"account": "a"}]
        self.assertTrue(Credentials(db).touch("h1", "claude", "a", expect_failures=2))
        sql, params = db.query.call_args[0]
        self.assertEqual(sql.split(" where ", 1)[0],
                         "update credential_health set checked_at = now(), "
                         "probed_at = now(), probe_skipped = false")
        self.assertIn("state = 'failing'", sql)
        self.assertIn("failures = %s::int", sql)
        self.assertEqual(params, ("h1", "claude", "a", 2, 2))

    def test_touch_without_a_guard_has_no_condition(self):
        db = mock.Mock()
        db.query.return_value = [{"account": "a"}]
        self.assertTrue(Credentials(db).touch("h1", "claude", "a"))
        self.assertEqual(db.query.call_args[0][1], ("h1", "claude", "a", None, None))


class ReportProbeStampTest(unittest.TestCase):
    """#8062 : `probed_at` est la date de sonde, distincte de `checked_at`."""

    def _report(self, source, rows):
        db = mock.Mock()
        db.query.side_effect = rows
        out = Credentials(db).report("h1", "claude", "a", "healthy",
                                     source=source, expect_failures=0)
        return db, out

    def test_a_sentinel_report_stamps_the_probe_date(self):
        db, _ = self._report("sentinel", [[{"state": "healthy", "previous": None}]])
        sql, params = db.query.call_args[0]
        self.assertIn("case when %s = 'sentinel' then now() end", sql)
        self.assertIn("probed_at = case when excluded.source = 'sentinel'", sql)
        self.assertEqual(params[8:10], ("sentinel", "sentinel"))

    def test_a_turn_report_does_not_replace_the_probe_date(self):
        db, _ = self._report("turn", [[{"state": "healthy", "previous": None}]])
        _sql, params = db.query.call_args[0]
        self.assertEqual(params[8:10], ("turn", "turn"))

    def test_a_skipped_sentinel_report_still_marks_the_probe(self):
        db, out = self._report("sentinel", [[], [{"account": "a"}]])
        self.assertTrue(out["skipped"])
        sql, params = db.query.call_args[0]
        self.assertIn("set probed_at = now()", sql)
        self.assertEqual(params, ("h1", "claude", "a"))

    def test_a_skipped_turn_report_does_not_mark_the_probe(self):
        db, out = self._report("turn", [[]])
        self.assertTrue(out["skipped"])
        self.assertEqual(db.query.call_count, 1)


class ListingProbeColumnsTest(unittest.TestCase):
    def test_listing_reads_the_probe_and_missing_anchor_dates(self):
        db = mock.Mock()
        db.query.return_value = []
        Credentials(db).listing()
        sql = db.query.call_args[0][0]
        self.assertIn("probed_at)::float8 as probed_ts", sql)
        self.assertIn("probe_missing_since)::float8 as probe_missing_ts", sql)


class ProbeDateWiringTest(unittest.TestCase):
    def test_migration_0604_stamps_n1_probes_and_has_no_backfill(self):
        # #230332 : un trigger date la sonde N-1 depuis `checked_at` et
        # préserve la date à travers les turn ; `probe_missing_since` ancre
        # une paire jamais sondée, que les turn ne déplacent pas. Aucun
        # backfill : une date reprise serait crue après un turn.
        text = (ROOT / "src/ameesh/migrations/0604_credentials_probe_heartbeat.sql"
                ).read_text(encoding="utf-8")
        self.assertIn("add column if not exists probed_at", text)
        self.assertIn("add column if not exists probe_missing_since", text)
        self.assertIn("-- ameesh: trigger compatible with previous code", text)
        self.assertIn("create trigger credential_health_probe_heartbeat", text)
        self.assertIn("new.state = 'failing'", text)
        self.assertIn("is not distinct from old.probed_at", text)
        self.assertIn("new.checked_at is distinct from old.checked_at", text)
        self.assertIn("new.probe_missing_since := null", text)
        self.assertNotIn("update credential_health set probed_at", text)
        migration = next(m for m in migrations.discover() if m.version == 604)
        self.assertEqual(migrations.non_additive(migration), [])

    def test_the_supervisor_role_reads_the_probe_dates(self):
        text = (ROOT / "deploy/sql/role-superviseur.sql").read_text(encoding="utf-8")
        self.assertIn("'probed_at'", text)
        self.assertIn("'probe_missing_since'", text)


class ProbeHeartbeatTriggerTest(PgTestCase):
    """0604 sur le banc : le trigger date la sonde N-1 depuis `checked_at` et
    la préserve à travers les écritures `turn` (#230332)."""

    HOST = "h1"
    HARNESS = "claude"
    ACCOUNT = "a"
    ADDED = ("probed_at", "probe_missing_since")

    def setUp(self):
        super().setUp()
        self.db.execute("delete from credential_health")
        # La transition N-1 est bornée par la date d'application de 0604 :
        # le banc la replace à l'instant présent pour les cas de transition,
        # et le test d'après-transition la vieillit explicitement.
        self.db.execute("update schema_migrations set applied_at = now()"
                        " where version = 604")

    def _n1_insert(self, source, checked_at, *, state="healthy"):
        self.previous_insert(
            "credential_health",
            {"host": self.HOST, "harness": self.HARNESS, "account": self.ACCOUNT,
             "state": state, "reason": "", "source": source,
             "checked_at": checked_at},
            added=self.ADDED)

    def _n1_turn(self, checked_at):
        self.previous_update(
            "credential_health",
            {"state": "failing", "reason": "auth", "source": "turn",
             "checked_at": checked_at},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=self.ADDED)

    def _row(self):
        return self.db.query(
            "select source,"
            " extract(epoch from probed_at)::float8 as probed_ts,"
            " extract(epoch from probe_missing_since)::float8 as missing_ts"
            " from credential_health where host = %s and harness = %s"
            " and account = %s", (self.HOST, self.HARNESS, self.ACCOUNT))[0]

    def _alerts(self, now):
        store = SimpleNamespace(credentials=Credentials(self.db))
        with mock.patch.object(exploitation.storage, "of", return_value=store):
            return exploitation._credential_probe_alerts(object(), now, None)

    def test_an_n1_probe_date_survives_a_later_turn_write(self):
        probe_at = _db_time(-2 * 3600)
        turn_at = _db_time(-60)
        self._n1_insert("sentinel", probe_at)
        self._n1_turn(turn_at)
        row = self._row()
        self.assertEqual(row["source"], "turn")
        self.assertAlmostEqual(row["probed_ts"], probe_at.timestamp(), delta=2)
        self.assertIsNone(row["missing_ts"])
        # Hors de la fenêtre N-1 : la date de sonde préservée fait l'alerte.
        self.db.execute("update schema_migrations set applied_at = now()"
                        " - interval '2 days' where version = 604")
        [alert] = self._alerts(turn_at.timestamp() + 1)
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertAlmostEqual(alert["since"], probe_at.timestamp(), delta=2)
        self.assertIn("last reading", alert["detail"])

    def test_an_n1_turn_failure_without_a_probe_date_is_quiet(self):
        # #45274 : la ligne en échec écrite par un turn n'a pas de date de
        # sonde ; N-1 la maintient sans écrire, donc la garde ne la nomme pas.
        first = _db_time(-2 * 3600)
        self._n1_insert("turn", first, state="failing")
        row = self._row()
        self.assertIsNone(row["probed_ts"])
        self.assertEqual(self._alerts(time.time()), [])

    def test_an_n1_sentinel_failing_report_has_no_probe_date(self):
        # #45274 : un report `failing` N-1 avance checked_at mais ne porte pas
        # de date de sonde ; le trigger ne l'invente pas depuis checked_at.
        first = _db_time(-2 * 3600)
        self._n1_insert("sentinel", first, state="failing")
        self.previous_update(
            "credential_health",
            {"reason": "still failing; fix: login"},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=self.ADDED)
        row = self._row()
        self.assertIsNone(row["probed_ts"])
        self.assertEqual(self._alerts(time.time()), [])

    def test_an_n1_failing_report_drops_the_healthy_probe_date(self):
        # #45274 : une sonde N-1 saine a daté la ligne ; son report `failing`
        # avance checked_at sans date de sonde. Le trigger enlève la date
        # héritée, sinon la garde la lirait comme un battement après 30 min.
        self._n1_insert("sentinel", _db_time(-2 * 3600))
        self.assertIsNotNone(self._row()["probed_ts"])
        self.previous_update(
            "credential_health",
            {"state": "failing", "reason": "auth", "source": "sentinel",
             "checked_at": _db_time(-60)},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=self.ADDED)
        row = self._row()
        self.assertIsNone(row["probed_ts"])
        self.assertEqual(self._alerts(time.time()), [])

    def test_a_static_failing_row_alerts_once_the_transition_is_over(self):
        # #45281 : la fenêtre N-1 est bornée par la date d'application de
        # 0604. Passée, une ligne en échec qui ne reçoit plus de battement
        # est un vrai silence ; l'alerte persiste sans reprise de sonde.
        self.db.execute("update schema_migrations set applied_at = now()"
                        " - interval '2 days' where version = 604")
        self._n1_insert("turn", _db_time(-2 * 3600), state="failing")
        now = time.time()
        [alert] = self._alerts(now)
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertIn("no probe reading", alert["detail"])
        [later] = self._alerts(now + 3600)
        self.assertEqual(later["type"], "credential_probe_stale")
        self.assertGreater(later["value"], alert["value"])

    def test_an_annotate_does_not_drop_the_failing_probe_date(self):
        # `annotate` ne change que la raison : le trigger ne doit pas prendre
        # cette écriture pour un report N-1 et effacer la date de la sonde.
        self._n1_insert("sentinel", _db_time(-2 * 3600), state="failing")
        self.assertTrue(Credentials(self.db).touch(
            self.HOST, self.HARNESS, self.ACCOUNT))
        before = self._row()["probed_ts"]
        self.assertTrue(Credentials(self.db).annotate(
            self.HOST, self.HARNESS, self.ACCOUNT, "still failing",
            expect_failures=0))
        self.assertEqual(self._row()["probed_ts"], before)

    def test_a_new_sentinel_touch_restores_the_failing_probe_heartbeat(self):
        # Une fois la nouvelle sonde passée (`touch`), sa date propre existe :
        # son arrêt redevient visible, même sur une ligne en échec.
        first = _db_time(-2 * 3600)
        self._n1_insert("sentinel", first, state="failing")
        self.assertTrue(Credentials(self.db).touch(
            self.HOST, self.HARNESS, self.ACCOUNT))
        row = self._row()
        self.assertIsNotNone(row["probed_ts"])
        self.assertEqual(self._alerts(time.time()), [])
        [alert] = self._alerts(time.time() + LIMIT + 1)
        self.assertEqual(alert["type"], "credential_probe_stale")
        self.assertGreaterEqual(alert["value"], LIMIT)

    def test_an_n1_sentinel_update_advances_an_older_probe_date(self):
        first = _db_time(-2 * 3600)
        second = _db_time(-60)
        self._n1_insert("sentinel", first)
        self.previous_update(
            "credential_health",
            {"state": "healthy", "reason": "", "source": "sentinel",
             "checked_at": second},
            where={"host": self.HOST, "harness": self.HARNESS,
                   "account": self.ACCOUNT},
            added=self.ADDED)
        row = self._row()
        self.assertAlmostEqual(row["probed_ts"], second.timestamp(), delta=2)
        self.assertIsNone(row["missing_ts"])

    def test_a_fresh_sentinel_report_clears_the_missing_anchor(self):
        first = _db_time(-2 * 3600)
        self._n1_insert("turn", first, state="failing")
        Credentials(self.db).report(self.HOST, self.HARNESS, self.ACCOUNT,
                                    "healthy", source="sentinel",
                                    expect_failures=0)
        row = self._row()
        self.assertIsNotNone(row["probed_ts"])
        self.assertIsNone(row["missing_ts"])
        self.assertEqual(self._alerts(time.time()), [])

def _systemctl(*, user=None, system=None):
    """Faux `systemctl` : None = gestionnaire illisible, dict = unité lue."""
    def run(*args):
        if args[:1] == (hostcheck.SYSTEM,):
            scope, rest = "system", args[1:]
        else:
            scope, rest = "user", args
        conf = {"user": user, "system": system}[scope]
        if conf is None:
            return None
        if "show" in rest:
            if "LoadState" in rest:
                return conf.get("load", "loaded") + "\n"
            if "ActiveState" in rest:
                return conf.get("active", "active") + "\n"
            return ""
        if "is-enabled" in rest:
            return conf.get("enabled", "enabled") + "\n"
        return ""
    return run


class DoctorCheckTest(unittest.TestCase):
    def test_a_user_unit_active_on_a_vm_or_the_poste_is_green(self):
        ko, lines = hostcheck.credentials_timer_lines(
            run=_systemctl(user={"load": "loaded", "active": "active",
                                 "enabled": "enabled"}))
        self.assertFalse(ko)
        self.assertEqual(lines, ["ameesh-credentials.timer active (user unit)"])

    def test_a_system_unit_active_on_the_server_is_green(self):
        # `runuser -l ameesh` sur un serveur n'a pas de gestionnaire
        # utilisateur : l'unité système doit suffire, sans faux KO.
        ko, lines = hostcheck.credentials_timer_lines(
            run=_systemctl(user=None,
                           system={"load": "loaded", "active": "active",
                                   "enabled": "enabled"}))
        self.assertFalse(ko)
        self.assertEqual(lines, ["ameesh-credentials.timer active (system unit)"])

    def test_an_absent_timer_is_a_ko_and_names_the_host_update(self):
        ko, lines = hostcheck.credentials_timer_lines(
            run=_systemctl(user={"load": "not-found"}, system={"load": "not-found"}))
        self.assertTrue(ko)
        self.assertIn("not installed", lines[0])
        self.assertIn("vm.sh installer", lines[1])
        self.assertIn("poste.sh installer", lines[1])
        self.assertIn("never copy a unit by hand", lines[1])

    def test_a_present_but_stopped_user_timer_is_a_ko(self):
        ko, lines = hostcheck.credentials_timer_lines(
            run=_systemctl(user={"load": "loaded", "active": "inactive",
                                 "enabled": "disabled"}))
        self.assertTrue(ko)
        self.assertIn("present but not running", lines[0])
        self.assertEqual(lines[1], "             systemctl --user enable --now "
                                   "ameesh-credentials.timer")

    def test_a_stopped_system_timer_uses_the_system_scope_in_the_fix(self):
        ko, lines = hostcheck.credentials_timer_lines(
            run=_systemctl(user=None,
                           system={"load": "loaded", "active": "inactive",
                                   "enabled": "disabled"}))
        self.assertTrue(ko)
        self.assertEqual(lines[1], "             systemctl enable --now "
                                   "ameesh-credentials.timer")

    def test_without_any_systemd_reading_the_check_does_not_conclude(self):
        ko, lines = hostcheck.credentials_timer_lines(run=_systemctl(user=None,
                                                                     system=None))
        self.assertFalse(ko)
        self.assertIn("not checked: systemd unavailable", lines[0])


class HostUpdateWiringTest(unittest.TestCase):
    """La mise à jour d'hôte est le seul chemin qui fait durer la minuterie."""

    def test_the_agents_vm_installer_installs_and_enables_it(self):
        text = (ROOT / "deploy/mise-a-jour/vm.sh").read_text(encoding="utf-8")
        self.assertIn("installer_sentinelle_agents() {", text)
        self.assertIn('installer_sentinelle_agents "$court"', text)
        self.assertIn("deploy/systemd/ameesh-credentials.service", text)
        self.assertIn("systemctl --user enable --now ameesh-credentials.timer", text)

    def test_the_server_installer_installs_the_system_unit(self):
        for name in ("deploy/mise-a-jour/vm.sh",
                     "deploy/serveur/installer-serveur.sh"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("deploy/serveur/ameesh-credentials.service", text, name)
            self.assertIn("systemctl enable --now ameesh-credentials.timer", text,
                          name)

    def test_the_poste_installer_installs_the_user_unit(self):
        text = (ROOT / "deploy/mise-a-jour/poste.sh").read_text(encoding="utf-8")
        self.assertIn('"$cible/deploy/systemd/ameesh-credentials.service"', text)
        self.assertIn("systemctl --user enable --now ameesh-credentials.timer", text)

    def test_the_units_carry_the_two_layouts(self):
        user = (ROOT / "deploy/systemd/ameesh-credentials.service").read_text(
            encoding="utf-8")
        server = (ROOT / "deploy/serveur/ameesh-credentials.service").read_text(
            encoding="utf-8")
        timer = (ROOT / "deploy/systemd/ameesh-credentials.timer").read_text(
            encoding="utf-8")
        self.assertIn("ExecStart=%h/.local/share/ameesh/venv/bin/ameesh "
                      "accounts check", user)
        self.assertIn("User=ameesh", server)
        self.assertIn("ExecStart=/opt/ameesh/venv/bin/ameesh accounts check", server)
        self.assertIn("OnUnitActiveSec=10min", timer)
        self.assertIn("WantedBy=timers.target", timer)


if __name__ == "__main__":
    unittest.main()
