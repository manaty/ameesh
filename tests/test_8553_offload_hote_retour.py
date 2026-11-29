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
import unittest
from unittest import mock

from ameesh import config as config_mod
from ameesh import db as db_mod
from ameesh import host_lifecycle, offload, platform, prevalidation
from ameesh import prevalidation_calls as calls
from ameesh import storage

from tests.test_4304_paquet_poussee_precoce import paquet_auto as auto
from tests.test_l159b_offload import OffloadBase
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

    def test_an_available_open_host_still_gets_the_job(self):
        self.set_row("available", True, "busy")
        res = self.offload("run", "--", "sh", "-c", 'echo "$PWD"', host=self.HOST)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(res.stdout.startswith(self.vm), res.stderr)
        self.assertTrue(self.journal())
