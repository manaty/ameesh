# SPDX-License-Identifier: AGPL-3.0-only
"""#8553 — pas de job invité vers un hôte en retour ou en drainage.

Constat du 29/11 : AG3 revenait d'un arrêt automatique (`returning`, prises
fermées, sonde de santé en cours) quand un runner d'AG2 y a déporté une
prévalidation Nexlink. Le job invité a occupé l'hôte pendant la réconciliation.

La règle est celle de `host_lifecycle` : un hôte ne reçoit un job d'offload que
si sa ligne est `available` avec ses prises ouvertes (ligne absente : jamais
retiré). Elle est lue avant l'instantané, par le client (`ameesh offload`) et
par les deux choix automatiques (composeur de paquets, prévalidation #8537).
"""
from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from ameesh import config as config_mod
from ameesh import db as db_mod
from ameesh import host_lifecycle, offload, platform, prevalidation
from ameesh import prevalidation_calls as calls
from ameesh import storage

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_l159b_offload import AMEESH, OffloadBase
from tests.support import TEST_DSN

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
    """#8553 B de cx2 (#48144) : la lecture finale est dans le verrou invité.

    Le verrou `host-guest:<hôte>` est tenu pour toute la durée du job ; un
    drain qui l'a pris fait refuser l'admission, un job qui l'a pris fait
    différer le drain. La lecture de `host_lifecycle` qui décide se fait
    *après* l'acquisition, donc aucun passage en `returning` entre la première
    lecture et le départ du job ne peut glisser.
    """

    def admission(self, *, lock_ok=True, row=None, connect_error=None,
                  read_error=None):
        conn = mock.MagicMock()
        tx = mock.MagicMock()
        conn.transaction.return_value.__enter__.return_value = tx
        tx.query.side_effect = [[], [{"pid": 4242, "ok": lock_ok}]]
        lifecycle = mock.MagicMock()
        lifecycle.host_lifecycle.get.return_value = row
        if read_error is not None:
            of_patch = mock.patch.object(storage, "of", side_effect=read_error)
        else:
            of_patch = mock.patch.object(storage, "of", return_value=lifecycle)
        patches = [
            mock.patch.object(config_mod, "load", return_value=config_mod.Config()),
            mock.patch("ameesh.db.connect",
                       return_value=conn, side_effect=connect_error),
            mock.patch.object(storage, "is_remote", return_value=False),
            # the supervision thread is the DB witness's job; unit mocks
            # would exhaust their query side effects.
            mock.patch.object(offload._GuestAdmission, "_watch", return_value=None),
            of_patch,
        ]
        return conn, tx, patches

    def test_a_free_host_is_admitted_and_the_lock_is_released_after(self):
        conn, _tx, patches = self.admission(
            row={"mode": "available", "claims_open": True})
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with offload._GuestAdmission(HOST) as admission:
                self.assertEqual(admission, "")
            conn.close.assert_called_once()
            conn.transaction.return_value.__exit__.assert_called_once()

    def test_a_drain_holding_the_exclusive_lock_refuses_the_host(self):
        conn, _tx, patches = self.admission(lock_ok=False)
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with offload._GuestAdmission(HOST) as admission:
                self.assertEqual(admission, offload.LIFECYCLE_UNPROVEN)
            conn.close.assert_called_once()

    def test_the_row_is_read_inside_the_lock(self):
        # The refusal only exists because the read happens after the lock: a
        # row turned `returning` after the early check is still caught here.
        _conn, tx, patches = self.admission(
            row={"mode": "returning", "claims_open": False})
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with offload._GuestAdmission(HOST) as admission:
                self.assertEqual(admission, "returning")
        self.assertTrue(any("pg_try_advisory_xact_lock_shared" in str(call)
                            for call in tx.query.call_args_list))

    def test_a_read_failure_inside_the_lock_is_unproven_not_a_pass(self):
        _conn, _tx, patches = self.admission(
            read_error=RuntimeError("base coupée"))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with offload._GuestAdmission(HOST) as admission:
                self.assertTrue(admission.startswith(offload.LIFECYCLE_UNREADABLE))
                self.assertIn("base coupée", admission)

    def test_the_admission_lock_is_shared_between_guest_jobs(self):
        # auditeur (#238069): plusieurs invités cohabitent dans les places de
        # l'hôte ; seul `drain` prend la clé en exclusif.
        _conn, tx, patches = self.admission(
            row={"mode": "available", "claims_open": True})
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with offload._GuestAdmission(HOST) as admission:
                self.assertEqual(admission, "")
        lock_sql = [str(call) for call in tx.query.call_args_list
                    if "advisory" in str(call)]
        self.assertTrue(lock_sql)
        self.assertTrue(all("pg_try_advisory_xact_lock_shared" in sql
                            for sql in lock_sql))
        self.assertFalse(any("pg_try_advisory_xact_lock(" in sql
                             for sql in lock_sql))

    def test_a_connect_failure_is_unproven_not_a_pass(self):
        _conn, _tx, patches = self.admission(connect_error=RuntimeError("refus"))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with offload._GuestAdmission(HOST) as admission:
                self.assertTrue(admission.startswith(offload.LIFECYCLE_UNREADABLE))
                self.assertIn("refus", admission)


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
        self.assertIn("guest lock lost on %s" % HOST, stderr.getvalue())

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
class HostLifecycleWitnessTest(OffloadBase):
    """Le témoin réel : une ligne `returning` dans la base du banc.

    Il ne tourne que sur un banc migré (la table `host_lifecycle` existe) ;
    ailleurs le geste est couvert par les témoins unitaires ci-dessus, qui
    n'inventent ni table ni schéma.
    """

    HOST = "l8553-returning"

    def setUp(self):
        super().setUp()
        conn = None
        try:
            cfg = dataclasses.replace(config_mod.load(), dsn=TEST_DSN)
            conn = db_mod.connect(cfg, writer=False)
            conn.query("SELECT 1 FROM host_lifecycle LIMIT 0")
        except Exception as exc:  # noqa: BLE001 - banc non migré
            if conn is not None:
                conn.close()
            self.skipTest("banc sans table host_lifecycle (%s)" % exc)
        self.conn = conn
        self.addCleanup(self._cleanup)
        self.set_row("returning", False, "draining")

    def _cleanup(self):
        try:
            self.conn.execute("DELETE FROM host_lifecycle WHERE host=%s", (self.HOST,))
        finally:
            self.conn.close()

    def set_row(self, mode, claims_open, release_state):
        self.conn.execute(
            "INSERT INTO host_lifecycle(host, mode, actor, claims_open, release_state) "
            "VALUES (%s, %s, 'test', %s, %s) "
            "ON CONFLICT (host) DO UPDATE SET mode=excluded.mode, actor='test', "
            "claims_open=excluded.claims_open, release_state=excluded.release_state",
            (self.HOST, mode, claims_open, release_state))

    def test_a_returning_host_gets_no_guest_job(self):
        res = self.offload("run", "--", "sh", "-c", "echo local", host=self.HOST)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "local\n")
        self.assertIn("refused on %s: host returning" % self.HOST, res.stderr)
        self.assertEqual(self.journal(), [])

    def test_cutting_the_lock_backend_cancels_the_job_before_the_drain(self):
        # cx2 (#238068) : la connexion de verrou meurt pendant le job ; le job
        # est annulé, puis le retrait peut passer — jamais l'inverse.
        self.set_row("available", True, "busy")
        env = self.env(self.HOST)
        env["PGAPPNAME"] = "l8553-guest-witness"
        proc = subprocess.Popen(
            [AMEESH, "offload", "run", "--host", self.HOST, "--fallback", "none",
             "--", "sh", "-c", "sleep 60"],
            cwd=self.repo, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not self.running_jobs():
            time.sleep(0.1)
        self.assertTrue(self.running_jobs(), "le job invité n'a pas démarré")
        pid = None
        while time.monotonic() < deadline and pid is None:
            rows = self.conn.query(
                "SELECT pid FROM pg_stat_activity WHERE application_name=%s "
                "AND state='idle in transaction' AND pid<>pg_backend_pid()",
                ("l8553-guest-witness",))
            if rows:
                pid = rows[0]["pid"]
            else:
                time.sleep(0.1)
        self.assertIsNotNone(pid, "connexion de verrou introuvable")
        self.set_row("returning", False, "draining")
        self.conn.query("SELECT pg_terminate_backend(%s)", (pid,))
        _out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, offload.EX_TEMPFAIL, err)
        self.assertIn("guest lock lost", err)
        self.assertNotIn("running on this machine", err)
        outcomes = [entry.get("outcome") for entry in self.journal()]
        self.assertIn("cancelled", outcomes, outcomes)
        row = storage.of(self.conn).host_lifecycle.drain(self.HOST, actor="test")
        self.assertEqual(row["mode"], "draining")

    def test_an_available_open_host_still_gets_the_job(self):
        self.set_row("available", True, "busy")
        res = self.offload("run", "--", "sh", "-c", 'echo "$PWD"', host=self.HOST)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.stdout.startswith(self.vm), res.stderr)
        self.assertTrue(self.journal())


@unittest.skipUnless(platform.is_linux(),
                     "offload : le côté VM est Linux seulement (L68)")
class GuestAdmissionWitnessTest(unittest.TestCase):
    """#8553 B de cx2 (#48144) : le verrou invité, sur un banc migré.

    La course visée est celle du retour : la première lecture voit l'hôte
    disponible, il passe en `returning` avant le départ, et le job ne doit
    pas partir. Le verrou est le même que celui du `drain`.
    """

    HOST = "l8553-guest-lock"

    def setUp(self):
        self.cfg = dataclasses.replace(config_mod.load(), dsn=TEST_DSN)
        conn = None
        try:
            conn = db_mod.connect(self.cfg, writer=False)
            conn.query("SELECT 1 FROM host_lifecycle LIMIT 0")
        except Exception as exc:  # noqa: BLE001 - banc non migré
            if conn is not None:
                conn.close()
            self.skipTest("banc sans table host_lifecycle (%s)" % exc)
        self.conn = conn
        self.addCleanup(self._cleanup)
        self.set_row("available", True, "busy")

    def _cleanup(self):
        try:
            self.conn.execute("DELETE FROM host_lifecycle WHERE host=%s", (self.HOST,))
        finally:
            self.conn.close()

    def set_row(self, mode, claims_open, release_state):
        self.conn.execute(
            "INSERT INTO host_lifecycle(host, mode, actor, claims_open, release_state) "
            "VALUES (%s, %s, 'test', %s, %s) "
            "ON CONFLICT (host) DO UPDATE SET mode=excluded.mode, actor='test', "
            "claims_open=excluded.claims_open, release_state=excluded.release_state",
            (self.HOST, mode, claims_open, release_state))

    def lock_free(self) -> bool:
        conn = db_mod.connect(self.cfg, writer=False)
        try:
            rows = conn.query(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok",
                (host_lifecycle.guest_lock_key(self.HOST),))
            return bool(rows and rows[0]["ok"])
        finally:
            conn.close()

    def test_the_lock_is_held_through_the_job_and_released_after(self):
        probe = []

        def job(_remote, _words, *, deadline=None, wait_budget=0.0,
                guard=None, job_state=None):
            probe.append(self.lock_free())
            return 0, {"outcome": "done", "exit": 0}, None

        opts, argv = offload.parse(
            ["--host", self.HOST, "--fallback", "none", "--", "true"])
        with mock.patch.object(config_mod, "load", return_value=self.cfg), \
                mock.patch.object(offload, "_git", return_value="/tmp/offload-repo"), \
                mock.patch.object(offload, "snapshot", return_value="a" * 40), \
                mock.patch.object(offload, "Remote"), \
                mock.patch.object(offload, "push"), \
                mock.patch.object(offload, "run_remote", side_effect=job):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, 0)
        self.assertEqual(probe, [False], "le job doit tenir le verrou invité")
        self.assertTrue(self.lock_free(), "le verrou doit être rendu après le job")

    def test_a_flip_to_returning_after_the_early_read_refuses_the_job(self):
        def flip(*_args, **_kwargs):
            self.set_row("returning", False, "draining")

        run_remote = mock.Mock()
        opts, argv = offload.parse(
            ["--host", self.HOST, "--fallback", "local", "--", "true"])
        stderr = io.StringIO()
        with mock.patch.object(config_mod, "load", return_value=self.cfg), \
                mock.patch.object(offload, "_git", return_value="/tmp/offload-repo"), \
                mock.patch.object(offload, "snapshot", return_value="a" * 40), \
                mock.patch.object(offload, "Remote"), \
                mock.patch.object(offload, "push", side_effect=flip), \
                mock.patch.object(offload, "run_remote", run_remote), \
                mock.patch.object(offload, "run_local", return_value=7) as local, \
                contextlib.redirect_stderr(stderr):
            code = offload.cmd_run(opts, argv)
        self.assertEqual(code, 7)
        local.assert_called_once_with(["true"])
        run_remote.assert_not_called()
        self.assertIn("refused on %s: host returning" % self.HOST,
                      stderr.getvalue())

    def wait_lost(self, admission, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if admission.lost:
                return True
            time.sleep(0.05)
        return False

    def test_two_guest_admissions_share_the_host(self):
        # auditeur (#238069) : deux invités simultanés ne s'excluent plus.
        first = offload._GuestAdmission(self.HOST)
        second = offload._GuestAdmission(self.HOST)
        with mock.patch.object(config_mod, "load", return_value=self.cfg):
            self.assertEqual(first.__enter__(), "")
            try:
                self.assertEqual(second.__enter__(), "")
                try:
                    self.assertFalse(self.lock_free(),
                                     "l'exclusif du drain doit être bloqué")
                finally:
                    second.__exit__(None, None, None)
            finally:
                first.__exit__(None, None, None)
        self.assertTrue(self.lock_free())

    def test_an_admission_is_refused_after_a_drain(self):
        row = storage.of(self.conn).host_lifecycle.drain(self.HOST, actor="test")
        self.assertEqual(row["mode"], "draining")
        admission = offload._GuestAdmission(self.HOST)
        with mock.patch.object(config_mod, "load", return_value=self.cfg):
            with admission as refusal:
                self.assertEqual(refusal, "draining")

    def test_a_lost_lock_cancels_the_job_then_the_drain_proceeds(self):
        # cx2 (#238068) : la connexion de verrou tombe pendant le job ; le job
        # doit être annulé, jamais continuer sans admission.
        remote = mock.Mock()
        admission = offload._GuestAdmission(self.HOST, remote=remote,
                                            state={"job": "j-witness"})
        with mock.patch.object(config_mod, "load", return_value=self.cfg):
            self.assertEqual(admission.__enter__(), "")
            try:
                old_pid = admission.backend_pid()
                self.assertGreater(old_pid, 0)
                with self.assertRaises(RuntimeError):
                    storage.of(self.conn).host_lifecycle.drain(
                        self.HOST, actor="test")
                # la relecture ne peut plus prouver l'hôte, puis la session meurt
                self.set_row("returning", False, "draining")
                self.conn.query("SELECT pg_terminate_backend(%s)", (old_pid,))
                self.assertTrue(self.wait_lost(admission),
                                "perte du verrou non détectée")
                remote.cancel.assert_called_once_with(
                    "j-witness", timeout=offload.CALL_TIMEOUT_S)
            finally:
                admission.__exit__(None, None, None)
        row = storage.of(self.conn).host_lifecycle.drain(self.HOST, actor="test")
        self.assertEqual(row["mode"], "draining")

    def test_a_transient_lock_loss_is_readmitted_without_cancelling(self):
        remote = mock.Mock()
        admission = offload._GuestAdmission(self.HOST, remote=remote,
                                            state={"job": "j-witness"})
        with mock.patch.object(config_mod, "load", return_value=self.cfg):
            self.assertEqual(admission.__enter__(), "")
            try:
                old_pid = admission.backend_pid()
                self.conn.query("SELECT pg_terminate_backend(%s)", (old_pid,))
                deadline = time.monotonic() + 8.0
                while (time.monotonic() < deadline
                       and admission.backend_pid() == old_pid):
                    time.sleep(0.05)
                self.assertNotEqual(admission.backend_pid(), old_pid)
                self.assertFalse(admission.lost)
                self.assertFalse(self.lock_free(), "verrou partagé non repris")
            finally:
                admission.__exit__(None, None, None)
        remote.cancel.assert_not_called()

    def test_drain_defers_while_the_guest_lock_is_held(self):
        holder = db_mod.connect(self.cfg, writer=False)
        try:
            with holder.transaction() as tx:
                tx.query("SELECT pg_advisory_xact_lock_shared("
                         "hashtextextended(%s,0))",
                         (host_lifecycle.guest_lock_key(self.HOST),))
                with self.assertRaises(RuntimeError) as caught:
                    storage.of(self.conn).host_lifecycle.drain(
                        self.HOST, actor="test")
            self.assertIn("drain deferred", str(caught.exception))
        finally:
            holder.close()
        row = storage.of(self.conn).host_lifecycle.drain(self.HOST, actor="test")
        self.assertEqual(row["mode"], "draining")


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
            guard = mock.Mock()
            guard.lost = False
            guard.lost_reason = ""

            def flip():
                time.sleep(0.2)
                guard.lost = True
                guard.lost_reason = "unreadable"

            threading.Thread(target=flip, daemon=True).start()
            started = time.monotonic()
            _rc, result, job = offload.run_remote(
                remote, ["run"], guard=guard, job_state={})
            self.assertLess(time.monotonic() - started, 15.0)
            self.assertEqual(job, "j1")
            self.assertEqual(result["outcome"], "guard-lost")
            remote.cancel.assert_called_once_with(
                "j1", timeout=offload.CALL_TIMEOUT_S)
