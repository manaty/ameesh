# SPDX-License-Identifier: AGPL-3.0-only
"""#9856 : le superviseur « ameesh run --agents » n'est plus vu comme détenteur
de tous les worktrees quand le bus utilisateur est injoignable.

Une session (ssh, `ameesh attach`) peut porter un `XDG_RUNTIME_DIR` ou un
`DBUS_SESSION_BUS_ADDRESS` mort : `systemctl --user` échoue alors que les
variables sont posées. Le ménage retente sur la socket validée de logind
(`/run/user/<uid>/bus`, répertoire fermé aux autres). Si aucun bus utilisateur
ne répond, RIEN n'est prouvé : tout processus illisible reste un doute.

La configuration chargée par le gestionnaire est la seule vérité. Les
fragments et drop-ins sur disque ne sont jamais lus comme preuve : ils
peuvent diverger de l'état chargé (un service démarré avec `ExecReload`, puis
le fragment modifié sans `daemon-reload`) ; une exemption fautive laisserait
le ménage supprimer un worktree détenu.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from ameesh.platform import process as P

UID = os.getuid()
RUNNER_GROUP = ("/user.slice/user-%d.slice/user@%d.service/ameesh.slice/"
                "ameesh-agents.slice/ameesh-runner-agent@worker.service"
                % (UID, UID))
UNIT = "ameesh-runner-agent@worker.service"
RUNTIME = "/run/user/%d" % UID


class ProcTree(unittest.TestCase):
    """A fake /proc : each process is a directory of status/stat/cgroup."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(P, "PROC", self.tmp.name).start()
        mock.patch.object(P, "_proc_ok", return_value=True).start()
        mock.patch.object(P, "DOUBT_RETRIES", 0).start()
        self.home = Path(self.tmp.name, "home")

    def proc(self, pid, *, comm="ameesh", ppid=90, group=RUNNER_GROUP,
             start="77", state="S"):
        root = Path(self.tmp.name, str(pid))
        root.mkdir()
        (root / "status").write_text(
            "Name:\t%s\nState:\t%s\nPPid:\t%s\nUid:\t%s\n"
            % (comm, state, ppid, "\t".join([str(UID)] * 4)))
        (root / "stat").write_text("%d (%s) %s\n" % (
            pid, comm, " ".join(["S"] + ["0"] * 18 + [start])))
        (root / "cgroup").write_text("0::%s\n" % group)

    def manager(self):
        self.proc(90, comm="systemd", ppid=1,
                  group="/user.slice/user-%d.slice/user@%d.service/init.scope"
                  % (UID, UID), start="1")

    def fragment(self, unit=UNIT, body=None):
        directory = self.home / ".config/systemd/user"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / unit
        path.write_text(body or "[Service]\nExecStart=/bin/true\n")
        return path

    @contextlib.contextmanager
    def no_user_bus(self):
        """Ni le bus de la session ni celui de logind ne répondent."""
        with mock.patch.object(P, "_user_bus_env", return_value=None), \
                mock.patch.object(subprocess, "run",
                                  return_value=subprocess.CompletedProcess(
                                      ["systemctl"], 1, "", "no bus")):
            yield


class BusEnvTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(P.os.environ, {}, clear=True).start()

    def stat(self, runtime_mode=0o40700, bus_mode=0o140666, uid=UID):
        def lstat(path):
            mode = bus_mode if path.endswith("/bus") else runtime_mode
            return os.stat_result((mode, 0, 0, 1, uid, uid, 0, 0, 0, 0))
        return mock.patch.object(P.os, "lstat", side_effect=lstat)

    def test_forced_bus_names_logind_socket_over_a_stale_session(self):
        """Le bus nommé par la session est mort : le forçage le remplace."""
        os.environ["XDG_RUNTIME_DIR"] = "/stale-runtime"
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/stale-runtime/bus"
        with self.stat():
            self.assertIsNone(P._user_bus_env())
            env = P._user_bus_env(force=True)
        self.assertEqual(env["XDG_RUNTIME_DIR"], RUNTIME)
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"],
                         "unix:path=%s/bus" % RUNTIME)

    def test_forced_bus_refuses_an_open_or_foreign_runtime_dir(self):
        for uid, mode in ((UID, 0o40755), (UID + 1, 0o40700)):
            with self.subTest(uid=uid, mode=oct(mode)), self.stat(
                    runtime_mode=mode, uid=uid):
                self.assertIsNone(P._user_bus_env(force=True))

    def test_a_session_without_bus_uses_logind_socket(self):
        with self.stat():
            self.assertEqual(P._user_bus_env()["XDG_RUNTIME_DIR"], RUNTIME)


class StaleBusRetryTest(ProcTree):
    def test_a_stale_named_bus_is_retried_on_logind(self):
        """La session nomme un bus mort ; le repli le remplace."""
        self.manager()
        self.proc(91)
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs.get("env")))
            if argv[1] == "--user":
                if (kwargs.get("env") or {}).get("XDG_RUNTIME_DIR") != RUNTIME:
                    return subprocess.CompletedProcess(
                        argv, 1, "", "Failed to connect to bus")
                return subprocess.CompletedProcess(
                    argv, 0,
                    "Id=%s\nMainPID=91\nControlGroup=%s\nTransient=no\n"
                    "FragmentPath=/home/u/.config/systemd/user/"
                    "ameesh-runner-agent@.service\n\n" % (UNIT, RUNNER_GROUP),
                    "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        def lstat(path):
            mode = 0o140666 if path.endswith("/bus") else 0o40700
            return os.stat_result((mode, 0, 0, 1, UID, UID, 0, 0, 0, 0))

        #: Le scénario est un bus NOMMÉ par la session, pas l'environnement
        #: du banc : sans ces valeurs, un invité au `XDG_RUNTIME_DIR` absent
        #: prend le premier appel pour le repli et n'en fait qu'un.
        stale = {"XDG_RUNTIME_DIR": "/stale-runtime",
                 "DBUS_SESSION_BUS_ADDRESS": "unix:path=/stale-runtime/bus"}
        with mock.patch.dict(P.os.environ, stale), \
                mock.patch.object(subprocess, "run", side_effect=run), \
                mock.patch.object(P.os, "lstat", side_effect=lstat):
            result = P.executor_processes()
        self.assertIn(91, result)
        user_calls = [call for call in calls if call[0][1] == "--user"]
        self.assertEqual(len(user_calls), 2)
        self.assertEqual(user_calls[1][1]["XDG_RUNTIME_DIR"], RUNTIME)
        self.assertEqual(user_calls[1][1]["DBUS_SESSION_BUS_ADDRESS"],
                         "unix:path=%s/bus" % RUNTIME)

    def test_a_dead_bus_without_a_validated_socket_proves_nothing(self):
        """`/run/user/<uid>/bus` absent : le forçage ne fabrique pas de bus."""
        self.manager()
        self.proc(91)
        with mock.patch.dict(P.os.environ, {"XDG_RUNTIME_DIR": "/stale"}), \
                mock.patch.object(P.os, "lstat", side_effect=OSError), \
                mock.patch.object(subprocess, "run",
                                  return_value=subprocess.CompletedProcess(
                                      ["systemctl"], 1, "", "no bus")):
            self.assertEqual(P.executor_processes(), {})


class LoadedStateOnlyTest(ProcTree):
    def test_no_bus_keeps_the_doubt_even_with_a_clean_fragment_on_disk(self):
        """#245067 : un fragment sur disque, même propre, ne prouve rien.

        Le gestionnaire peut tourner avec une autre configuration (fragment
        modifié sans `daemon-reload`) : sans le bus, le processus reste un
        doute et le ménage ne supprime pas son worktree."""
        self.manager()
        self.proc(91)
        self.fragment(body="[Service]\nType=simple\nExecStart=/bin/sleep 600\n")
        with self.no_user_bus():
            self.assertEqual(P.executor_processes(), {})

    def test_the_bus_loaded_mainpid_is_trusted_over_the_disk_fragment(self):
        """La configuration chargée fait foi, pas le fragment modifié."""
        self.manager()
        self.proc(91)
        path = self.fragment(body="[Service]\nExecStartPost=/bin/false\n")

        def run(argv, **kwargs):
            if argv[1] == "--user":
                return subprocess.CompletedProcess(
                    argv, 0,
                    "Id=%s\nMainPID=91\nControlGroup=%s\nTransient=no\n"
                    "FragmentPath=%s\n\n" % (UNIT, RUNNER_GROUP, path), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(P, "_user_bus_env", return_value={}), \
                mock.patch.object(subprocess, "run", side_effect=run):
            self.assertIn(91, P.executor_processes())

    def test_a_turn_process_is_not_the_mainpid(self):
        """Un enfant de tour dans un autre cgroup n'est jamais le MainPID."""
        self.manager()
        self.proc(91, group="/user.slice/turn.scope")

        def run(argv, **kwargs):
            if argv[1] == "--user":
                return subprocess.CompletedProcess(
                    argv, 0,
                    "Id=%s\nMainPID=91\nControlGroup=%s\nTransient=no\n"
                    "FragmentPath=/home/u/.config/systemd/user/%s\n\n"
                    % (UNIT, RUNNER_GROUP, UNIT), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(P, "_user_bus_env", return_value={}), \
                mock.patch.object(subprocess, "run", side_effect=run):
            self.assertEqual(P.executor_processes(), {})

    def test_a_transient_unit_is_not_proved(self):
        self.manager()
        self.proc(91)

        def run(argv, **kwargs):
            if argv[1] == "--user":
                return subprocess.CompletedProcess(
                    argv, 0,
                    "Id=%s\nMainPID=91\nControlGroup=%s\nTransient=yes\n"
                    "FragmentPath=/run/user/%d/systemd/transient/%s\n\n"
                    % (UNIT, RUNNER_GROUP, UID, UNIT), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(P, "_user_bus_env", return_value={}), \
                mock.patch.object(subprocess, "run", side_effect=run):
            self.assertEqual(P.executor_processes(), {})
