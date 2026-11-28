# SPDX-License-Identifier: AGPL-3.0-only
"""Background expiry never signals an empty or recycled process group."""
from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from . import support  # noqa: F401 -- isolate live agent settings
from ameesh import background, platform
from ameesh.platform import signals
from ameesh.platform.signals import ProcessHandle


def row(pid=7001, *, start=10.0, zombie=False):
    return {"pid": pid, "ppid": 6999, "pgid": 7000, "name": "tool",
            "start": start, "zombie": zombie}


def fake_handle():
    handle = mock.Mock()
    handle.live.return_value = True
    handle.state.side_effect = ["S", "T"] * 100
    handle.duplicate.return_value.reap.return_value = None
    return handle


class BackgroundSignalTest(unittest.TestCase):
    def setUp(self):
        self.notes = []
        # #8484 : les relevés de ces tests décrivent des processus vivants ;
        # leurs pid fictifs, absents de l'OS, ne doivent pas passer pour sortis.
        gone = mock.patch.object(background.Tracker, "_gone", return_value=False)
        gone.start()
        self.addCleanup(gone.stop)
        self.runner = SimpleNamespace(db=None, host="test", runner_id="test",
                                      container_runtime=lambda: None)
        self.tracker = background.Tracker(self.runner, log=self.notes.append)
        support.adopt_orphans(self, self.tracker)
        self.entry = background.Entry(agent="test", turn_id="expiry-test", pgid=7000,
                                      ended=0, deadline=1, grace_s=1, lineage={7001},
                                      containers=[{"id": "remaining-container"}])

    def test_empty_group_with_container_expires_without_signalling(self):
        # The table sees no members; a later killpg would hit any group that
        # acquired the old numeric ID after that observation.
        with mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_close") as close, \
                mock.patch.object(platform, "process_table", return_value=[]), \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, [], now=2)
        killpg.assert_not_called()
        close.assert_called_once_with(self.entry, "expired", 2, survives=False)
        self.assertIsNone(self.entry.pgid)

    def test_container_only_expiry_does_not_require_a_process_scan(self):
        self.entry.pgid = None
        with mock.patch.object(platform, "process_table") as scan, \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._kill(self.entry)
        scan.assert_not_called()
        killpg.assert_not_called()

    def test_zombie_only_group_with_container_never_gets_signalled(self):
        with mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_close"), \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, [row(zombie=True)], now=2)
        killpg.assert_not_called()
        self.assertIsNone(self.entry.pgid)

    @unittest.skipUnless(hasattr(os, "getpgrp"), "POSIX groups")
    def test_runner_and_its_group_are_never_captured(self):
        own = row(pid=os.getpid())
        own["pgid"] = os.getpgrp()
        client = row()
        client["pgid"] = os.getpgrp()
        with mock.patch.object(background.ProcessHandle, "open") as acquire:
            self.tracker._capture(self.entry, [own, client])
        acquire.assert_not_called()
        self.assertEqual(self.entry.handles, {})

    def test_recycled_historical_pid_is_not_an_ownership_anchor(self):
        # The PID appears in lineage, but its captured process has exited.
        old = fake_handle()
        old.location.return_value = (7000, 7000)
        old.live.return_value = False
        self.entry.handles[7001] = old
        foreign = [row(start=99.0)]
        with mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_close"), \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, foreign, now=2)
        killpg.assert_not_called()
        old.send.assert_not_called()
        old.close.assert_called_once()
        self.assertIsNone(self.entry.pgid)
        self.assertTrue(any("ownership unknown" in note for note in self.notes))

    def test_unreadable_scan_cleans_retained_handles_but_stays_uncertain(self):
        handle = fake_handle()
        handle.location.return_value = (7000, 7000)
        self.entry.handles[7001] = handle
        self.tracker.TERM_GRACE_S = 0
        with mock.patch.object(platform, "process_table", side_effect=OSError("unreadable")), \
                mock.patch.object(background.time, "monotonic", side_effect=[0, 1, 2, 9]), \
                mock.patch.object(os, "killpg") as killpg:
            survives = self.tracker._kill(self.entry)
        self.assertEqual(handle.send.call_args_list,
                         [mock.call(signal.SIGTERM), mock.call(signal.SIGCONT),
                          mock.call(signal.SIGKILL), mock.call(signal.SIGCONT)])
        handle.close.assert_called_once()
        killpg.assert_not_called()
        self.assertTrue(any("process table unavailable" in note for note in self.notes))
        self.assertTrue(survives)

    def test_foreign_live_turn_session_is_never_signalled(self):
        self.runner.harness_pids = {7999}
        held = fake_handle()
        held.live.return_value = True
        held.location.return_value = (7000, 7999)
        self.entry.handles[7001] = held
        self.tracker.entries = [self.entry]
        self.tracker.TERM_GRACE_S = 0
        with mock.patch.object(platform, "process_table", return_value=[row()]), \
                mock.patch.object(background.time, "monotonic", side_effect=[0, 1, 2, 9]), \
                mock.patch.object(background.storage, "of") as store:
            self.tracker.stop_all("test")
        held.send.assert_not_called()
        self.assertTrue(self.entry.unverified)
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "expiry-test", orphan=True, containers=None)

    def test_unreadable_ownership_registry_prevents_signalling(self):
        held = fake_handle()
        held.live.return_value = True
        held.location.return_value = (7000, 7000)
        self.entry.handles[7001] = held
        self.runner.db = object()
        self.tracker.TERM_GRACE_S = 0
        with mock.patch.object(platform, "process_table", return_value=[row()]), \
                mock.patch.object(background.time, "monotonic", side_effect=[0, 1, 2, 9]), \
                mock.patch.object(background.storage, "of", side_effect=OSError("registry")):
            self.assertTrue(self.tracker._kill(self.entry))
        held.send.assert_not_called()
        self.assertTrue(self.entry.unverified)

    def test_missing_pidfd_has_no_numeric_signal_fallback(self):
        with mock.patch.object(os, "pidfd_open", side_effect=OSError("unavailable"),
                               create=True), mock.patch.object(os, "killpg") as killpg, \
                mock.patch.object(os, "kill") as kill:
            self.tracker._capture(self.entry, [row()])
            self.tracker._kill(self.entry)
        killpg.assert_not_called()
        kill.assert_not_called()
        self.assertTrue(any("no stable handle" in note for note in self.notes))
        self.assertTrue(self.entry.unverified)

    def test_unknown_handle_cleanup_keeps_resource_orphaned(self):
        self.entry.unverified = True
        with mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_close"), \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, [row()], now=2)
        killpg.assert_not_called()
        self.assertTrue(self.entry.unverified)
        with mock.patch.object(background.storage, "of") as store:
            self.tracker._release_resource(self.entry, survives=False)
        self.assertTrue(store.return_value.turn_resources.close_turn.call_args.kwargs["orphan"])

    def test_uncaptured_child_after_leader_exit_keeps_resource_orphaned(self):
        leader = fake_handle()
        leader.location.return_value = (7000, 7000)
        leader.live.return_value = True
        with mock.patch.object(background.ProcessHandle, "open", return_value=leader), \
                mock.patch.object(platform, "command_line", return_value="fixture"), \
                mock.patch.object(platform, "reap", return_value=None), \
                mock.patch.object(background.storage, "of") as store, \
                mock.patch.object(os, "killpg") as killpg:
            entry = self.tracker.start(agent="test", turn_id="unknown-child",
                                       pgid=7000, members=[row()], containers=[],
                                       grace_s=1, now=0, handles={7001: leader})
            self.assertFalse(entry.unverified)
            self.assertEqual(entry.handles, {7001: leader})
            # The leader dies between passes; this child was never captured.
            leader.live.return_value = False
            child = row(pid=7002)
            child["ppid"] = 1
            self.tracker._refresh(entry, [child], now=2)
        killpg.assert_not_called()
        leader.send.assert_not_called()
        leader.close.assert_called_once()
        self.assertIsNone(entry.pgid)
        self.assertEqual(entry.handles, {})
        self.assertTrue(entry.unverified)
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "unknown-child", orphan=True, containers=None)

    @unittest.skipUnless(hasattr(os, "waitid"),
                         "POSIX waitid(WNOWAIT) absent (macOS)")
    def test_capture_refuses_a_harness_already_reaped_by_another_poller(self):
        proc = SimpleNamespace(pid=7000, returncode=0, _waitpid_lock=threading.Lock())
        with mock.patch.object(os, "waitid") as wait, \
                mock.patch.object(platform, "process_table") as scan:
            self.assertEqual(self.tracker.capture_before_wait(proc), {})
        wait.assert_not_called()
        scan.assert_not_called()

    def test_reaped_initial_snapshot_never_authorizes_foreign_processes(self):
        # Real entry/expiry path, with a recycled PGID after harness reaping.
        with mock.patch.object(background.ProcessHandle, "open") as acquire, \
                mock.patch.object(platform, "command_line", return_value="foreign"), \
                mock.patch.object(platform, "process_table", return_value=[row(start=99)]), \
                mock.patch.object(platform, "reap", return_value=None), \
                mock.patch.object(background.storage, "of") as store:
            entry = self.tracker.start(agent="test", turn_id="recycled-initial",
                                       pgid=7000, members=[row(start=99)], containers=[],
                                       grace_s=1, now=0)
            self.tracker.tick(now=2)
        acquire.assert_not_called()
        self.assertEqual(entry.handles, {})
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "recycled-initial", orphan=True, containers=None)

    def test_detached_retained_child_stays_tracked_until_expiry(self):
        child = fake_handle()
        child.location.return_value = (7000, 7000)
        child.live.return_value = True
        detached = row()
        detached["pgid"] = 7001
        with mock.patch.object(platform, "command_line", return_value="child"), \
                mock.patch.object(platform, "process_table", return_value=[detached]), \
                mock.patch.object(platform, "reap", return_value=None), \
                mock.patch.object(background.storage, "of") as store:
            self.tracker.SETTLE_S = 0
            survivors = self.tracker.survivors("detached", 7000, handles={7001: child})
            self.assertEqual(survivors[0], [detached])
            entry = self.tracker.start(agent="test", turn_id="detached",
                                       pgid=7000, members=survivors[0], containers=[],
                                       grace_s=10, now=0, handles={7001: child})
            self.tracker.tick(now=2)
            self.assertEqual(entry.state, "running")
            self.assertEqual(entry.handles, {7001: child})
            child.close.assert_not_called()
            self.tracker.TERM_GRACE_S = 0
            with mock.patch.object(background.time, "monotonic", side_effect=[0, 1, 2, 9]):
                self.tracker.tick(now=11)
        self.assertEqual(child.send.call_args_list,
                         [mock.call(signal.SIGTERM), mock.call(signal.SIGCONT),
                          mock.call(signal.SIGKILL), mock.call(signal.SIGCONT)])
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "detached", orphan=True, containers=None)

    def test_shutdown_preserves_uncaptured_child_after_anchor_exit(self):
        leader = fake_handle()
        leader.location.return_value = (7000, 7000)
        leader.live.return_value = True
        with mock.patch.object(platform, "command_line", return_value="leader"), \
                mock.patch.object(platform, "reap", return_value=None), \
                mock.patch.object(background.storage, "of") as store:
            self.tracker.start(agent="test", turn_id="shutdown-child", pgid=7000,
                               members=[row()], containers=[], grace_s=10, now=0,
                               handles={7001: leader})
            leader.live.return_value = False
            with mock.patch.object(platform, "process_table", return_value=[row(pid=7002)]), \
                    mock.patch.object(background.ProcessHandle, "open") as acquire:
                self.tracker.stop_all("shutdown")
        acquire.assert_not_called()
        leader.send.assert_not_called()
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "shutdown-child", orphan=True, containers=None)

    def test_term_exit_rescans_for_child_forked_after_capture(self):
        leader = fake_handle()
        leader.location.return_value = (7000, 7000)
        leader.live.return_value = True

        def send(signum):
            if signum == signal.SIGTERM:
                leader.live.return_value = False

        leader.send.side_effect = send
        with mock.patch.object(platform, "command_line", return_value="leader"), \
                mock.patch.object(platform, "reap", return_value=None), \
                mock.patch.object(background.storage, "of") as store:
            entry = self.tracker.start(agent="test", turn_id="late-child", pgid=7000,
                                       members=[row()], containers=[], grace_s=1, now=0,
                                       handles={7001: leader})
            # Refresh, stop's initial scan, then a child forked during TERM.
            with mock.patch.object(platform, "process_table",
                                   side_effect=[[row()], [row()], [row(pid=7002)]]):
                self.tracker.tick(now=2)
        self.assertEqual(entry.state, "expired")
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "late-child", orphan=True, containers=None)

    @unittest.skipUnless(platform.is_linux() and hasattr(os, "pidfd_open")
                         and hasattr(signal, "pidfd_send_signal"), "Linux pidfds")
    def test_capture_before_wait_holds_unreaped_leader_through_initial_scan(self):
        # Harness exits, leaving an actual child in its group. The initial
        # snapshot must occur before Popen (or another poller) can reap it.
        code = ("import subprocess,sys; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
                "stdout=subprocess.DEVNULL); print(p.pid,flush=True)")
        parent = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                                  stdout=subprocess.PIPE, text=True)
        held = {}
        child = None
        try:
            import select
            self.assertTrue(select.select([parent.stdout], [], [], 5)[0])
            child = int(parent.stdout.readline())
            real_scan = platform.process_table

            def scan():
                table = real_scan()
                leader = next(p for p in table if p["pid"] == parent.pid)
                self.assertTrue(leader["zombie"])
                self.assertIsNone(parent.returncode)
                self.assertFalse(parent._waitpid_lock.acquire(blocking=False))
                return table

            with mock.patch.object(platform, "process_table", side_effect=scan):
                held = self.tracker.capture_before_wait(parent)
            self.assertIn(child, held)
            self.assertEqual(parent.wait(timeout=5), 0)
            self.tracker.SETTLE_S = 0
            survivors = self.tracker.survivors("pre-reap", parent.pid)
            self.assertIsNotNone(survivors)
            with mock.patch.object(background.storage, "of"):
                entry = self.tracker.start(agent="test", turn_id="pre-reap", pgid=parent.pid,
                                           members=survivors[0], containers=survivors[1],
                                           grace_s=1, now=0, handles=held)
                self.tracker.TERM_GRACE_S = .1
                self.tracker.tick(now=2)
            self.assertEqual(entry.state, "expired")
            self.assertFalse(entry.unverified)
        finally:
            for handle in held.values():
                handle.send(signal.SIGKILL)
                handle.close()
            if child is not None:
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if parent.poll() is None:
                parent.kill()
            parent.wait(timeout=5)
            parent.stdout.close()

    @unittest.skipUnless(platform.is_linux() and hasattr(os, "pidfd_open")
                         and hasattr(signal, "pidfd_send_signal"), "Linux pidfds")
    def test_detached_child_forking_on_term_preserves_surviving_grandchild(self):
        self._detached_fork_on_term()

    @unittest.skipUnless(platform.is_linux() and hasattr(os, "pidfd_open")
                         and hasattr(signal, "pidfd_send_signal"), "Linux pidfds")
    def test_detached_double_fork_with_new_session_preserves_uncertainty(self):
        self.assertTrue(self.tracker.subreaper)
        self._detached_fork_on_term(double=True)

    def _wait_pid(self, pidfile: str, timeout: float = 10.0):
        """Le PID du descendant détaché, dès que son fichier est complet.

        Le double fork écrit `grandchild.pid` par renommage atomique ; sous
        `--parallel`, la chaîne peut dépasser la grâce du test avant que le
        fichier n'apparaisse. `.tmp` est lu aussi : si le renommage n'a pas
        encore eu lieu, le PID y est déjà.
        """
        deadline = time.monotonic() + timeout
        while True:
            for path in (pidfile, pidfile + ".tmp"):
                try:
                    with open(path, encoding="utf-8") as fh:
                        raw = fh.read().strip()
                except OSError:
                    continue
                if raw.isdigit():
                    return int(raw)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)

    def _detached_fork_on_term(self, *, double=False):
        with tempfile.TemporaryDirectory(prefix="ameesh-detached-fork-") as tmp:
            pidfile = os.path.join(tmp, "grandchild.pid")
            code = ("import os,signal,subprocess,sys,time; from pathlib import Path\n"
                    "def term(*_):\n"
                    " p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
                    " pidfile=Path(sys.argv[1]); tmp=pidfile.with_name(pidfile.name+'.tmp')\n"
                    " tmp.write_text(str(p.pid))\n"
                    " os.replace(tmp, pidfile)\n"
                    " os._exit(0)\n"
                    "signal.signal(signal.SIGTERM,term)\n"
                    "print('ready',flush=True)\n"
                    "time.sleep(60)\n")
            if double:
                code = ("import os,signal,time; from pathlib import Path\n"
                        "def term(*_):\n"
                        " p=os.fork()\n"
                        " if p: os.waitpid(p,0); os._exit(0)\n"
                        " os.setsid()\n"
                        " p=os.fork()\n"
                        " if p:\n"
                        "  while not Path(%r).exists(): time.sleep(.01)\n"
                        "  os._exit(0)\n"
                        " os.setsid()\n"
                        " pidfile=Path(%r); tmp=pidfile.with_name(pidfile.name+'.tmp')\n"
                        " tmp.write_text(str(os.getpid()))\n"
                        " os.replace(tmp, pidfile)\n"
                        " time.sleep(60)\n"
                        "signal.signal(signal.SIGTERM,term)\n"
                        "print('ready',flush=True)\n"
                        "time.sleep(60)\n") % (pidfile, pidfile)
            child = subprocess.Popen([sys.executable, "-c", code, pidfile],
                                     start_new_session=True, stdout=subprocess.PIPE, text=True)
            held = None
            grandchild = None
            try:
                import select
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.readline().strip(), "ready")
                member = next(p for p in platform.process_table() if p["pid"] == child.pid)
                held = ProcessHandle.open(child.pid, member["start"])
                self.assertIsNotNone(held)
                # A retained setsid child: its current group differs from the
                # original turn group, which the next refresh retires.
                entry = background.Entry(agent="test", turn_id="detached-fork", pgid=7000,
                                         ended=0, deadline=1, grace_s=1,
                                         handles={child.pid: held})
                self.tracker.entries = [entry]
                # Un double fork + setsid sous --parallel peut ne pas être
                # ordonnancé dans la demi-seconde d'origine : l'enfant
                # d'origine était tué avant d'avoir attendu son descendant,
                # et le pid n'existait pas encore. La grâce n'est pas ce que
                # ce test mesure.
                self.tracker.TERM_GRACE_S = 10
                with mock.patch.object(background.storage, "of") as store:
                    self.tracker.tick(now=0)
                    self.assertIsNone(entry.pgid)
                    self.tracker.tick(now=2)
                    grandchild = self._wait_pid(pidfile)
                    self.assertIsNotNone(
                        grandchild, "le descendant détaché n'a pas publié son pid")
                    self.assertTrue(platform.alive(grandchild))
                    store.return_value.turn_resources.close_turn.assert_called_once_with(
                        "detached-fork", orphan=True, containers=None)
            finally:
                if grandchild is None:
                    grandchild = self._wait_pid(pidfile, timeout=5)
                if grandchild is not None:
                    try:
                        os.kill(grandchild, signal.SIGKILL)
                        os.waitpid(grandchild, 0)
                    except (ProcessLookupError, ChildProcessError):
                        pass
                else:
                    # Dernier recours : un descendant qui n'a jamais publié
                    # son pid garde le répertoire temporaire non vide. Sa
                    # ligne de commande porte le chemin de ce répertoire.
                    try:
                        table = platform.process_table()
                    except Exception:
                        table = []
                    for proc in table:
                        if proc["pid"] == os.getpid():
                            continue
                        if pidfile in platform.command_line(proc["pid"]):
                            try:
                                os.kill(proc["pid"], signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                if held is not None:
                    held.send(signal.SIGKILL)
                    held.close()
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                child.stdout.close()

    def test_handle_rejects_snapshot_start_mismatch_and_closes_fd(self):
        with mock.patch.object(os, "pidfd_open", return_value=42, create=True), \
                mock.patch.object(signal, "pidfd_send_signal", create=True), \
                mock.patch("ameesh.platform.signals.start_time", return_value=11.0), \
                mock.patch.object(os, "close") as close:
            self.assertIsNone(ProcessHandle.open(7001, 10.0))
        close.assert_called_once_with(42)

    def test_escalation_keeps_handles_when_group_number_is_recycled(self):
        old = fake_handle()
        old.location.return_value = (7000, 7000)
        old.live.return_value = True
        self.entry.handles[7001] = old
        self.tracker.TERM_GRACE_S = 0
        # Initial ownership is valid. After TERM, the same number belongs
        # to a different group; it must not provide new signal targets.
        with mock.patch.object(platform, "process_table",
                               side_effect=[[row()], [row(pid=7999, start=99)]]), \
                mock.patch.object(background.ProcessHandle, "open") as acquire, \
                mock.patch.object(os, "killpg") as killpg, \
                mock.patch.object(background.time, "monotonic", side_effect=[0, 1, 2, 9]):
            survives = self.tracker._kill(self.entry)
        acquire.assert_not_called()
        killpg.assert_not_called()
        self.assertEqual(old.send.call_args_list,
                         [mock.call(signal.SIGTERM), mock.call(signal.SIGCONT),
                          mock.call(signal.SIGKILL), mock.call(signal.SIGCONT)])
        old.close.assert_called_once()
        self.assertTrue(survives)

    def test_shutdown_cannot_close_fd_during_signalling(self):
        entered, release, closing, closed = (threading.Event() for _ in range(4))
        old = fake_handle()
        old.location.return_value = (7000, 7000)
        old.live.return_value = True
        self.entry.handles[7001] = old
        self.tracker.TERM_GRACE_S = 0

        def send(sig):
            if sig == signal.SIGTERM:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release signal sender")

        def close():
            closing.set()
            self.tracker._drop_handles(self.entry)
            closed.set()

        old.send.side_effect = send
        with mock.patch.object(platform, "process_table", return_value=[row()]), \
                mock.patch.object(background.time, "monotonic", side_effect=[0, 1, 2, 9]):
            killer = threading.Thread(target=self.tracker._kill, args=(self.entry,))
            closer = threading.Thread(target=close)
            try:
                killer.start()
                self.assertTrue(entered.wait(5))
                closer.start()
                self.assertTrue(closing.wait(5))
                self.assertFalse(closed.wait(.05), "fd closed during pidfd_send_signal")
            finally:
                release.set()
                killer.join(5)
                if closer.ident is not None:
                    closer.join(5)
        self.assertFalse(killer.is_alive())
        self.assertFalse(closer.is_alive())
        old.close.assert_called_once()

    @unittest.skipUnless(platform.is_linux() and hasattr(os, "pidfd_open")
                         and hasattr(signal, "pidfd_send_signal"), "Linux pidfds")
    def test_real_term_then_kill_reaches_reparented_ignoring_child(self):
        self._real_term_then_kill_reparented(stop_delay=0)

    @unittest.skipUnless(platform.is_linux() and hasattr(os, "pidfd_open")
                         and hasattr(signal, "pidfd_send_signal"), "Linux pidfds")
    def test_real_escalation_tolerates_late_stop_confirmation(self):
        # #3971: on a saturated host the stopped state shows up late; a fixed
        # .5 s confirmation window then skipped both TERM and KILL silently.
        self._real_term_then_kill_reparented(stop_delay=.8)

    def _real_term_then_kill_reparented(self, *, stop_delay):
        """Real TERM, detachment, then KILL; every wait is event-driven.

        Fixed windows only bound a failure: the escalation waits for the
        child's detachment and stop confirmations wait for the stopped state,
        so host load changes the duration, never the outcome (#3971)."""
        import select
        with tempfile.TemporaryDirectory(prefix="ameesh-476-") as tmp:
            ready = os.path.join(tmp, "ready")
            detached = os.path.join(tmp, "detached")
            child_code = ("import os,signal,time; from pathlib import Path; "
                          "signal.signal(signal.SIGTERM,lambda *_: "
                          "(os.setsid(),Path(%r).touch())); " % detached +
                          "Path(%r).touch(); time.sleep(120)" % ready)
            parent_code = ("import subprocess,sys,time; from pathlib import Path; "
                           "p=subprocess.Popen([sys.executable,'-c',sys.argv[1]]); "
                           "\nwhile not Path(sys.argv[2]).exists(): time.sleep(.01)\n"
                           "print(p.pid,flush=True); time.sleep(120)")
            parent = subprocess.Popen([sys.executable, "-c", parent_code, child_code, ready],
                                      start_new_session=True, stdout=subprocess.PIPE,
                                      text=True)
            fd = None
            hidden = {}
            stat_fields, freeze = signals._stat_fields, ProcessHandle.freeze
            signal_handles = self.tracker._signal_handles

            def late_freeze(handle, timeout=.5):
                # The stop is delivered at once but observed only later.
                hidden[handle.pid] = time.monotonic() + stop_delay
                return freeze(handle, timeout)

            def late_stat(pid):
                fields = stat_fields(pid)
                if fields[0] == "T" and time.monotonic() < hidden.get(pid, 0):
                    return ["S"] + fields[1:]
                return fields

            def escalate_after_detach(entry, signum):
                signal_handles(entry, signum)
                if signum == signal.SIGTERM:
                    end = time.monotonic() + 20
                    while not os.path.exists(detached) and time.monotonic() < end:
                        time.sleep(.01)

            try:
                self.assertTrue(select.select([parent.stdout], [], [], 60)[0],
                                "synthetic parent did not start")
                child = int(parent.stdout.readline())
                fd = os.pidfd_open(child)
                members = [p for p in platform.process_table() if p["pgid"] == parent.pid]
                held = background.Entry(agent="test", turn_id="", pgid=parent.pid,
                                        ended=0, deadline=1, grace_s=1)
                self.tracker._capture(held, members)
                with mock.patch.object(background.storage, "of"):
                    entry = self.tracker.start(agent="test", turn_id="real-expiry",
                                               pgid=parent.pid, members=members,
                                               containers=[], grace_s=1, now=0, handles=held.handles)
                self.tracker.TERM_GRACE_S = 0
                # Default FREEZE_CONFIRM_S: the confirmation window is the
                # section budget, never a fixed .5 s (#3991).
                self.tracker.CLEANUP_SECTION_S = 60
                with mock.patch.object(os, "killpg") as killpg, \
                        mock.patch.object(ProcessHandle, "freeze", late_freeze), \
                        mock.patch.object(signals, "_stat_fields", late_stat), \
                        mock.patch.object(self.tracker, "_signal_handles",
                                          escalate_after_detach):
                    survives = self.tracker._kill(entry)
                killpg.assert_not_called()
                self.assertEqual(parent.wait(timeout=30), -signal.SIGTERM, self.notes)
                self.assertTrue(os.path.exists(detached), "child did not leave the old group")
                self.assertTrue(select.select([fd], [], [], 60)[0],
                                "reparented child survived escalation: %s" % self.notes)
                self.assertEqual(entry.handles, {})
                self.assertFalse(survives)
            finally:
                if fd is not None:
                    try:
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    os.close(fd)
                if parent.poll() is None:
                    parent.kill()
                parent.wait(timeout=60)
                parent.stdout.close()

class StaleSnapshotTest(unittest.TestCase):
    """#8484 : un relevé pris juste avant la sortie du travail ne rend pas
    orpheline la ressource d'un travail fini proprement."""

    def setUp(self):
        self.notes = []
        self.runner = SimpleNamespace(db=None, host="test", runner_id="test",
                                      container_runtime=lambda: None)
        self.tracker = background.Tracker(self.runner, log=self.notes.append)
        self.entry = background.Entry(agent="test", turn_id="stale", pgid=7000,
                                      ended=0, deadline=100, grace_s=100,
                                      lineage={7001})

    def test_dead_handle_of_the_same_identity_proves_the_exit(self):
        handle = fake_handle()
        handle.start = 10.0
        self.entry.handles[7001] = handle
        with mock.patch.object(background.Tracker, "_gone") as gone:
            handle.live.return_value = False
            self.assertTrue(self.tracker._exited(self.entry, row()))
            handle.live.return_value = True
            self.assertFalse(self.tracker._exited(self.entry, row()))
        gone.assert_not_called()
        # another identity behind the same numeric PID: the OS decides
        with mock.patch.object(background.Tracker, "_gone", return_value=False) as gone:
            self.assertFalse(self.tracker._exited(self.entry, row(start=99.0)))
        gone.assert_called_once_with(7001, 99.0)
        self.assertFalse(self.tracker._exited(self.entry, row(start=None)))

    @unittest.skipUnless(platform.is_linux(), "process start times: Linux")
    def test_identity_gone_recycled_or_zombie(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        start = platform.start_time(child.pid)
        self.assertFalse(background.Tracker._gone(child.pid, start))
        self.assertTrue(background.Tracker._gone(child.pid, start + 1000))
        with mock.patch.object(platform, "start_time",
                               side_effect=platform.NotAvailable("start", "test")):
            self.assertFalse(background.Tracker._gone(child.pid, start))
        child.kill()
        deadline = time.monotonic() + 10
        while platform.alive(child.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(background.Tracker._gone(child.pid, start))  # zombie
        child.wait()
        self.assertTrue(background.Tracker._gone(child.pid, start))  # gone

    def test_stale_snapshot_of_a_finished_job_closes_done(self):
        # The snapshot still shows the job (retained handle, now dead) and
        # its short-lived child (never captured, now gone).
        job = fake_handle()
        job.start = 10.0
        job.live.return_value = False
        self.entry.handles[7001] = job
        self.entry.jobs[7001] = background.Job(7001, "job", start=10.0)
        child = row(pid=7002)
        child["ppid"] = 7001
        with mock.patch.object(background.Tracker, "_gone",
                               side_effect=lambda pid, start: pid == 7002), \
                mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_reap_job", return_value=3), \
                mock.patch.object(self.tracker, "_close") as close, \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, [row(), child], now=2)
        killpg.assert_not_called()
        self.assertFalse(any("ownership unknown" in note for note in self.notes))
        self.assertFalse(self.entry.unverified)
        self.assertEqual(self.entry.jobs[7001].code, 3)
        close.assert_called_once_with(self.entry, "done", 2, survives=False)

    def test_a_live_uncaptured_member_stays_unverified(self):
        job = fake_handle()
        job.start = 10.0
        job.live.return_value = False
        self.entry.handles[7001] = job
        with mock.patch.object(background.Tracker, "_gone", return_value=False), \
                mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_close"):
            self.tracker._refresh(self.entry, [row(), row(pid=7002)], now=2)
        self.assertTrue(any("ownership unknown" in note for note in self.notes))
        self.assertTrue(self.entry.unverified)


class AdoptedChildTest(unittest.TestCase):
    """#8488 : un enfant forké après le relevé, puis adopté par le
    sous-moissonneur quand son parent sort, n'est pas dans la photo. La
    ressource du tour ne doit pas être close `done` : l'adoption prouve un
    membre vivant du groupe que le relevé n'a pas vu."""

    def setUp(self):
        self.notes = []
        self.runner = SimpleNamespace(db=None, host="test", runner_id="test",
                                      container_runtime=lambda: None)
        self.tracker = background.Tracker(self.runner, log=self.notes.append)
        self.entry = background.Entry(agent="test", turn_id="adopted", pgid=7000,
                                      ended=0, deadline=100, grace_s=100,
                                      lineage={7001}, adoption_watched=True)

    def test_live_adopted_child_in_the_group_is_a_late_member(self):
        with mock.patch.object(platform, "children",
                               return_value=[{"pid": 7002, "zombie": False}]), \
                mock.patch.object(os, "getpgid", return_value=7000):
            self.assertEqual(self.tracker._adopted_member(self.entry), 7002)

    def test_zombie_or_another_group_is_not_a_late_member(self):
        with mock.patch.object(platform, "children", return_value=[
                {"pid": 7002, "zombie": True},
                {"pid": 7003, "zombie": False}]), \
                mock.patch.object(os, "getpgid", return_value=7001):
            self.assertIsNone(self.tracker._adopted_member(self.entry))

    def test_a_handled_live_child_is_not_a_late_member(self):
        # Le relevé a pu manquer un membre déjà tenu : `retained_live` suffit,
        # ne pas inventer une naissance.
        handle = fake_handle()
        handle.start = 10.0
        self.entry.handles[7002] = handle
        with mock.patch.object(platform, "children",
                               return_value=[{"pid": 7002, "zombie": False}]), \
                mock.patch.object(os, "getpgid", return_value=7000):
            self.assertIsNone(self.tracker._adopted_member(self.entry))

    def test_without_adoption_watch_no_member_is_claimed(self):
        self.entry.adoption_watched = False
        with mock.patch.object(platform, "children") as children:
            self.assertIsNone(self.tracker._adopted_member(self.entry))
        children.assert_not_called()

    def test_unreadable_child_list_does_not_claim_a_member(self):
        with mock.patch.object(platform, "children",
                               side_effect=platform.NotAvailable("children", "test")):
            self.assertIsNone(self.tracker._adopted_member(self.entry))

    def test_start_watches_adoption_only_under_a_subreaper(self):
        with mock.patch.object(background.storage, "of"):
            entry = self.tracker.start(agent="test", turn_id="watch-off", pgid=7000,
                                       members=[], containers=[], grace_s=1, now=0)
        self.assertFalse(entry.adoption_watched)
        self.tracker.subreaper = True
        with mock.patch.object(background.storage, "of"):
            entry = self.tracker.start(agent="test", turn_id="watch-on", pgid=7000,
                                       members=[], containers=[], grace_s=1, now=0)
        self.assertTrue(entry.adoption_watched)

    def test_a_late_adopted_child_keeps_the_resource_orphaned(self):
        job = fake_handle()
        job.start = 10.0
        job.live.return_value = False
        self.entry.handles[7001] = job
        self.entry.jobs[7001] = background.Job(7001, "job", start=10.0)
        with mock.patch.object(platform, "children",
                               return_value=[{"pid": 7002, "zombie": False}]), \
                mock.patch.object(os, "getpgid", return_value=7000), \
                mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_reap_job", return_value=3), \
                mock.patch.object(self.tracker, "_close") as close, \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, [row()], now=2)
        killpg.assert_not_called()
        self.assertTrue(self.entry.unverified)
        self.assertTrue(any("adopted after the scan" in note for note in self.notes))
        close.assert_called_once_with(self.entry, "done", 2, survives=False)

    def test_an_adopted_child_in_another_group_does_not_block_done(self):
        job = fake_handle()
        job.start = 10.0
        job.live.return_value = False
        self.entry.handles[7001] = job
        with mock.patch.object(platform, "children",
                               return_value=[{"pid": 7002, "zombie": False}]), \
                mock.patch.object(os, "getpgid", return_value=7999), \
                mock.patch.object(self.tracker, "_containers"), \
                mock.patch.object(self.tracker, "_close") as close, \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(self.entry, [row()], now=2)
        killpg.assert_not_called()
        self.assertFalse(self.entry.unverified)
        close.assert_called_once_with(self.entry, "done", 2, survives=False)


@unittest.skipUnless(platform.is_linux() and hasattr(os, "fork")
                     and hasattr(os, "pidfd_open"), "real pid witness: Linux")
class LateChildWitnessTest(unittest.TestCase):
    """#8488 : le témoin du constat, avec de vrais pid. Le parent attend un
    déclencheur, fork un enfant, sort ; le relevé est pris avant le fork et
    servi au suivi après l'adoption."""

    def setUp(self):
        self.notes = []
        self.runner = SimpleNamespace(db=None, host="test", runner_id="test",
                                      container_runtime=lambda: None)
        self.tracker = background.Tracker(self.runner, log=self.notes.append)
        support.adopt_orphans(self, self.tracker)
        if not self.tracker.subreaper:
            self.skipTest("subreaper unavailable")
        try:
            platform.children()
        except platform.NotAvailable:
            self.skipTest("adopted child list unavailable")
        self.addCleanup(self._close_observed)

    def _close_observed(self):
        with self.tracker.observed_lock:
            for handle in self.tracker.observed_handles.values():
                handle.close()
            self.tracker.observed_handles.clear()
            self.tracker.observed_children.clear()

    def _waiting_parent(self):
        lire, ecrire = os.pipe()
        code = ("import os, sys\n"
                "os.read(int(sys.argv[1]), 1)\n"
                "pid = os.fork()\n"
                "if pid == 0:\n"
                "    import time; time.sleep(60); os._exit(0)\n"
                "print(pid, flush=True)\n"
                "os._exit(0)\n")
        parent = subprocess.Popen([sys.executable, "-c", code, str(lire)],
                                  pass_fds=(lire,), stdout=subprocess.PIPE,
                                  text=True, start_new_session=True)
        os.close(lire)
        self.addCleanup(self._close_parent, parent)
        row = next(p for p in platform.process_table() if p["pid"] == parent.pid)
        handle = ProcessHandle.open(parent.pid, row["start"])
        self.assertIsNotNone(handle)
        self.addCleanup(handle.close)
        return parent, ecrire, row, handle

    @staticmethod
    def _close_parent(parent):
        # Tant que le parent n'est pas moissonné, son pgid ne peut pas être
        # recyclé : le tuer avec son groupe est sûr (le témoin garde C dedans).
        if parent.poll() is None:
            try:
                os.killpg(parent.pid, signal.SIGKILL)
            except ProcessLookupError:
                parent.kill()
        try:
            parent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            parent.kill()
            parent.wait(timeout=5)
        parent.stdout.close()

    def _fork_and_exit(self, parent, ecrire):
        os.write(ecrire, b"x")
        os.close(ecrire)
        self.assertTrue(select.select([parent.stdout], [], [], 5)[0])
        child = int(parent.stdout.readline())
        self.addCleanup(self._kill_child, child)
        self.assertEqual(parent.wait(timeout=5), 0)
        until = time.monotonic() + 5
        while True:
            rows = {p["pid"]: p for p in platform.children()}
            if child in rows and not rows[child]["zombie"]:
                break
            self.assertLess(time.monotonic(), until, "child not adopted")
            time.sleep(0.01)
        self.assertEqual(os.getpgid(child), parent.pid)
        return child

    @staticmethod
    def _kill_child(child):
        try:
            os.kill(child, signal.SIGKILL)
        except ProcessLookupError:
            return
        until = time.monotonic() + 5
        while time.monotonic() < until:
            try:
                if os.waitpid(child, os.WNOHANG)[0]:
                    return
            except ChildProcessError:
                return
            time.sleep(0.01)

    def _witness(self, snapshot):
        parent, ecrire, row, handle = self._waiting_parent()
        with mock.patch.object(background.storage, "of"):
            entry = self.tracker.start(agent="test", turn_id="late-child",
                                       pgid=parent.pid, members=[row], containers=[],
                                       grace_s=60, now=0, handles={parent.pid: handle})
        self.assertTrue(entry.adoption_watched)
        child = self._fork_and_exit(parent, ecrire)
        stale = [row] if snapshot else []
        with mock.patch.object(background.storage, "of") as store, \
                mock.patch.object(os, "killpg") as killpg:
            self.tracker._refresh(entry, stale, now=2)
        killpg.assert_not_called()
        self.assertTrue(entry.unverified)
        self.assertTrue(any("adopted after the scan" in note for note in self.notes))
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "late-child", orphan=True, containers=None)
        self.assertIsNone(entry.pgid)
        return entry, child

    def test_stale_snapshot_with_the_parent_still_shown_alive(self):
        self._witness(snapshot=True)

    def test_child_born_after_an_empty_snapshot(self):
        self._witness(snapshot=False)

    def test_no_live_member_left_closes_done(self):
        parent, ecrire, row, handle = self._waiting_parent()
        with mock.patch.object(background.storage, "of"):
            entry = self.tracker.start(agent="test", turn_id="no-late-child",
                                       pgid=parent.pid, members=[row], containers=[],
                                       grace_s=60, now=0, handles={parent.pid: handle})
        child = self._fork_and_exit(parent, ecrire)
        self._kill_child(child)
        with mock.patch.object(background.storage, "of") as store:
            self.tracker._refresh(entry, [row], now=2)
        self.assertFalse(entry.unverified)
        store.return_value.turn_resources.close_turn.assert_called_once_with(
            "no-late-child", orphan=False, containers=None)


if __name__ == "__main__":
    unittest.main()
