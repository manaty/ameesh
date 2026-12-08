# SPDX-License-Identifier: AGPL-3.0-only
"""#9994 : hold de maintenance strict (opt-in), gel vu EN COURS de passe.

Le hold de #9677 est fail-closed sur un fichier vide, illisible ou mal formé,
mais (1) un `--hold-file` configuré puis absent est lu comme « pas de hold »
(contrat de levée par suppression, #6860), (2) un JSON `{"frozen": false}`
lève sans exiger les champs d'audit, (3) le hold n'est lu qu'une fois par
passe : un gel apparu pendant la passe n'arrête ni les livraisons ni les
écritures applicatives de cette passe.

Témoins :
* mode strict : fichier configuré absent, vide, illisible ou mal formé = tenu ;
  un thaw ne lève qu'avec `frozen` booléen faux, `actor` et `reason` non vides
  et `changed_at` parsable ; un gel (`frozen: true`) n'exige pas ces champs ;
* mode historique : absent = pas de hold, thaw sans audit lève — inchangé ;
* un gel posé pendant la partie locale coupe la partie partagée de la MÊME
  passe (aucune connexion, aucun envoi, état local non écrit) ;
* un gel posé pendant la partie partagée ferme `_effects_open` et `_send`
  avant toute nouvelle livraison ; le bail est rendu, la preuve de vie passe
  à `held`/`quiescent: false` puis `quiescent: true` après règlement ;
* après un thaw valide, la passe suivante reprend normalement ;
* la sonde lit `quiescent` et distingue « tenu, règlement en cours » d'un
  service mort.
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from ameesh import notify

from .support import PgTestCase


def ncfg():
    return notify.parse_config({
        "routes": {"human:owner": ["ntfy"]},
        "channels": {"ntfy": {"url": "https://ntfy.example", "topic": "t"}},
    })


#: un intervalle que les attentes internes n'utilisent pas.
LOOP_INTERVAL = 0.137


def parser_args(*extra):
    return notify.build_parser().parse_args(list(extra))


def write_json(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)


def freeze_payload(**over):
    payload = {"frozen": True, "actor": "smichea", "reason": "schema cut-over",
               "changed_at": "2026-12-07T22:00:00Z"}
    payload.update(over)
    return payload


def thaw_payload(**over):
    payload = {"frozen": False, "actor": "smichea", "reason": "cut-over done",
               "changed_at": "2026-12-07T22:30:00Z"}
    payload.update(over)
    return payload


#: dormir hors du `time.sleep` de la boucle, que certains témoins remplacent.
_REAL_SLEEP = time.sleep


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        _REAL_SLEEP(0.01)
    return False


class StrictHoldReadTest(unittest.TestCase):
    """Le fichier de hold : la matrice stricte, puis le défaut inchangé."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="9994-hold-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "freeze")

    def held(self, strict=True):
        return notify.read_hold(self.path, strict=strict)

    def test_strict_missing_configured_file_holds(self):
        held, detail = self.held()
        self.assertTrue(held)
        self.assertIn("missing", detail)

    def test_default_missing_file_is_still_not_a_hold(self):
        self.assertEqual(self.held(strict=False), (False, ""))

    def test_strict_complete_thaw_releases(self):
        write_json(self.path, thaw_payload())
        self.assertEqual(self.held(), (False, ""))
        # `changed_at` epoch numérique fini : parsable aussi.
        write_json(self.path, thaw_payload(changed_at=1796681400))
        self.assertEqual(self.held(), (False, ""))

    def test_strict_incomplete_thaw_holds(self):
        cases = {
            "no actor": thaw_payload(actor=None),
            "blank actor": thaw_payload(actor="   "),
            "no reason": thaw_payload(reason=None),
            "blank reason": thaw_payload(reason="\t"),
            "no changed_at": thaw_payload(changed_at=None),
            "unparseable changed_at": thaw_payload(changed_at="yesterday"),
            "empty changed_at": thaw_payload(changed_at=""),
            "boolean changed_at": thaw_payload(changed_at=True),
        }
        for name, payload in cases.items():
            with self.subTest(name):
                write_json(self.path, payload)
                held, detail = self.held()
                self.assertTrue(held)
                self.assertIn("incomplete thaw", detail)

    def test_strict_a_freeze_does_not_require_the_audit_fields(self):
        # Geler échoue fermé : l'absence d'audit ne peut pas ouvrir le hold.
        write_json(self.path, {"frozen": True})
        held, _detail = self.held()
        self.assertTrue(held)

    def test_default_thaw_still_releases_without_audit(self):
        write_json(self.path, {"frozen": False})
        self.assertEqual(self.held(strict=False), (False, ""))

    def test_strict_empty_malformed_text_and_non_object_hold(self):
        for name, raw in {"empty": "", "text": "cut-over",
                          "malformed": "{not json", "list": "[]"}.items():
            with self.subTest(name):
                with open(self.path, "w", encoding="utf-8") as fh:
                    fh.write(raw)
                self.assertTrue(self.held()[0])

    def test_strict_without_a_configured_path_is_not_a_hold(self):
        self.assertEqual(notify.read_hold(None, strict=True), (False, ""))

    def test_strict_mode_option_precedes_the_environment(self):
        with mock.patch.dict(os.environ, {notify.HOLD_STRICT_ENV: "1"}):
            self.assertTrue(notify.hold_strict(parser_args()))
        with mock.patch.dict(os.environ, {notify.HOLD_STRICT_ENV: "off"}):
            self.assertFalse(notify.hold_strict(parser_args()))
            self.assertTrue(notify.hold_strict(
                notify.build_parser().parse_args(["--hold-strict"])))


class ProbeQuiescenceTest(unittest.TestCase):
    """La sonde : `held` vivant, `quiescent` seulement après règlement."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="9994-probe-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = SimpleNamespace(state_dir=self.dir, host="agents-probe")
        self.hold = os.path.join(self.dir, "freeze")

    def test_a_held_service_is_not_settled_until_it_says_so(self):
        notify.write_liveness(self.cfg, "held", hold_file=self.hold,
                              hold_reason="reason: cut-over", quiescent=False)
        result = notify.probe(self.cfg)
        self.assertEqual(result["state"], "held")
        self.assertIs(result["quiescent"], False)
        notify.write_liveness(self.cfg, "held", hold_file=self.hold,
                              hold_reason="reason: cut-over", quiescent=True)
        result = notify.probe(self.cfg)
        self.assertEqual(result["state"], "held")
        self.assertIs(result["quiescent"], True)

    def test_a_running_service_is_quiescent_by_construction(self):
        notify.write_liveness(self.cfg, "running")
        self.assertIs(notify.probe(self.cfg)["quiescent"], True)

    def test_the_text_probe_distinguishes_settling_from_settled(self):
        notify.write_liveness(self.cfg, "held", hold_file=self.hold,
                              quiescent=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            notify.cmd_probe(self.cfg, SimpleNamespace(json=False, interval=None))
        self.assertIn("settlement in progress", out.getvalue())
        self.assertNotIn("; quiescent", out.getvalue())
        notify.write_liveness(self.cfg, "held", hold_file=self.hold,
                              quiescent=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            notify.cmd_probe(self.cfg, SimpleNamespace(json=False, interval=None))
        self.assertIn("; quiescent", out.getvalue())


class HoldWatchTest(unittest.TestCase):
    """Le guetteur : détection sous la seconde, état non réglé puis réglé."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="9994-watch-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = SimpleNamespace(state_dir=self.dir, host="agents-watch")
        self.path = os.path.join(self.dir, "freeze")
        self.liveness = notify.liveness_path(self.cfg)
        self.watch = notify.HoldWatch(self.path, strict=True, cfg=self.cfg,
                                      poll_s=0.01, refresh_s=0.05)
        self.addCleanup(self.watch.close)

    def liveness_doc(self):
        with open(self.liveness, encoding="utf-8") as fh:
            return json.load(fh)

    def test_a_freeze_trips_and_publishes_unsettled_liveness(self):
        self.watch.start()
        write_json(self.path, freeze_payload())
        self.assertTrue(wait_until(self.watch.tripped))
        doc = self.liveness_doc()
        self.assertEqual(doc["state"], "held")
        self.assertIs(doc["quiescent"], False)
        # La sonde, elle, voit un service vivant qui règle encore.
        self.assertEqual(notify.probe(self.cfg)["state"], "held")
        self.assertIs(notify.probe(self.cfg)["quiescent"], False)
        self.watch.settle()
        self.assertIs(self.liveness_doc()["quiescent"], True)

    def test_a_tripped_read_waits_for_the_published_proof(self):
        # #10050 : `trip` publie la preuve `held` PUIS pose le drapeau, les
        # deux sous `_lock`. Un consommateur qui a vu la preuve ne doit pas
        # lire un `False` transitoire : `tripped()` lit sous le même verrou.
        # On l'observe sur le drapeau lui-même, sans attente ni fil.
        watch = self.watch
        seen = []

        class Flag:
            def is_set(self):
                taken = watch._lock.acquire(blocking=False)
                seen.append(not taken)
                if taken:
                    watch._lock.release()
                return True

        watch._hit = Flag()
        self.assertTrue(watch.tripped())
        self.assertEqual(seen, [True])

    def test_a_valid_thaw_rearms_the_watcher(self):
        self.watch.start()
        write_json(self.path, freeze_payload())
        self.assertTrue(wait_until(self.watch.tripped))
        self.watch.settle()
        write_json(self.path, thaw_payload())
        self.watch.reset()
        self.assertFalse(self.watch.tripped())
        write_json(self.path, freeze_payload())
        self.assertTrue(wait_until(self.watch.tripped))
        self.assertIs(self.liveness_doc()["quiescent"], False)

    def test_strict_mode_trips_on_a_configured_missing_file(self):
        self.watch.start()
        self.assertTrue(wait_until(self.watch.tripped))
        self.assertIn("missing", self.watch.detail())

    def test_default_mode_does_not_trip_on_a_missing_file(self):
        watch = notify.HoldWatch(self.path, strict=False, cfg=self.cfg,
                                 poll_s=0.01, refresh_s=0.05)
        self.addCleanup(watch.close)
        watch.start()
        time.sleep(0.1)
        self.assertFalse(watch.tripped())

    def test_pending_keeps_the_unsettled_proof_until_release(self):
        # B2 (relecture cx2) : un rendu de bail en échec ne publie pas la
        # quiescence ; `settle()` ne la publie qu'une fois le règlement établi.
        self.watch.pending("database unavailable")
        doc = self.liveness_doc()
        self.assertEqual(doc["state"], "held")
        self.assertIs(doc["quiescent"], False)
        self.assertIn("database unavailable", doc["hold_reason"])
        self.watch.settle()
        self.assertIs(self.liveness_doc()["quiescent"], True)


class ReleaseForHoldTest(unittest.TestCase):
    """#9994 B2 : le rendu du bail conditionne la quiescence."""

    class Lease:
        def __init__(self, expired=False):
            self._expired = expired
            self.expired_calls = 0

        def expired(self):
            self.expired_calls += 1
            return self._expired

    def test_an_unanswered_release_is_retried_even_past_local_expiry(self):
        # Deux cas que l'échéance locale ne couvre pas (B1 cx2) : une
        # acquisition retardée (le bail serveur expire après la borne locale)
        # et un renouvellement appliqué côté serveur dont la réponse s'est
        # perdue (il prolonge le bail sans avancer la borne locale). Dans les
        # deux cas, seule une réponse du serveur prouve la libération.
        lease = self.Lease(expired=True)
        with mock.patch.object(notify, "release_shared_state",
                               side_effect=[False, False, True]):
            self.assertIs(notify.release_for_hold(None, lease), lease)
            self.assertIs(notify.release_for_hold(None, lease), lease)
            self.assertIsNone(notify.release_for_hold(None, lease))
        # La borne locale n'est jamais consultée : elle ne prouve rien.
        self.assertEqual(lease.expired_calls, 0)

    def test_a_released_or_absent_lease_settles(self):
        with mock.patch.object(notify, "release_shared_state",
                               return_value=True):
            self.assertIsNone(notify.release_for_hold(None, self.Lease()))
        self.assertIsNone(notify.release_for_hold(None, None))


class ReleaseSharedStateProofTest(unittest.TestCase):
    """#9994 B1 : le booléen du rendu est une preuve serveur, pas un essai."""

    class Lease:
        def __iter__(self):
            return iter(("agents-strict:1:run", 7))

        def stop(self):
            pass

    @staticmethod
    def _liveness(*, released=None, error=None):
        live = mock.Mock()
        if error is not None:
            live.release_state.side_effect = error
        else:
            live.release_state.return_value = released
        return mock.Mock(notify_liveness=live)

    def test_a_server_refusal_proves_the_lease_is_gone(self):
        # Le serveur répond que ce n'est plus notre bail (déjà rendu, ou
        # remplacé) : on ne le tient plus, la preuve est acquise.
        with mock.patch.object(notify.storage, "of",
                               return_value=self._liveness(released=False)):
            self.assertTrue(notify.release_shared_state(object(), self.Lease()))

    def test_a_server_release_proves_it(self):
        with mock.patch.object(notify.storage, "of",
                               return_value=self._liveness(released=True)):
            self.assertTrue(notify.release_shared_state(object(), self.Lease()))

    def test_no_answer_is_not_a_proof(self):
        with mock.patch.object(notify.storage, "of",
                               side_effect=RuntimeError("connection lost")):
            self.assertFalse(notify.release_shared_state(object(), self.Lease()))

    def test_a_fresh_connection_that_answers_proves_it(self):
        answers = [RuntimeError("dead pass connection"),
                   self._liveness(released=False)]

        def of(_conn):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(notify.storage, "of", side_effect=of), \
                mock.patch.object(notify.db_mod, "connect",
                                  return_value=mock.Mock(close=mock.Mock())):
            self.assertTrue(notify.release_shared_state(
                object(), self.Lease(), cfg=mock.Mock()))


class CmdNotifyStrictHoldTest(PgTestCase):
    """La boucle : un gel en cours de passe, le règlement, le thaw, la reprise."""

    def setUp(self):
        super().setUp()
        self.db.execute("TRUNCATE notify_state")
        self.dir = tempfile.mkdtemp(prefix="9994-cmd-", dir=self.tmp)
        self.cfg = dataclasses.replace(self.cfg, host="agents-strict",
                                       state_dir=self.dir)
        self.hold = os.path.join(self.tmp, "writer-freeze")
        self.path = notify.state_path(self.cfg)
        self.liveness = notify.liveness_path(self.cfg)

    def liveness_doc(self):
        try:
            with open(self.liveness, encoding="utf-8") as fh:
                return json.load(fh)
        except OSError:
            return None

    @contextlib.contextmanager
    def patched(self, *, connect=True, run_pass=None, run_local=None):
        # Un simple Mock ne se lie pas à l'instance ; un test qui a besoin du
        # `Notifier` passe une vraie fonction (elle reçoit `self`).
        self.run_pass = mock.Mock(return_value=[]) if run_pass is None else run_pass
        self.run_local = (mock.Mock(return_value=[])
                          if run_local is None else run_local)
        patches = [
            mock.patch.object(notify.Notifier, "run_pass", self.run_pass),
            mock.patch.object(notify.Notifier, "run_local_pass", self.run_local),
            mock.patch.object(notify.db_mod, "require_schema"),
            mock.patch.object(notify.migrations, "require_compatible_writer"),
        ]
        if connect:
            patches.append(mock.patch.object(notify.db_mod, "connect",
                                             return_value=self.db))
        else:
            patches.append(mock.patch.object(
                notify.db_mod, "connect",
                side_effect=AssertionError("schema access during strict hold")))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def test_strict_missing_file_holds_before_any_pass(self):
        with self.patched(connect=False):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold, "--hold-strict"))
        self.assertEqual(rc, 0)
        self.run_local.assert_not_called()
        self.run_pass.assert_not_called()
        # Un `--once` n'est pas un service : aucune preuve de vie.
        self.assertIsNone(self.liveness_doc())

    def test_default_mode_still_runs_with_a_missing_file(self):
        with self.patched():
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold))
        self.assertEqual(rc, 0)
        self.run_pass.assert_called_once()

    def test_a_valid_thaw_allows_the_pass(self):
        write_json(self.hold, thaw_payload())
        with self.patched():
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold, "--hold-strict"))
        self.assertEqual(rc, 0)
        self.run_pass.assert_called_once()

    def test_an_incomplete_thaw_holds_the_pass(self):
        write_json(self.hold, {"frozen": False})
        with self.patched(connect=False):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-file", self.hold, "--hold-strict"))
        self.assertEqual(rc, 0)
        self.run_pass.assert_not_called()

    def test_a_freeze_during_the_local_part_cuts_the_shared_part(self):
        # Le scénario du ticket : le gel devient visible pendant la partie
        # locale d'une passe synthétique ; la partie partagée de la MÊME passe
        # ne doit pas s'exécuter.
        frozen_once = []

        def local_pass():
            if not frozen_once:
                frozen_once.append(True)
                write_json(self.hold, freeze_payload())
                # Le gel doit être publié avant que la partie locale ne rende :
                # sinon la course avec la relecture d'une seconde rendrait le
                # témoin non déterministe.
                self.assertTrue(wait_until(
                    lambda: (self.liveness_doc() or {}).get("state") == "held"))
            return []

        local_runner = mock.Mock(return_value=[], side_effect=local_pass)
        # En mode strict, un fichier configuré absent tient : le déploiement
        # projette normalement un thaw audité, remplacé par un gel.
        write_json(self.hold, thaw_payload())
        snapshots = []
        real_sleep = time.sleep

        def sleep(seconds):
            # Seule l'attente de la boucle est scriptée : les attentes du
            # pilote et des fils gardent la vraie horloge.
            if seconds not in (LOOP_INTERVAL, notify.HOLD_POLL_S):
                return real_sleep(seconds)
            snapshots.append({
                "run_pass": self.run_pass.call_count,
                "connects": notify.db_mod.connect.call_count,
                "liveness": self.liveness_doc(),
                "state_file": os.path.exists(self.path),
            })
            if len(snapshots) == 1:
                write_json(self.hold, thaw_payload())   # thaw : reprise
            elif len(snapshots) >= 2:
                raise KeyboardInterrupt

        with self.patched(run_local=local_runner), \
                mock.patch.object(notify, "HOLD_POLL_S", 0.01), \
                mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--interval", str(LOOP_INTERVAL), "--hold-file", self.hold,
                "--hold-strict"))
        self.assertEqual(rc, 0)
        # Au premier réveil (le gel est posé), la partie partagée n'a pas
        # tourné, aucune connexion n'a été ouverte, l'état local n'est pas
        # écrit et la preuve de vie dit « tenu, réglé ».
        first = snapshots[0]
        self.assertEqual(first["run_pass"], 0)
        self.assertEqual(first["connects"], 0)
        self.assertFalse(first["state_file"])
        self.assertEqual(first["liveness"]["state"], "held")
        self.assertIs(first["liveness"]["quiescent"], True)
        # Après le thaw, la passe reprend : la partie locale puis la partagée.
        self.assertEqual(local_runner.call_count, 2)
        self.run_pass.assert_called_once()
        doc = self.liveness_doc()
        self.assertEqual(doc["state"], "running")

    def test_a_freeze_during_the_shared_pass_closes_effects_before_settling(self):
        observed = {}
        calls = []

        def shared_pass(notifier, db, current=None, thresholds=None, only=None):
            calls.append(1)
            if observed:
                return []
            write_json(self.hold, freeze_payload())
            self.assertTrue(wait_until(notifier.hold_watch.tripped))
            self.assertTrue(wait_until(
                lambda: (self.liveness_doc() or {}).get("state") == "held"))
            # Avant le règlement : les effets sont fermés, un envoi ne part
            # pas, la preuve de vie est « tenu, non réglé ».
            observed["effects_open"] = notifier._effects_open()
            ok, error = notifier._send(
                notify.Channel("ntfy", "ntfy", {}),
                notify.Message("title", "body"))
            observed["send"] = (ok, str(error))
            observed["liveness"] = self.liveness_doc()
            return []
        write_json(self.hold, thaw_payload())
        snapshots = []
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds not in (LOOP_INTERVAL, notify.HOLD_POLL_S):
                return real_sleep(seconds)
            snapshots.append(self.liveness_doc())
            if len(snapshots) == 1:
                write_json(self.hold, thaw_payload())
            elif len(snapshots) >= 2:
                raise KeyboardInterrupt

        with self.patched(run_pass=shared_pass), \
                mock.patch.object(notify, "HOLD_POLL_S", 0.01), \
                mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--interval", str(LOOP_INTERVAL), "--hold-file", self.hold,
                "--hold-strict"))
        self.assertEqual(rc, 0)
        self.assertFalse(observed["effects_open"])
        self.assertFalse(observed["send"][0])
        self.assertIn("maintenance hold", observed["send"][1])
        self.assertEqual(observed["liveness"]["state"], "held")
        self.assertIs(observed["liveness"]["quiescent"], False)
        # Après règlement, la preuve de vie dit quiescent, puis le thaw
        # reprend et la passe suivante va au bout.
        self.assertEqual(snapshots[0]["state"], "held")
        self.assertIs(snapshots[0]["quiescent"], True)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.liveness_doc()["state"], "running")

    def test_an_unavailable_database_keeps_the_proof_unsettled(self):
        # B2 (relecture cx2) : un rendu de bail qui échoue (base indisponible)
        # laisse la preuve en `quiescent: false` et ne reprend pas la
        # livraison ; le rendu est retenté et la quiescence n'est publiée
        # qu'une fois la libération établie (ou le bail expiré).
        write_json(self.hold, thaw_payload())
        real_connect = notify.db_mod.connect
        attempts = []
        passes = []

        def flaky_release(db, lease, *, cfg=None, log=None):
            attempts.append(1)
            if len(attempts) == 1:
                # La base tombe : le renouvellement s'arrête, le bail reste
                # actif côté serveur et rien ne prouve sa libération.
                lease.stop()
                return False
            # Base revenue : le rendu aboutit sur une connexion neuve, comme
            # le fait `release_shared_state`.
            fresh = real_connect(dataclasses.replace(
                self.cfg, schema=self.schema))
            try:
                return notify.storage.of(fresh).notify_liveness.release_state(
                    notify.STATE_SCOPE, lease[0], lease[1])
            finally:
                fresh.close()

        def shared_pass(notifier, db, current=None, thresholds=None, only=None):
            passes.append(1)
            if not attempts:
                write_json(self.hold, freeze_payload())
                self.assertTrue(wait_until(notifier.hold_watch.tripped))
                self.assertTrue(wait_until(
                    lambda: (self.liveness_doc() or {}).get("state") == "held"))
            return []

        snapshots = []
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds not in (LOOP_INTERVAL, notify.HOLD_POLL_S):
                return real_sleep(seconds)
            snapshots.append({
                "liveness": self.liveness_doc(),
                "attempts": len(attempts),
                "run_pass": len(passes),
            })
            if len(snapshots) >= 2:
                raise KeyboardInterrupt

        with self.patched(run_pass=shared_pass), \
                mock.patch.object(notify, "release_shared_state",
                                  side_effect=flaky_release), \
                mock.patch.object(notify, "HOLD_POLL_S", 0.01), \
                mock.patch.object(notify.time, "sleep", sleep):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--interval", str(LOOP_INTERVAL), "--hold-file", self.hold,
                "--hold-strict"))
        self.assertEqual(rc, 0)
        # Premier réveil : le rendu a échoué, la preuve reste non réglée et
        # aucune nouvelle passe n'a été lancée.
        first = snapshots[0]
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(first["liveness"]["state"], "held")
        self.assertIs(first["liveness"]["quiescent"], False)
        self.assertEqual(first["run_pass"], 1)
        # Le rendu est retenté : une fois la base revenue, la quiescence est
        # publiée et la livraison n'a pas repris entre-temps.
        second = snapshots[1]
        self.assertEqual(second["attempts"], 2)
        self.assertEqual(second["liveness"]["state"], "held")
        self.assertIs(second["liveness"]["quiescent"], True)
        self.assertEqual(second["run_pass"], 1)

    def test_strict_without_a_path_is_refused_before_any_pass(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = notify.cmd_notify(self.cfg, ncfg(), parser_args(
                "--once", "--hold-strict"))
        self.assertEqual(rc, 2)
        self.assertIn("--hold-file", err.getvalue())


if __name__ == "__main__":
    unittest.main()
