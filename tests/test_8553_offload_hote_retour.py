# SPDX-License-Identifier: AGPL-3.0-only
"""#8553 — pas de job invité vers un hôte en retour ou en drainage.

Constat du 29/11 : AG3 revenait d'un arrêt automatique (`returning`, prises
fermées, sonde de santé en cours) quand un runner d'AG2 y a déporté une
prévalidation Nexlink. Le job invité a occupé l'hôte pendant la réconciliation.

La règle est celle de `host_lifecycle` : un hôte ne reçoit un job d'offload que
si sa ligne est `available` avec ses prises ouvertes (ligne absente : jamais
retiré). Elle est lue avant l'instantané, par le client (`ameesh offload`) et
par les deux choix automatiques (composeur de paquets, prévalidation #8537).

#8553 N (auditeur), suite du lot : le cancel invité est borné et relancé
(`GuestCancelTest`) — une VM qui ignore une demande ne laisse pas le job
vivre au-delà de son bail ; et un drain qui rencontre un client ancien tenant
le verrou partagé pendant tout son job est différé avec une cause lisible
(`GuestLeaseStorageTest`), jamais un `lock_timeout` brut (rollout mixte).
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from ameesh import config as config_mod
from ameesh import db as db_mod
from ameesh import host_lifecycle, offload, platform, prevalidation, resources
from ameesh import prevalidation_calls as calls
from ameesh import storage
from ameesh.platform import offload_shell

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_l159b_offload import AMEESH, OffloadBase
from tests.support import PgTestCase, REPO

HOST = "ameesh-agents-3"


class GuestRefusalTest(unittest.TestCase):
    def test_an_absent_row_is_open(self):
        self.assertEqual(host_lifecycle.guest_refusal(None), "")

    def test_available_with_open_claims_is_open(self):
        self.assertEqual(host_lifecycle.guest_refusal(
            {"mode": "available", "claims_open": True,
             "release_state": "busy", "hook_state": "busy"}), "")

    def test_every_withdrawn_mode_refuses(self):
        for mode in ("draining", "returning", "lost"):
            self.assertEqual(
                host_lifecycle.guest_refusal({"mode": mode, "claims_open": False}),
                mode)

    def test_closed_claims_refuse(self):
        self.assertEqual(
            host_lifecycle.guest_refusal(
                {"mode": "available", "claims_open": False,
                 "release_state": "busy"}),
            "claims closed")

    def test_an_idle_drained_release_refuses(self):
        for key in ("release_state", "hook_state"):
            self.assertEqual(
                host_lifecycle.guest_refusal(
                    {"mode": "available", "claims_open": True, key: "idle-drained"}),
                "idle-drained")


class LeaseWatchdogTest(unittest.TestCase):
    """#8553 B (cx2) : l'échéance du bail est appliquée par le prêteur ; elle
    doit tomber avant l'expiration du bail de la base."""

    def test_the_watchdog_expires_before_the_mesh_lease(self):
        self.assertLess(offload_shell.LEASE_TTL_MAX_S, offload.GUEST_LEASE_TTL_S)
        self.assertLessEqual(offload.GUEST_WATCHDOG_S,
                             offload_shell.LEASE_TTL_MAX_S)
        self.assertLess(offload.GUEST_WATCHDOG_S + offload.GUEST_RENEW_S,
                        offload.GUEST_LEASE_TTL_S)

    def test_a_run_without_a_lease_is_refused(self):
        with self.assertRaises(offload_shell.Refused) as caught:
            offload_shell.parse_run(["repo", "a" * 40, "--", "true"])
        self.assertIn("--lease-ttl", str(caught.exception))

    def test_the_lease_is_bounded(self):
        for ttl in (offload_shell.LEASE_TTL_MIN_S - 1,
                    offload_shell.LEASE_TTL_MAX_S + 1):
            with self.assertRaises(offload_shell.Refused):
                offload_shell.parse_run(
                    ["repo", "a" * 40, "--lease-ttl", str(ttl), "--", "true"])
        req = offload_shell.parse_run(
            ["repo", "a" * 40, "--lease-ttl", "45", "--", "true"])
        self.assertEqual(req["lease_ttl"], 45)


class GuestCancelTest(unittest.TestCase):
    """#8553 N (auditeur) : un cancel ignoré par la VM ne doit pas laisser le
    job vivant au-delà du bail ; la relance est bornée et tient dans la
    fenêtre de preuve."""

    def guard(self, remote):
        return offload._GuestAdmission(HOST, remote=remote, state={"job": "j1"})

    def test_a_cancel_the_vm_ignores_is_retried(self):
        remote = mock.Mock()
        remote.host = HOST
        remote.cancel.side_effect = [False, False, True]
        with mock.patch.object(offload, "GUEST_CANCEL_RETRY_S", 0):
            self.guard(remote).cancel_job()
        self.assertEqual(remote.cancel.call_count, 3)
        remote.cancel.assert_called_with(
            "j1", timeout=offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S)

    def test_a_cancel_error_is_retried_not_fatal(self):
        remote = mock.Mock()
        remote.host = HOST
        remote.cancel.side_effect = [offload.OffloadError("ssh perdu"), True]
        with mock.patch.object(offload, "GUEST_CANCEL_RETRY_S", 0):
            self.guard(remote).cancel_job()
        self.assertEqual(remote.cancel.call_count, 2)

    def test_the_cancel_attempts_are_bounded(self):
        remote = mock.Mock()
        remote.host = HOST
        remote.cancel.return_value = False
        with mock.patch.object(offload, "GUEST_CANCEL_RETRY_S", 0):
            self.guard(remote).cancel_job()
        self.assertEqual(remote.cancel.call_count, offload.GUEST_CANCEL_ATTEMPTS)

    def test_the_cancel_is_sent_once_per_loss(self):
        remote = mock.Mock()
        remote.host = HOST
        remote.cancel.return_value = True
        guard = self.guard(remote)
        guard.cancel_job()
        guard.cancel_job()
        remote.cancel.assert_called_once_with(
            "j1", timeout=offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S)

    def test_an_unacknowledged_cancel_keeps_the_lease_until_expiry(self):
        # #8553 B (cx2) : un cancel refusé (ou dont la fenêtre s'est fermée)
        # ne prouve pas l'arrêt ; le bail n'est pas rendu, il expire de
        # lui-même après le watchdog du prêteur, donc un drain ne peut pas
        # chevaucher le job.
        remote = mock.Mock()
        remote.host = HOST
        remote.cancel.return_value = False
        guard = self.guard(remote)
        guard.admitted = True
        guard.state["session_started"] = True
        with mock.patch.object(offload, "GUEST_CANCEL_RETRY_S", 0), \
                mock.patch.object(offload, "_guest_call") as call, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertFalse(guard.cancel_job())
            guard.__exit__(None, None, None)
        call.assert_not_called()
        self.assertIn("lease kept", err.getvalue())

    def test_an_acknowledged_cancel_does_not_prove_the_stop(self):
        # #8553 B (cx2) #49546 : la VM acquitte le cancel après le seul
        # SIGTERM, sans attendre la fin du job ; le bail reste donc gardé.
        remote = mock.Mock()
        remote.host = HOST
        remote.cancel.return_value = True
        guard = self.guard(remote)
        guard.admitted = True
        guard.state["session_started"] = True
        with mock.patch.object(offload, "_guest_call") as call, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertTrue(guard.cancel_job())
            guard.__exit__(None, None, None)
        call.assert_not_called()
        self.assertIn("lease kept", err.getvalue())

    def test_an_authenticated_result_hands_the_lease_back(self):
        # seul un résultat (émis après la fin du job) prouve l'arrêt.
        guard = self.guard(mock.Mock())
        guard.admitted = True
        guard.state.update(session_started=True, result_seen=True)
        with mock.patch.object(offload, "_guest_call") as call:
            guard.__exit__(None, None, None)
        call.assert_called_once()

    def test_no_session_started_hands_the_lease_back(self):
        guard = self.guard(mock.Mock())
        guard.admitted = True
        with mock.patch.object(offload, "_guest_call") as call:
            guard.__exit__(None, None, None)
        call.assert_called_once()

    def test_the_vm_answer_is_the_acknowledgement(self):
        remote = offload.Remote(HOST)
        refused = subprocess.CompletedProcess([], 2, b"", b"no job")
        with mock.patch.object(remote, "call", return_value=refused), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertFalse(remote.cancel("j1"))
        self.assertIn("refused", err.getvalue())
        accepted = subprocess.CompletedProcess([], 0, b"cancelled j1\n", b"")
        with mock.patch.object(remote, "call", return_value=accepted):
            self.assertTrue(remote.cancel("j1"))

    def test_the_retry_plan_fits_before_the_lease_expires(self):
        self.assertLessEqual(
            offload.GUEST_CANCEL_ATTEMPTS * offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S
            + (offload.GUEST_CANCEL_ATTEMPTS - 1) * offload.GUEST_CANCEL_RETRY_S,
            offload.GUEST_CANCEL_TIMEOUT_S)
        self.assertLess(offload.GUEST_UNPROVEN_S + offload.GUEST_CANCEL_TIMEOUT_S,
                        offload.GUEST_LEASE_TTL_S)
        # #8553 B (cx2) #49547 : le watchdog du prêteur compte depuis le
        # dernier battement, arrêté à la perte (détectée après UNPROVEN) ; il
        # arrête le job avant l'expiration du bail gardé.
        self.assertLess(offload.GUEST_UNPROVEN_S + offload.GUEST_WATCHDOG_S,
                        offload.GUEST_LEASE_TTL_S)


class LifecycleReadTest(unittest.TestCase):
    def test_a_returning_row_refuses_the_host(self):
        conn = mock.MagicMock()
        with mock.patch.object(config_mod, "load", return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect", return_value=conn), \
                mock.patch.object(storage, "of") as of:
            of.return_value.host_lifecycle.get.return_value = {
                "mode": "returning", "claims_open": False}
            self.assertEqual(offload._lifecycle_refusal(HOST), "returning")
        conn.close.assert_called_once()

    def test_an_available_row_lets_the_host_through(self):
        conn = mock.MagicMock()
        with mock.patch.object(config_mod, "load", return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect", return_value=conn), \
                mock.patch.object(storage, "of") as of:
            of.return_value.host_lifecycle.get.return_value = {
                "mode": "available", "claims_open": True,
                "release_state": "busy"}
            self.assertEqual(offload._lifecycle_refusal(HOST), "")

    def test_an_unreadable_lifecycle_is_said_not_fatal(self):
        with mock.patch.object(config_mod, "load",
                               side_effect=RuntimeError("database unreachable")):
            refusal = offload._lifecycle_refusal(HOST)
        self.assertTrue(refusal.startswith(offload.LIFECYCLE_UNREADABLE))
        self.assertIn("database unreachable", refusal)

    def test_a_mediated_config_cannot_prove_eligibility(self):
        cfg = dataclasses.replace(config_mod.Config(), backend="mediated")
        with mock.patch.object(config_mod, "load", return_value=cfg), \
                mock.patch("ameesh.db.connect") as connect:
            self.assertEqual(offload._lifecycle_refusal(HOST),
                             offload.LIFECYCLE_UNPROVEN)
        connect.assert_not_called()

    def test_a_remote_storage_cannot_prove_eligibility(self):
        # #8553 B1 : le contrat médié ne sert que `host_lifecycle.claims_open`,
        # borné à l'hôte de l'exécuteur ; la ligne de l'hôte prêteur est hors
        # de portée. RemoteStorage refuse AVANT tout appel réseau.
        from ameesh.storage.remote.client import RemoteDb
        transport = mock.MagicMock()
        remote_db = RemoteDb(config_mod.Config(), transport)
        with mock.patch.object(config_mod, "load",
                               return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect", return_value=remote_db):
            self.assertEqual(offload._lifecycle_refusal(HOST),
                             offload.LIFECYCLE_UNPROVEN)
        transport.call.assert_not_called()
        transport.session_call.assert_not_called()


class OffloadGateTest(unittest.TestCase):
    """Le client ne lance aucun job, et le repli est consigné."""

    def run_offload(self, refusal, *args):
        opts, argv = offload.parse(["--host", HOST, *args, "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(offload, "_lifecycle_refusal",
                               return_value=refusal), \
                mock.patch.object(offload, "run_local",
                                  return_value=7) as local, \
                mock.patch.object(offload, "Remote") as remote, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        return code, local, remote, stderr.getvalue()

    def test_a_returning_host_falls_back_locally_without_a_job(self):
        code, local, remote, err = self.run_offload("returning", "--fallback", "local")
        self.assertEqual(code, 7)
        local.assert_called_once_with(["true"])
        remote.assert_not_called()
        self.assertIn("refused on %s: host returning" % HOST, err)
        self.assertIn("running on this machine", err)

    def test_no_fallback_returns_tempfail(self):
        code, local, _remote, err = self.run_offload("returning", "--fallback", "none")
        self.assertEqual(code, offload.EX_TEMPFAIL)
        local.assert_not_called()
        self.assertIn("no fallback", err)

    def test_an_open_host_still_goes_remote(self):
        # The refusal is empty: the command must reach the network layer, not
        # the local fallback. A missing repository is enough to stop it there.
        opts, argv = offload.parse(["--host", HOST, "--fallback", "none", "--", "true"])
        with mock.patch.object(offload, "_lifecycle_refusal", return_value=""), \
                mock.patch.object(offload, "run_local") as local, \
                mock.patch.object(offload, "_git", side_effect=offload.OffloadError("x")), \
                contextlib.redirect_stderr(io.StringIO()):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, offload.EX_TEMPFAIL)
        local.assert_not_called()

    def test_an_unreadable_lifecycle_falls_back_locally(self):
        # B de cx2 (#48126) : une lecture en échec ne prouve rien ; repli local.
        opts, argv = offload.parse(["--host", HOST, "--fallback", "local", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(
                offload, "_lifecycle_refusal",
                return_value=offload.LIFECYCLE_UNREADABLE + "database unreachable"), \
                mock.patch.object(offload, "run_local", return_value=0) as local, \
                mock.patch.object(offload, "Remote") as remote, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, 0)
        local.assert_called_once_with(["true"])
        remote.assert_not_called()
        self.assertIn("refused on %s: host eligibility unavailable" % HOST,
                      stderr.getvalue())
        self.assertIn("database unreachable", stderr.getvalue())
        self.assertIn("running on this machine", stderr.getvalue())

    def test_an_unreadable_lifecycle_with_no_fallback_returns_tempfail(self):
        opts, argv = offload.parse(["--host", HOST, "--fallback", "none", "--", "true"])
        with mock.patch.object(
                offload, "_lifecycle_refusal",
                return_value=offload.LIFECYCLE_UNREADABLE + "database unreachable"), \
                mock.patch.object(offload, "run_local") as local, \
                mock.patch.object(offload, "Remote") as remote, \
                contextlib.redirect_stderr(io.StringIO()):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, offload.EX_TEMPFAIL)
        local.assert_not_called()
        remote.assert_not_called()

    def test_a_direct_read_failure_refuses_without_any_remote(self):
        # Témoin demandé : lecture directe en échec, aucun Remote/run.
        opts, argv = offload.parse(["--host", HOST, "--fallback", "local", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(config_mod, "load",
                               return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect",
                           side_effect=RuntimeError("base injoignable")), \
                mock.patch.object(offload, "run_local", return_value=0) as local, \
                mock.patch.object(offload, "Remote") as remote, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, 0)
        local.assert_called_once_with(["true"])
        remote.assert_not_called()
        self.assertIn("refused on %s: host eligibility unavailable" % HOST,
                      stderr.getvalue())
        self.assertIn("base injoignable", stderr.getvalue())

    def test_a_mediated_backend_refuses_without_any_network_call(self):
        # Témoin demandé par la revue B1 : RemoteStorage réel, aucun Remote,
        # aucun appel de transport, repli local consigné.
        from ameesh.storage.remote.client import RemoteDb
        transport = mock.MagicMock()
        remote_db = RemoteDb(config_mod.Config(), transport)
        opts, argv = offload.parse(["--host", HOST, "--fallback", "local", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(config_mod, "load",
                               return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect", return_value=remote_db), \
                mock.patch.object(offload, "run_local", return_value=0) as local, \
                mock.patch.object(offload, "Remote") as remote, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, 0)
        local.assert_called_once_with(["true"])
        remote.assert_not_called()
        transport.call.assert_not_called()
        transport.session_call.assert_not_called()
        self.assertIn("refused on %s: host eligibility unavailable" % HOST,
                      stderr.getvalue())
        self.assertIn("running on this machine", stderr.getvalue())

    def test_a_mediated_backend_with_no_fallback_returns_tempfail(self):
        from ameesh.storage.remote.client import RemoteDb
        remote_db = RemoteDb(config_mod.Config(), mock.MagicMock())
        opts, argv = offload.parse(["--host", HOST, "--fallback", "none", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(config_mod, "load",
                               return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect", return_value=remote_db), \
                mock.patch.object(offload, "run_local") as local, \
                mock.patch.object(offload, "Remote") as remote, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, offload.EX_TEMPFAIL)
        local.assert_not_called()
        remote.assert_not_called()
        self.assertIn("no fallback", stderr.getvalue())


class GuestAdmissionTest(unittest.TestCase):
    """#8553 : l'admission invitée est un bail, pas une session tenue.

    `guest_admit` décide sous le verrou invité (court) : un drain en attente
    ou une ligne fermée refuse ; sinon un bail est posé, renouvelé pendant le
    job et rendu après. Sans preuve de renouvellement, le job est annulé avant
    l'expiration du bail.
    """

    def admission(self, *, admit="", renew="", connect_error=None,
                  admit_error=None, remote=None, state=None):
        conn = mock.MagicMock()
        api = mock.MagicMock()
        if admit_error is not None:
            api.host_lifecycle.guest_admit.side_effect = admit_error
        else:
            api.host_lifecycle.guest_admit.return_value = admit
        if isinstance(renew, list):
            api.host_lifecycle.guest_renew.side_effect = renew
        else:
            api.host_lifecycle.guest_renew.return_value = renew
        patches = [
            mock.patch.object(config_mod, "load", return_value=config_mod.Config()),
            mock.patch("ameesh.db.connect",
                       return_value=conn, side_effect=connect_error),
            mock.patch.object(storage, "is_remote", return_value=False),
            mock.patch.object(storage, "of", return_value=api),
        ]
        guard = offload._GuestAdmission(HOST, remote=remote, state=state)
        return guard, api.host_lifecycle, conn, patches

    def enter(self, patches):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for patch in patches:
            stack.enter_context(patch)

    def test_an_admitted_job_holds_a_lease_and_hands_it_back(self):
        guard, api, conn, patches = self.admission()
        self.enter(patches)
        with guard as refusal:
            self.assertEqual(refusal, "")
            api.guest_admit.assert_called_once_with(
                HOST, guard.token, ttl_s=offload.GUEST_LEASE_TTL_S)
            self.assertFalse(guard.lost)
        api.guest_release.assert_called_once_with(HOST, guard.token)
        # une connexion courte par appel, aucune session tenue pendant le job
        self.assertEqual(conn.close.call_count, 2)

    def test_a_pending_drain_or_a_closed_row_refuses(self):
        for word in ("drain pending", "returning", "claims closed"):
            with self.subTest(word=word):
                guard, api, _conn, patches = self.admission(admit=word)
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    with guard as refusal:
                        self.assertEqual(refusal, word)
                api.guest_release.assert_not_called()

    def test_a_connect_failure_is_unproven_not_a_pass(self):
        guard, _api, _conn, patches = self.admission(
            connect_error=RuntimeError("refus"))
        self.enter(patches)
        with guard as refusal:
            self.assertTrue(refusal.startswith(offload.LIFECYCLE_UNREADABLE))
            self.assertIn("refus", refusal)

    def test_a_database_error_is_unproven_not_a_pass(self):
        guard, _api, _conn, patches = self.admission(
            admit_error=db_mod.DbError("canceling statement due to lock timeout"))
        self.enter(patches)
        with guard as refusal:
            self.assertTrue(refusal.startswith(offload.LIFECYCLE_UNREADABLE))

    def test_a_mediated_backend_cannot_prove_the_lease(self):
        guard = offload._GuestAdmission(HOST)
        with mock.patch.object(config_mod, "load", return_value=dataclasses.replace(
                config_mod.Config(), backend="mediated")), \
                mock.patch("ameesh.db.connect") as connect:
            with guard as refusal:
                self.assertEqual(refusal, offload.LIFECYCLE_UNPROVEN)
        connect.assert_not_called()

    def test_an_older_schema_admits_without_a_lease(self):
        guard, api, _conn, patches = self.admission(
            admit_error=db_mod.DbError(
                'relation "guest_drain_requests" does not exist'))
        self.enter(patches)
        with guard as refusal:
            self.assertEqual(refusal, "")
            self.assertFalse(guard.lost)
        api.guest_release.assert_not_called()

    def wait_lost(self, guard, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not guard.lost:
            time.sleep(0.02)
        return guard.lost

    def test_a_revoked_lease_cancels_the_job_at_once(self):
        remote = mock.Mock()
        guard, _api, _conn, patches = self.admission(
            renew="lease lost", remote=remote, state={"job": "j1"})
        self.enter(patches + [mock.patch.object(offload, "GUEST_RENEW_S", 0.05)])
        with guard as refusal:
            self.assertEqual(refusal, "")
            self.assertTrue(self.wait_lost(guard))
            self.assertEqual(guard.lost_reason, "lease lost")
        remote.cancel.assert_called_once_with(
            "j1", timeout=offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S)

    def test_a_short_outage_keeps_the_job(self):
        remote = mock.Mock()
        guard, api, _conn, patches = self.admission(remote=remote,
                                                    state={"job": "j1"})
        api.guest_renew.side_effect = [db_mod.DbError("coupure"), ""] + [""] * 1000
        self.enter(patches + [mock.patch.object(offload, "GUEST_RENEW_S", 0.05)])
        with guard as refusal:
            self.assertEqual(refusal, "")
            time.sleep(0.4)
            self.assertFalse(guard.lost)
        remote.cancel.assert_not_called()

    def test_an_unproven_renewal_cancels_before_the_lease_expires(self):
        # cx2 : la perte de la base ne laisse jamais le job courir au-delà de
        # la fenêtre de preuve ; le bail, lui, n'expire qu'après.
        self.assertLess(offload.GUEST_UNPROVEN_S + offload.GUEST_CANCEL_TIMEOUT_S,
                        offload.GUEST_LEASE_TTL_S)
        remote = mock.Mock()
        guard, api, _conn, patches = self.admission(remote=remote,
                                                    state={"job": "j1"})
        api.guest_renew.side_effect = db_mod.DbError("base injoignable")
        self.enter(patches + [mock.patch.object(offload, "GUEST_RENEW_S", 0.05),
                              mock.patch.object(offload, "GUEST_UNPROVEN_S", 0.3)])
        with guard as refusal:
            self.assertEqual(refusal, "")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not remote.cancel.called:
                time.sleep(0.02)
            self.assertTrue(guard.lost)
            self.assertIn("base injoignable", guard.lost_reason)
        remote.cancel.assert_called_once_with(
            "j1", timeout=offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S)

    def test_a_stuck_renewal_is_still_lost_for_the_job_loop(self):
        # le fil de renouvellement bloqué ne garde pas le job : `lost` se lit
        # à l'horloge, run_remote annule de lui-même.
        guard, _api, _conn, patches = self.admission()
        self.enter(patches + [mock.patch.object(offload._GuestAdmission, "_watch",
                                                return_value=None),
                              mock.patch.object(offload, "GUEST_UNPROVEN_S", 0.1)])
        with guard as refusal:
            self.assertEqual(refusal, "")
            self.assertFalse(guard.lost)
            time.sleep(0.2)
            self.assertTrue(guard.lost)
        self.assertFalse(guard.lost, "rendu après la fin du job")

    def test_the_exit_waits_for_a_renewal_in_flight(self):
        # auditeur (4) : la jointure couvre un renouvellement borné en cours.
        guard, api, _conn, patches = self.admission()
        started = threading.Event()

        def slow(*_a, **_k):
            started.set()
            time.sleep(0.3)
            return ""

        api.guest_renew.side_effect = slow
        self.enter(patches + [mock.patch.object(offload, "GUEST_RENEW_S", 0.01)])
        with guard as refusal:
            self.assertEqual(refusal, "")
            self.assertTrue(started.wait(2.0))
        self.assertFalse(guard._thread.is_alive())
        api.guest_release.assert_called_once()


class AdmissionGateTest(unittest.TestCase):
    """Le refus d'admission, après l'instantané, ne lance aucun job."""

    def run_offload(self, refusal):
        class Admission:
            def __enter__(self):
                return refusal

            def __exit__(self, *_exc):
                return None

        opts, argv = offload.parse(["--host", HOST, "--fallback", "local", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(offload, "_lifecycle_refusal", return_value=""), \
                mock.patch.object(offload, "_GuestAdmission", return_value=Admission()), \
                mock.patch.object(offload, "_git", return_value="/tmp/repo"), \
                mock.patch.object(offload, "snapshot", return_value="a" * 40), \
                mock.patch.object(offload, "Remote"), \
                mock.patch.object(offload, "push"), \
                mock.patch.object(offload, "run_remote") as remote_run, \
                mock.patch.object(offload, "run_local", return_value=7) as local, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        return code, local, remote_run, stderr.getvalue()

    def test_a_returning_host_refused_by_admission_falls_back(self):
        code, local, remote_run, err = self.run_offload("returning")
        self.assertEqual(code, 7)
        local.assert_called_once_with(["true"])
        remote_run.assert_not_called()
        self.assertIn("refused on %s: host returning" % HOST, err)
        self.assertIn("running on this machine", err)

    def test_a_guard_lost_job_is_not_rerun_locally(self):
        class Admission:
            def __enter__(self):
                return ""

            def __exit__(self, *_exc):
                return None

        opts, argv = offload.parse(["--host", HOST, "--fallback", "local", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(offload, "_lifecycle_refusal", return_value=""), \
                mock.patch.object(offload, "_GuestAdmission", return_value=Admission()), \
                mock.patch.object(offload, "_git", return_value="/tmp/repo"), \
                mock.patch.object(offload, "snapshot", return_value="a" * 40), \
                mock.patch.object(offload, "Remote"), \
                mock.patch.object(offload, "push"), \
                mock.patch.object(offload, "run_remote",
                                  return_value=(0, {"outcome": "guard-lost",
                                                    "reason": "guest lock lost",
                                                    "job": "j1"}, "j1")), \
                mock.patch.object(offload, "run_local") as local, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, offload.EX_TEMPFAIL)
        local.assert_not_called()
        err = stderr.getvalue()
        self.assertIn("stopped on %s: host lease lost" % HOST, err)
        # auditeur (2) : un job annulé n'est pas une VM absente
        self.assertEqual(prevalidation.classify(code, err), "gate-preempted")

    def test_an_unreadable_admission_falls_back_with_the_cause(self):
        code, local, remote_run, err = self.run_offload(
            offload.LIFECYCLE_UNREADABLE + "verrou illisible")
        self.assertEqual(code, 7)
        local.assert_called_once_with(["true"])
        remote_run.assert_not_called()
        self.assertIn("refused on %s: host eligibility unavailable (verrou illisible)"
                      % HOST, err)


class ClassifierTest(unittest.TestCase):
    def test_a_returning_refusal_is_a_gate_refusal(self):
        note = ("ameesh offload: refused on %s: host returning; running on this "
                "machine" % HOST)
        self.assertEqual(prevalidation.classify(offload.EX_TEMPFAIL, note),
                         "gate-preempted")

    def test_an_unreadable_lifecycle_refusal_is_a_gate_refusal(self):
        note = ("ameesh offload: refused on %s: host eligibility unavailable "
                "(database unreachable); running on this machine" % HOST)
        self.assertEqual(prevalidation.classify(offload.EX_TEMPFAIL, note),
                         "gate-preempted")

    def test_an_unproven_eligibility_is_a_gate_refusal(self):
        note = ("ameesh offload: refused on %s: host eligibility unavailable; "
                "running on this machine" % HOST)
        self.assertEqual(prevalidation.classify(offload.EX_TEMPFAIL, note),
                         "gate-preempted")


    def test_a_pending_drain_is_a_gate_refusal(self):
        note = ("ameesh offload: refused on %s: host drain pending; running on "
                "this machine" % HOST)
        self.assertEqual(prevalidation.classify(offload.EX_TEMPFAIL, note),
                         "gate-preempted")


class PrevalidationReadyTest(unittest.TestCase):
    class FakeLifecycle:
        def __init__(self, rows):
            self.rows = rows

        def listing(self):
            return list(self.rows)

    def ready(self, rows):
        pseudo = mock.MagicMock()
        pseudo.host_lifecycle = self.FakeLifecycle(rows)
        with mock.patch.object(storage, "of", return_value=pseudo):
            return calls._ready_prevalidation_hosts(object(), ["a", "b", "c", "d"])

    def test_only_available_open_hosts_are_ready(self):
        ready = self.ready([
            {"host": "a", "mode": "available", "claims_open": True},
            {"host": "b", "mode": "returning", "claims_open": True},
            {"host": "c", "mode": "available", "claims_open": False},
        ])
        self.assertEqual(ready, {"a", "d"})

    def test_an_unreadable_lifecycle_waits_for_nothing(self):
        pseudo = mock.MagicMock()
        pseudo.host_lifecycle.listing.side_effect = RuntimeError("base absente")
        with mock.patch.object(storage, "of", return_value=pseudo):
            self.assertIsNone(calls._ready_prevalidation_hosts(object(), ["a"]))


def reading(load1, *, mode="available", claims_open=True):
    return {"now_ts": 1000.0, "sampled_ts": 970.0, "load1": load1,
            "cpu_count": 8, "gate_state": "available",
            "lifecycle": {"mode": mode, "claims_open": claims_open,
                          "release_state": "busy"}}


class PaquetChoiceTest(unittest.TestCase):
    def setUp(self):
        auto._OFFLOAD.update(at=None, host="", down=set())
        self.addCleanup(auto._OFFLOAD.update, at=None, host="", down=set())

    def test_a_returning_host_is_not_chosen(self):
        host, why = auto.choose_offload_host({
            "ameesh-agents-3": reading(1.0, mode="returning", claims_open=False),
            "ameesh-agents-1": reading(2.0)})
        self.assertEqual(host, "ameesh-agents-1")
        self.assertIn("par cœur", why)

    def test_a_returning_host_alone_says_its_reason(self):
        host, why = auto.choose_offload_host({
            "ameesh-agents-3": reading(1.0, mode="returning", claims_open=False)})
        self.assertEqual(host, "")
        self.assertIn("cycle de vie returning", why)

    def test_closed_claims_are_not_chosen(self):
        host, why = auto.choose_offload_host({
            "ameesh-agents-3": reading(1.0, claims_open=False)})
        self.assertEqual(host, "")
        self.assertIn("cycle de vie claims closed", why)

    def test_the_local_fallback_is_logged_with_the_reason(self):
        with mock.patch.object(auto.shutil, "which", return_value="/bin/ameesh"), \
                mock.patch.object(auto, "_offload_readings",
                                  return_value={"ameesh-agents-3": reading(
                                      1.0, mode="returning", claims_open=False)}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(auto.offload_host(auto.Tooling(
                project="ameesh", hosts=("ameesh-agents-3",))), "")
        self.assertIn("déport des séries heavy : local (ameesh-agents-3 : "
                      "cycle de vie returning)", out.getvalue())

    def test_a_mediated_backend_chooses_local(self):
        from ameesh.storage.remote.client import RemoteDb
        remote_db = RemoteDb(config_mod.Config(), mock.MagicMock())
        with mock.patch.object(auto.shutil, "which", return_value="/bin/ameesh"), \
                mock.patch("ameesh.config.load",
                           return_value=config_mod.Config()), \
                mock.patch("ameesh.db.connect", return_value=remote_db), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(auto.offload_host(auto.Tooling(
                project="ameesh", hosts=("ameesh-agents-3",))), "")
        self.assertIn("déport des séries heavy : local (", out.getvalue())
        self.assertIn("relevés illisibles", out.getvalue())


@unittest.skipUnless(platform.is_linux(),
                     "offload : le côté VM est Linux seulement (L68)")
class _LeaseBench(PgTestCase):
    """Un schéma migré (0619 compris) : les témoins réels de #8553."""

    HOST = "l8553-guest"

    def setUp(self):
        super().setUp()
        self.api = storage.of(self.db).host_lifecycle
        self.set_row("available", True, "busy")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for table in ("guest_admissions", "guest_drain_requests", "host_lifecycle"):
            self.db.execute("DELETE FROM %s WHERE host=%%s" % table, (self.HOST,))

    def set_row(self, mode, claims_open, release_state):
        self.db.execute(
            "INSERT INTO host_lifecycle(host, mode, actor, claims_open, release_state) "
            "VALUES (%s, %s, 'test', %s, %s) "
            "ON CONFLICT (host) DO UPDATE SET mode=excluded.mode, actor='test', "
            "claims_open=excluded.claims_open, release_state=excluded.release_state",
            (self.HOST, mode, claims_open, release_state))

    def live_leases(self) -> int:
        return int(self.db.query(
            "SELECT count(*) AS n FROM guest_admissions WHERE host=%s "
            "AND released_at IS NULL AND expires_at > clock_timestamp()",
            (self.HOST,))[0]["n"])

    def pending(self) -> bool:
        return bool(self.db.query(
            "SELECT 1 AS p FROM guest_drain_requests WHERE host=%s "
            "AND expires_at > clock_timestamp()", (self.HOST,)))

    def guest_config(self):
        return mock.patch.object(config_mod, "load", return_value=self.cfg)


class GuestLeaseStorageTest(_LeaseBench):
    """auditeur (B sur 034dd9c5) : un drain en attente ferme les admissions,
    `--force` révoque les baux ; cx2 (#48159) : le drain attend le bail, pas
    une session."""

    def token(self, n: int) -> str:
        return ("%02d" % n) * 16

    def test_a_drain_waits_for_a_live_lease_and_closes_admissions(self):
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(1), ttl_s=60), "")
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test")
        self.assertIn("1 guest job", str(caught.exception))
        self.assertNotIsInstance(caught.exception, RuntimeError)
        self.assertTrue(self.pending())
        self.assertEqual(self.api.get(self.HOST)["mode"], "available")
        # aucune nouvelle admission tant que le drain attend : pas de famine
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(2), ttl_s=60),
                         "drain pending")
        # le job admis continue
        self.assertEqual(self.api.guest_renew(self.HOST, self.token(1), ttl_s=60), "")
        self.assertTrue(self.api.guest_release(self.HOST, self.token(1)))
        row = self.api.drain(self.HOST, actor="test")
        self.assertEqual(row["mode"], "draining")
        self.assertFalse(self.pending())
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(3), ttl_s=60),
                         "draining")

    def test_a_forced_drain_revokes_the_leases(self):
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(1), ttl_s=60), "")
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(2), ttl_s=60), "")
        row = self.api.drain(self.HOST, actor="test", force_reason="retour urgent")
        self.assertEqual(row["mode"], "draining")
        self.assertEqual(self.live_leases(), 0)
        self.assertEqual(self.api.guest_renew(self.HOST, self.token(1), ttl_s=60),
                         "lease lost")
        self.assertTrue(self.db.query(
            "SELECT 1 AS f FROM ameesh_events WHERE type='host.drain_forced' "
            "AND object=%s", ("host:" + self.HOST,)))

    def test_an_expired_lease_no_longer_holds_the_host(self):
        # le client mort ne rend pas son bail : il expire seul
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(1), ttl_s=1), "")
        with self.assertRaises(host_lifecycle.GuestDrainDeferred):
            self.api.drain(self.HOST, actor="test")
        time.sleep(1.2)
        self.assertEqual(self.api.guest_renew(self.HOST, self.token(1), ttl_s=60),
                         "lease lost")
        self.assertEqual(self.api.drain(self.HOST, actor="test")["mode"], "draining")

    def test_two_guests_share_the_host(self):
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(1), ttl_s=60), "")
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(2), ttl_s=60), "")
        self.assertEqual(self.live_leases(), 2)

    def test_a_renewal_sees_a_host_closed_by_another_path(self):
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(1), ttl_s=60), "")
        self.set_row("lost", False, "draining")
        self.assertEqual(self.api.guest_renew(self.HOST, self.token(1), ttl_s=60),
                         "lost")

    def test_an_old_client_holding_the_shared_lock_defers_readably(self):
        # #8553 N: pendant un rollout mixte, un client ancien tient le verrou
        # partagé pendant tout son job ; le drain ne doit pas échouer en
        # lock_timeout mais être différé, avec une cause lisible.
        holder = db_mod.connect(self.cfg)
        self.addCleanup(holder.close)
        with holder.transaction() as lock_tx:
            lock_tx.query(
                "SELECT 1 AS ok FROM (SELECT pg_advisory_xact_lock_shared("
                "hashtextextended(%s,0))) AS l",
                (host_lifecycle.guest_lock_key(self.HOST),))
            with mock.patch.object(host_lifecycle, "GUEST_LOCK_TIMEOUT", "150ms"):
                with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
                    self.api.drain(self.HOST, actor="test")
        self.assertNotIsInstance(caught.exception, db_mod.DbError)
        self.assertIn("mixed rollout", str(caught.exception))
        self.assertIn(self.HOST, str(caught.exception))
        self.assertTrue(self.pending(), "le marqueur ferme les admissions")
        # le verrou se libère : le drain suivant passe et efface le marqueur
        row = self.api.drain(self.HOST, actor="test")
        self.assertEqual(row["mode"], "draining")
        self.assertFalse(self.pending())

    def test_the_cli_says_deferred_without_a_database_error(self):
        self.assertEqual(self.api.guest_admit(self.HOST, self.token(1), ttl_s=60), "")
        with mock.patch.object(host_lifecycle, "drain",
                               side_effect=host_lifecycle.GuestDrainDeferred("x")), \
                mock.patch.object(config_mod, "load", return_value=self.cfg), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = host_lifecycle.main(["drain", self.HOST])
        self.assertEqual(code, 75)
        self.assertIn("host request deferred", out.getvalue())


class GuestAdmissionWitnessTest(_LeaseBench):
    """Le client offload contre la base réelle : admission, course du retour,
    drain sous un bail tenu, avec et sans `--force`, base perdue."""

    def run_cmd(self, job, *, push=None, fallback="none"):
        opts, argv = offload.parse(
            ["--host", self.HOST, "--fallback", fallback, "--", "true"])
        stderr = io.StringIO()
        with self.guest_config(), \
                mock.patch.object(offload, "_git", return_value="/tmp/offload-repo"), \
                mock.patch.object(offload, "snapshot", return_value="a" * 40), \
                mock.patch.object(offload, "Remote"), \
                mock.patch.object(offload, "push", side_effect=push), \
                mock.patch.object(offload, "run_remote", side_effect=job), \
                mock.patch.object(offload, "run_local", return_value=7) as local, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        return code, local, stderr.getvalue()

    def test_the_lease_lives_through_the_job_and_is_handed_back(self):
        probe = []

        def job(_remote, _words, **_kwargs):
            probe.append(self.live_leases())
            return 0, {"outcome": "done", "exit": 0}, None

        code, _local, err = self.run_cmd(job)
        self.assertEqual(code, 0, err)
        self.assertEqual(probe, [1])
        self.assertEqual(self.live_leases(), 0)

    def test_a_flip_to_returning_after_the_early_read_refuses_the_job(self):
        run_remote = mock.Mock()
        code, local, err = self.run_cmd(
            run_remote, push=lambda *_a, **_k: self.set_row("returning", False, "draining"),
            fallback="local")
        self.assertEqual(code, 7)
        local.assert_called_once_with(["true"])
        run_remote.assert_not_called()
        self.assertIn("refused on %s: host returning" % self.HOST, err)

    def test_a_pending_drain_refuses_a_new_job(self):
        with self.guest_config():
            first = offload._GuestAdmission(self.HOST)
            self.assertEqual(first.__enter__(), "")
            try:
                with self.assertRaises(host_lifecycle.GuestDrainDeferred):
                    self.api.drain(self.HOST, actor="test")
                run_remote = mock.Mock()
                code, local, err = self.run_cmd(run_remote, fallback="local")
            finally:
                first.__exit__(None, None, None)
        self.assertEqual(code, 7)
        run_remote.assert_not_called()
        self.assertIn("refused on %s: host drain pending" % self.HOST, err)
        self.assertEqual(prevalidation.classify(offload.EX_TEMPFAIL, err),
                         "gate-preempted")
        self.assertEqual(self.api.drain(self.HOST, actor="test")["mode"], "draining")

    def witness_cancel(self, remote, order=None):
        # Mock sets `called` BEFORE running `side_effect` (#10025): the
        # witness waits for an event set at the end of the side effect, so
        # whatever the cancellation records is visible when it returns.
        cancelled = threading.Event()

        def cancel(*_a, **_k):
            if order is not None:
                order.append("cancel")
            cancelled.set()
            return True
        remote.cancel.side_effect = cancel
        return cancelled

    def wait_lost(self, guard, cancelled, timeout=10.0):
        # `guard.lost` is computed from the last proven renewal and can be
        # true before the watch thread has run `_abandon`/`cancel_job`; the
        # witness waits for the cancellation itself, not just the predicate.
        return cancelled.wait(timeout) and guard.lost

    def test_a_forced_drain_cancels_the_running_job(self):
        remote = mock.Mock()
        cancelled = self.witness_cancel(remote)
        guard = offload._GuestAdmission(self.HOST, remote=remote,
                                        state={"job": "j-witness"})
        with self.guest_config(), mock.patch.object(offload, "GUEST_RENEW_S", 0.1):
            self.assertEqual(guard.__enter__(), "")
            try:
                row = self.api.drain(self.HOST, actor="test",
                                     force_reason="retour urgent")
                self.assertEqual(row["mode"], "draining")
                self.assertTrue(self.wait_lost(guard, cancelled), "révocation non vue")
            finally:
                guard.__exit__(None, None, None)
        self.assertEqual(guard.lost_reason, "lease lost")
        remote.cancel.assert_called_once_with(
            "j-witness", timeout=offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S)

    def test_a_lost_database_cancels_the_job_before_the_drain_can_pass(self):
        # cx2 (#48159) : la base devient injoignable pour le client pendant le
        # job. Le bail reste vivant, le drain attend ; le client annule le
        # job dans sa fenêtre de preuve ; le drain ne passe qu'après
        # l'expiration du bail, donc après l'annulation.
        order = []
        remote = mock.Mock()
        cancelled = self.witness_cancel(remote, order)
        guard = offload._GuestAdmission(self.HOST, remote=remote,
                                        state={"job": "j-witness"})
        # port 9 : refusé à la connexion, comme une base tombée
        unreachable = dataclasses.replace(
            self.cfg, dsn="postgresql://agent_mesh@127.0.0.1:9/agent_mesh",
            connect_timeout=1.0)
        with mock.patch.object(offload, "GUEST_LEASE_TTL_S", 4.0), \
                mock.patch.object(offload, "GUEST_RENEW_S", 0.1), \
                mock.patch.object(offload, "GUEST_UNPROVEN_S", 1.0):
            with self.guest_config() as load:
                self.assertEqual(guard.__enter__(), "")
                try:
                    load.return_value = unreachable
                    with self.assertRaises(host_lifecycle.GuestDrainDeferred):
                        self.api.drain(self.HOST, actor="test")
                    self.assertTrue(self.wait_lost(guard, cancelled), "perte non détectée")
                    self.assertEqual(order, ["cancel"])
                    with self.assertRaises(host_lifecycle.GuestDrainDeferred):
                        self.api.drain(self.HOST, actor="test")
                    deadline = time.monotonic() + 10.0
                    row = None
                    while row is None and time.monotonic() < deadline:
                        try:
                            row = self.api.drain(self.HOST, actor="test")
                        except host_lifecycle.GuestDrainDeferred:
                            time.sleep(0.2)
                    order.append("drain")
                finally:
                    guard.__exit__(None, None, None)
        self.assertEqual(row["mode"], "draining")
        self.assertEqual(order, ["cancel", "drain"])


@unittest.skipUnless(platform.is_linux(),
                     "offload : le côté VM est Linux seulement (L68)")
class OffloadCliWitnessTest(_LeaseBench):
    """Le CLI réel (`ameesh offload run`) et sa VM factice, sur la base migrée."""

    HOST = "l8553-cli"

    def setUp(self):
        super().setUp()
        # le banc offload (VM factice, dépôt) ; son propre `tmp`
        self.box = OffloadBase("run")
        self.box.setUp()
        self.addCleanup(self.box.doCleanups)

    def env(self):
        env = self.box.env(self.HOST)
        env["AMEESH_SCHEMA"] = self.schema
        return env

    def offload(self, *argv):
        return subprocess.run([AMEESH, "offload", "run", "--host", self.HOST, *argv],
                              cwd=self.box.repo, env=self.env(),
                              capture_output=True, text=True, timeout=60)

    def test_a_returning_host_gets_no_guest_job(self):
        self.set_row("returning", False, "draining")
        res = self.offload("--", "sh", "-c", "echo local")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "local\n")
        self.assertIn("refused on %s: host returning" % self.HOST, res.stderr)
        self.assertEqual(self.box.journal(), [])

    def test_an_available_open_host_still_gets_the_job(self):
        res = self.offload("--", "sh", "-c", 'echo "$PWD"')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.stdout.startswith(self.box.vm), res.stderr)
        self.assertTrue(self.box.journal())
        self.assertEqual(self.live_leases(), 0, "bail rendu après le job")

    def test_a_drain_under_a_running_job_waits_then_force_cancels_it(self):
        proc = subprocess.Popen(
            [AMEESH, "offload", "run", "--host", self.HOST, "--fallback", "none",
             "--", "sh", "-c", "sleep 60"],
            cwd=self.box.repo, env=self.env(), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not self.box.running_jobs():
            time.sleep(0.1)
        self.assertTrue(self.box.running_jobs(), "le job invité n'a pas démarré")
        self.assertEqual(self.live_leases(), 1)
        # sans --force : différé, l'hôte reste ouvert au job, fermé aux autres
        with self.assertRaises(host_lifecycle.GuestDrainDeferred):
            self.api.drain(self.HOST, actor="test")
        self.assertTrue(self.pending())
        self.assertEqual(self.api.get(self.HOST)["mode"], "available")
        self.assertTrue(self.box.running_jobs())
        # avec --force : le bail est révoqué, le client annule le job
        row = self.api.drain(self.HOST, actor="test", force_reason="retour urgent")
        self.assertEqual(row["mode"], "draining")
        _out, err = proc.communicate(timeout=offload.GUEST_RENEW_S + 30)
        self.assertEqual(proc.returncode, offload.EX_TEMPFAIL, err)
        self.assertIn("host lease lost", err)
        self.assertNotIn("running on this machine", err)
        self.assertEqual(prevalidation.classify(proc.returncode, err),
                         "gate-preempted")
        outcomes = [entry.get("outcome") for entry in self.box.journal()]
        self.assertIn("cancelled", outcomes, outcomes)


@unittest.skipUnless(platform.is_linux(),
                     "offload : le côté VM est Linux seulement (L68)")
class GuestWatchdogWitnessTest(_LeaseBench):
    """#8553 B (cx2) : un client suspendu (SIGSTOP) ne peut ni renouveler son
    bail ni annuler son job. Le prêteur arrête le job lui-même, avant
    l'expiration du bail ; le drain ne passe donc qu'après un arrêt effectif.
    """

    HOST = "l8553-watchdog"

    def setUp(self):
        super().setUp()
        self.box = OffloadBase("run")
        self.box.setUp()
        self.addCleanup(self.box.doCleanups)

    def client(self):
        # le vrai client, avec des fenêtres courtes pour que le témoin tienne
        # en secondes : même chemin de code que le CLI.
        script = (
            "import sys\n"
            "from ameesh import offload\n"
            "offload.GUEST_LEASE_TTL_S = 4.0\n"
            "offload.GUEST_WATCHDOG_S = 2.0\n"
            "offload.GUEST_RENEW_S = 0.2\n"
            "sys.exit(offload.main(['run', '--host', %r, '--fallback', 'none',"
            " '--', 'sh', '-c', 'sleep 60']))\n" % self.HOST)
        env = self.box.env(self.HOST)
        env["AMEESH_SCHEMA"] = self.schema
        return subprocess.Popen([sys.executable, "-c", script],
                                cwd=self.box.repo, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def stop_client(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def test_a_suspended_client_job_is_stopped_before_the_drain(self):
        proc = self.client()
        self.addCleanup(self.stop_client, proc)
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not self.box.running_jobs():
            time.sleep(0.1)
        self.assertTrue(self.box.running_jobs(), "le job invité n'a pas démarré")
        self.assertEqual(self.live_leases(), 1)
        # suspension du client : plus de renouvellement du bail ni du
        # watchdog de session ; sa session SSH et le job vivent encore.
        os.kill(proc.pid, signal.SIGSTOP)
        entry = self.box.wait_for_journal_entry(timeout=15.0)
        self.assertIsNotNone(entry, "le prêteur n'a pas arrêté le job suspendu")
        self.assertEqual(entry["outcome"], "cancelled", entry)
        self.assertIn("lease not renewed", entry["reason"])
        # Le journal précède le nettoyage du répertoire que running_jobs lit.
        deadline = time.monotonic() + 15.0
        while self.box.running_jobs() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.box.running_jobs(), [])
        # le bail de la base expire après l'arrêt effectif : le drain passe.
        deadline = time.monotonic() + 15.0
        while self.live_leases() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.live_leases(), 0)
        self.assertEqual(self.api.drain(self.HOST, actor="test")["mode"], "draining")


class RunRemoteGuardTest(unittest.TestCase):
    """#8553 cx2 : le job est annulé quand son admission est perdue."""

    def test_a_lost_guest_lock_cancels_the_job(self):
        nonce = "0123456789abcdef" * 2
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "fake-ssh")
            with open(script, "w") as fh:
                fh.write("#!/bin/sh\n"
                         "printf 'ameesh-offload: %s session\\n' %s >&2\n"
                         "printf 'ameesh-offload: %s job j1\\n' %s >&2\n"
                         "exec sleep 30\n" % (nonce, nonce, nonce, nonce))
            os.chmod(script, 0o755)
            remote = mock.Mock()
            remote.host = "vm"
            remote.argv.return_value = ["/bin/sh", script]
            remote.cancel = mock.Mock()
            job_state: dict = {}
            guard = offload._GuestAdmission("vm", remote=remote, state=job_state)

            def flip():
                time.sleep(0.2)
                guard.lost_reason = "lease lost"
                guard._lost = True

            threading.Thread(target=flip, daemon=True).start()
            # la boucle du job réagit d'elle-même : l'annulation n'est envoyée
            # que par elle ici (le faux ssh dormirait 30 s)
            _rc, result, job = offload.run_remote(
                remote, ["run"], guard=guard, job_state=job_state)
            self.assertEqual(job, "j1")
            self.assertEqual(result["outcome"], "guard-lost")
            self.assertIn("lease lost", result["reason"])
            remote.cancel.assert_called_once_with(
                "j1", timeout=offload.GUEST_CANCEL_ATTEMPT_TIMEOUT_S)

    def test_the_lender_watchdog_is_armed_before_the_bounded_cancel(self):
        # #49547 : le watchdog du prêteur compte depuis le dernier battement.
        # S'il continuait pendant les 30 s de cancel, il expirerait après le
        # bail gardé ; il est arrêté avant les tentatives.
        order = []
        nonce = "0123456789abcdef" * 2

        class Beat:
            def __init__(self, proc):
                self.proc = proc

            def start(self):
                return self

            def stop(self):
                order.append("beat-stop")

        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "fake-ssh")
            with open(script, "w") as fh:
                fh.write("#!/bin/sh\n"
                         "printf 'ameesh-offload: %s session\\n' %s >&2\n"
                         "printf 'ameesh-offload: %s job j1\\n' %s >&2\n"
                         "exec sleep 30\n" % (nonce, nonce, nonce, nonce))
            os.chmod(script, 0o755)
            remote = mock.Mock()
            remote.host = "vm"
            remote.argv.return_value = ["/bin/sh", script]
            remote.cancel = mock.Mock(return_value=True)
            job_state: dict = {}
            guard = offload._GuestAdmission("vm", remote=remote, state=job_state)
            real_cancel = guard.cancel_job

            def cancel(**kwargs):
                order.append("cancel")
                return real_cancel(**kwargs)

            guard.cancel_job = cancel

            def flip():
                time.sleep(0.2)
                guard.lost_reason = "lease lost"
                guard._lost = True

            threading.Thread(target=flip, daemon=True).start()
            with mock.patch.object(offload, "_LeaseBeat", Beat):
                _rc, result, _job = offload.run_remote(
                    remote, ["run"], guard=guard, job_state=job_state,
                    lease_ttl=offload.GUEST_WATCHDOG_S)
        self.assertEqual(result["outcome"], "guard-lost")
        self.assertLess(order.index("beat-stop"), order.index("cancel"), order)

    def test_a_result_that_arrived_first_stands(self):
        # le job a fini avant la perte : son résultat n'est pas réécrit. Le
        # bail est perdu pendant que le résultat est déjà lu (une perte
        # *avant* le départ ne lance aucun job depuis #49311).
        guard = offload._GuestAdmission("vm")
        guard.admitted = True
        guard._last_ok = time.monotonic()
        self.assertFalse(guard.lost)
        nonce = "0123456789abcdef" * 2
        result_doc = {"outcome": "done", "exit": 0, "job": "j1"}
        result_doc["mac"] = offload.result_mac(nonce, result_doc)
        lines = ["ameesh-offload: %s session" % nonce,
                 "ameesh-offload: %s job j1" % nonce,
                 "ameesh-offload: %s result %s" % (nonce, json.dumps(result_doc))]
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "fake-ssh")
            with open(script, "w") as fh:
                fh.write("#!/bin/sh\n" + "".join(
                    "printf '%%s\\n' %s >&2\n" % shlex.quote(line)
                    for line in lines) + "sleep 0.3\n")
            os.chmod(script, 0o755)
            remote = mock.Mock()
            remote.host = "vm"
            remote.argv.return_value = ["/bin/sh", script]

            def lose():
                time.sleep(0.05)
                guard._lost = True

            threading.Thread(target=lose, daemon=True).start()
            _rc, result, _job = offload.run_remote(
                remote, ["run"], guard=guard, job_state={})
        self.assertEqual(result["outcome"], "done")
        # #49546 : le résultat authentifié est la preuve de fin que
        # l'admission lit pour rendre le bail ; la session, elle, a démarré.
        self.assertTrue(guard.state.get("session_started"))
        self.assertTrue(guard.state.get("result_seen"))

    def test_a_lease_lost_before_the_start_starts_no_job(self):
        # #49311 : le client a été suspendu après l'admission ; au réveil, le
        # bail est perdu et le job ne doit pas démarrer du tout.
        guard = offload._GuestAdmission("vm")
        guard.admitted = True
        guard._last_ok = time.monotonic() - offload.GUEST_UNPROVEN_S - 1
        self.assertTrue(guard.lost)
        remote = mock.Mock()
        remote.host = "vm"
        remote.cancel = mock.Mock()
        _rc, result, job = offload.run_remote(
            remote, ["run"], guard=guard, job_state={})
        self.assertIsNone(job)
        self.assertEqual(result["outcome"], "guard-lost")
        self.assertIn("before the job started", result["reason"])
        remote.argv.assert_not_called()
        remote.cancel.assert_not_called()


#: The N-1 lender shell (before #8553): it accepts a `run` with no admission
#: and no lease, starts the command and keeps no watchdog. The witness below
#: runs it for real, with the wire request an old client sends (no
#: `--lease-ttl`), so the new drain faces an old job the database cannot see.
OLD_SHELL = r'''#!/usr/bin/env python3
# N-1 guest shell: exactly what the new drain must not overlook.
import json, os, secrets, shlex, subprocess, sys
root = os.environ["AMEESH_OLD_GUEST_ROOT"]
words = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
if not words or words[0] != "run" or "--" not in words:
    sys.exit(2)
argv = words[words.index("--") + 1:]
job = "old-" + secrets.token_hex(3)
job_dir = os.path.join(root, "jobs", job)
os.makedirs(job_dir, exist_ok=True)
with open(os.path.join(job_dir, "meta.json"), "w") as fh:
    json.dump({"job": job, "state": "running", "shell_pid": os.getpid()}, fh)
nonce = secrets.token_hex(16)
sys.stderr.write("ameesh-offload: %s session\n" % nonce)
sys.stderr.write("ameesh-offload: %s job %s\n" % (nonce, job))
sys.stderr.flush()
rc = subprocess.call(argv)
sys.stderr.write("ameesh-offload: %s result %s\n" % (
    nonce, json.dumps({"job": job, "outcome": "done", "exit": rc})))
sys.exit(rc)
'''


@unittest.skipUnless(platform.is_linux(),
                     "offload : le côté VM est Linux seulement (L68)")
class NMinusOneBarrierTest(_LeaseBench):
    """#8553 B de cx2 sur f9829ad5 : un ancien client et une ancienne
    coquille lancent un job sans admission ni bail ; le nouveau drain ne doit
    pas retirer l'hôte sous ce job.

    Le prêteur est ici son propre témoin : `guest_jobs` compte les coquilles
    vivantes (dont celle d'avant) et `guest_shell` porte l'empreinte de la
    coquille installée. Le drain exige du *même* relevé frais zéro job et
    l'empreinte de sa release ; une coquille d'avant ou un job en cours le
    diffère, et le marqueur « drain en attente » ferme les admissions.
    """

    HOST = "l8553-n1"

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp(prefix="l8553-n1-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(self._clean_readings)
        self.old_shell = os.path.join(self.root, "ameesh-offload-shell")
        with open(self.old_shell, "w", encoding="utf-8") as fh:
            fh.write(OLD_SHELL)
        os.chmod(self.old_shell, 0o755)
        with open(self.old_shell, "rb") as fh:
            self.old_digest = hashlib.sha256(fh.read()).hexdigest()
        os.makedirs(os.path.join(self.root, "jobs"))
        self.vm = os.path.join(self.root, "vm")
        os.makedirs(os.path.join(self.vm, "profiles"))
        self.config_path = os.path.join(self.vm, "offload.json")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump({"root": self.vm, "profiles": os.path.join(self.vm, "profiles"),
                       "slots": 1, "scope": False, "max_job_seconds": 60,
                       "gate": {"mode": "none"}}, fh)

    def _clean_readings(self):
        self.db.execute("DELETE FROM host_resources WHERE host=%s", (self.HOST,))

    @staticmethod
    def _new_digest():
        with open(offload_shell.__file__, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()

    def record(self, *, jobs, shell, protocol=None, age_s=0):
        """A reading of the lender, as its runner publishes it."""
        if age_s:
            self.db.execute(
                "INSERT INTO host_resources(host, sampled_at, guest_jobs,"
                " guest_shell, guest_shell_protocol) "
                "VALUES (%s, clock_timestamp()-make_interval(secs=>%s), %s, %s, %s)",
                (self.HOST, float(age_s), jobs, shell, protocol))
        else:
            storage.of(self.db).hosts.record(
                {"host": self.HOST, "guest_jobs": jobs, "guest_shell": shell,
                 "guest_shell_protocol": protocol})

    def start_old_job(self):
        """An old client's request, served by the old shell: a real job."""
        env = dict(os.environ, AMEESH_OLD_GUEST_ROOT=self.root,
                   SSH_ORIGINAL_COMMAND="run acme/widget %s -- sleep 60"
                   % ("a" * 40))
        proc = subprocess.Popen([sys.executable, self.old_shell], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        self.addCleanup(self.stop, proc)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._old_jobs():
                return proc
            time.sleep(0.05)
        self.fail("l'ancienne coquille n'a pas démarré son job")

    def _old_jobs(self):
        jobs = os.path.join(self.root, "jobs")
        found = []
        for name in os.listdir(jobs) if os.path.isdir(jobs) else ():
            try:
                with open(os.path.join(jobs, name, "meta.json")) as fh:
                    if json.load(fh).get("state") == "running":
                        found.append(name)
            except (OSError, ValueError):
                pass
        return found

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
        proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def run_shell(self, command):
        env = dict(os.environ, SSH_ORIGINAL_COMMAND=command,
                   PYTHONPATH=os.path.join(REPO, "src"))
        # A shell spawned inside a guest job would otherwise inherit that
        # job's session stdin: its own guard refuses a stream held by another
        # process (exit 70) before it can answer. Give it its own stdin.
        return subprocess.run(
            [sys.executable, "-m", "ameesh.platform.offload_shell",
             "--config", self.config_path],
            env=env, capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL)

    def test_the_new_shell_refuses_an_old_client_and_publishes_its_protocol(self):
        # the old client's wire request (no --lease-ttl) against the new shell
        proc = self.run_shell("run acme/widget %s -- echo hi" % ("a" * 40))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("--lease-ttl is required", proc.stderr)
        self.assertFalse(self._old_jobs())
        self.assertFalse(os.path.isdir(os.path.join(self.vm, "jobs"))
                         and os.listdir(os.path.join(self.vm, "jobs")))
        # the updated shell says so, an N-1 one has no such field
        status = self.run_shell("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        host = json.loads(status.stdout.splitlines()[0])["host"]
        self.assertEqual(host["shell"]["protocol"], offload_shell.SHELL_PROTOCOL)

    def test_an_old_job_blocks_the_drain_with_the_new_shell_installed(self):
        # the shell is updated, but the job started by the old one still runs:
        # the same reading counts it and carries the new digest.
        proc = self.start_old_job()
        self.assertTrue(self._old_jobs())
        self.record(jobs=1, shell=self._new_digest())
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test", guest_lending=True,
                           guest_evidence_age_s=180)
        self.assertIn("live guest job", str(caught.exception))
        self.assertTrue(self.pending())
        self.assertEqual(self.api.get(self.HOST)["mode"], "available")
        self.assertIsNone(proc.poll())
        # the old job is gone; a fresh reading proves it: the drain proceeds
        self.stop(proc)
        self.record(jobs=0, shell=self._new_digest())
        self.assertEqual(self.api.drain(self.HOST, actor="test",
                                        guest_lending=True,
                                        guest_evidence_age_s=180)["mode"],
                         "draining")
        self.assertFalse(self.pending())

    def test_an_old_installed_shell_blocks_the_drain_until_updated(self):
        self.record(jobs=0, shell=self.old_digest)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test")
        self.assertIn("not this release's", str(caught.exception))
        self.assertEqual(self.api.get(self.HOST)["mode"], "available")
        self.assertTrue(self.pending())
        self.record(jobs=0, shell=self._new_digest())
        self.assertEqual(self.api.drain(self.HOST, actor="test")["mode"],
                         "draining")

    def test_a_missing_reading_defers_a_declared_lending_host(self):
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test", guest_lending=True)
        self.assertIn("no host reading", str(caught.exception))
        self.assertTrue(self.pending())
        # the operator's explicit override still withdraws the host
        self.assertEqual(self.api.drain(self.HOST, actor="test",
                                        guest_lending=True,
                                        force_reason="retour urgent")["mode"],
                         "draining")
        self.assertFalse(self.pending())

    def test_a_stale_reading_is_not_a_proof(self):
        self.record(jobs=0, shell=self._new_digest(), age_s=3600)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test", guest_lending=True,
                           guest_evidence_age_s=180)
        self.assertIn("too old", str(caught.exception))

    def test_a_host_without_a_guest_shell_keeps_the_historical_drain(self):
        # a regular host runs the new runner (guest_jobs), has no guest shell
        self.record(jobs=0, shell="")
        self.assertEqual(self.api.drain(self.HOST, actor="test")["mode"],
                         "draining")
        self.assertFalse(self.pending())

    def test_a_staggered_release_shell_that_speaks_the_lease_drains(self):
        # #9585: another release installed this shell (different bytes), but
        # it speaks the lease protocol and no guest job runs: the return is
        # not held until every lender is reinstalled byte for byte.
        self.record(jobs=0, shell="ef" * 32,
                    protocol=offload_shell.LEASE_PROTOCOL)
        self.assertEqual(self.api.drain(self.HOST, actor="test")["mode"],
                         "draining")
        self.assertFalse(self.pending())
        self.assertIsNone(self.api.guest_drain(self.HOST))

    def test_a_shell_from_before_the_lease_still_defers(self):
        # #49320 is not reopened: a shell whose protocol predates the lease
        # may start an unsupervised job, so it still defers the drain.
        self.record(jobs=0, shell="ef" * 32,
                    protocol=offload_shell.LEASE_PROTOCOL - 1)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test")
        self.assertIn("protocol %d" % (offload_shell.LEASE_PROTOCOL - 1),
                      str(caught.exception))
        self.assertTrue(self.pending())
        marker = self.api.guest_drain(self.HOST)
        self.assertIsNotNone(marker)
        self.assertIn("protocol %d" % (offload_shell.LEASE_PROTOCOL - 1),
                      marker["reason"])
        self.assertEqual(marker["actor"], "test")
        self.assertEqual(self.api.get(self.HOST)["mode"], "available")

    def test_an_absent_protocol_with_a_foreign_digest_defers(self):
        # a runner too old to publish the protocol proves nothing about a
        # shell that is not this release's; the reading is not guessed.
        self.record(jobs=0, shell="ef" * 32)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred) as caught:
            self.api.drain(self.HOST, actor="test")
        self.assertIn("protocol is unknown", str(caught.exception))
        self.assertTrue(self.pending())

    def test_the_deferral_reason_is_journaled_once_per_change(self):
        # `ameesh_events` has a retention guard: count only the events this
        # test writes, by id, and leave the earlier ones in place.
        before = {row["id"] for row in self.db.query(
            "SELECT id FROM ameesh_events WHERE type='host.drain_deferred'"
            " AND object=%s", ("host:" + self.HOST,))}

        def fresh():
            return [row for row in self.db.query(
                "SELECT id, data FROM ameesh_events"
                " WHERE type='host.drain_deferred' AND object=%s ORDER BY id",
                ("host:" + self.HOST,)) if row["id"] not in before]

        self.record(jobs=0, shell="ef" * 32,
                    protocol=offload_shell.LEASE_PROTOCOL - 1)
        for _ in range(2):
            with self.assertRaises(host_lifecycle.GuestDrainDeferred):
                self.api.drain(self.HOST, actor="test")
        events = fresh()
        self.assertEqual(len(events), 1, events)
        self.assertIn("protocol %d" % (offload_shell.LEASE_PROTOCOL - 1),
                      events[0]["data"]["reason"])
        # another cause is a new event; the marker follows the latest one
        self.record(jobs=2, shell="ef" * 32,
                    protocol=offload_shell.LEASE_PROTOCOL - 1)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred):
            self.api.drain(self.HOST, actor="test")
        events = fresh()
        self.assertEqual(len(events), 2, events)
        self.assertIn("2 live guest job", events[1]["data"]["reason"])
        self.assertIn("2 live guest job",
                      self.api.guest_drain(self.HOST)["reason"])

    def test_an_expired_deferral_marker_is_not_shown(self):
        self.record(jobs=0, shell="ef" * 32,
                    protocol=offload_shell.LEASE_PROTOCOL - 1)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred):
            self.api.drain(self.HOST, actor="test")
        self.assertIsNotNone(self.api.guest_drain(self.HOST))
        # an expired marker is not a live cause; move the whole window past
        # (the table keeps `expires_at > requested_at`).
        self.db.execute(
            "UPDATE guest_drain_requests SET"
            " requested_at=clock_timestamp()-interval '2 hours',"
            " expires_at=clock_timestamp()-interval '1 hour' WHERE host=%s",
            (self.HOST,))
        self.assertIsNone(self.api.guest_drain(self.HOST))

    def test_host_status_shows_the_pending_drain_reason(self):
        self.record(jobs=0, shell="ef" * 32,
                    protocol=offload_shell.LEASE_PROTOCOL - 1)
        with self.assertRaises(host_lifecycle.GuestDrainDeferred):
            self.api.drain(self.HOST, actor="test")
        real_connect = db_mod.connect
        out = io.StringIO()
        with mock.patch.object(host_lifecycle.config, "load",
                               return_value=self.cfg), \
                mock.patch.object(host_lifecycle.db_mod, "connect",
                                  side_effect=lambda _cfg: real_connect(self.cfg)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(host_lifecycle.main(["status", self.HOST]), 0)
        row = json.loads(out.getvalue())[0]
        self.assertIn("protocol %d" % (offload_shell.LEASE_PROTOCOL - 1),
                      row["guest_drain"]["reason"])
