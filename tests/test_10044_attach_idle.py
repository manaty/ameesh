# SPDX-License-Identifier: AGPL-3.0-only
"""#7291 : un attach critique dont les entrées attendent sans humain rend le bail.

Le constat (manaty/ameesh#7291) : `avatar-smichea`, critique, est resté attaché
sans activité humaine pendant que ses entrées attendaient ; le fil
`check_inputs` ne journalisait que « inputs waiting for more than 10 min » et
le bail n'était rendu qu'à `--max` (2 h). Ces tests couvrent la détermination
L242c sans exécuteur, le seuil configurable, le signal neutre du journal A0
(état `attach-conversation.json`, jamais la TUI), l'absence de coupe quand
l'activité n'est pas observable, le retour propre du bail avec réveil de
l'exécuteur, et la notification de bureau.
"""
from __future__ import annotations

import dataclasses
import io
import json
import os
import pty
import shlex
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from ameesh import attach, attach_journal, attach_mail, config as config_mod
from ameesh import mail, registry
from ameesh.runner import AgentWorker, Runner, _attach_session_summary, run_attach

from .support import FAKEBIN, PgTestCase

NOTIFY_SEND = os.path.join(FAKEBIN, "notify-send")
NAME = "att44"


class DecisionTest(unittest.TestCase):
    """Le seuil, le signal humain et le repli sûr, hors base."""

    def test_waiting_and_inactivity_must_both_exceed_the_threshold(self):
        now = 10_000.0
        self.assertTrue(attach.idle_return_due(now, now - 400, now - 400, 300))
        # un prompt humain sans Stop (tour en cours) interdit toujours la coupe
        self.assertFalse(attach.idle_return_due(now, now - 400, now - 400, 300,
                                                turn_open=True))
        # entrées récentes : pas de coupe
        self.assertFalse(attach.idle_return_due(now, now - 100, now - 400, 300))
        # activité humaine récente : elle remet le compteur
        self.assertFalse(attach.idle_return_due(now, now - 400, now - 100, 300))
        # pas d'observation humaine : jamais de coupe sur une supposition
        self.assertFalse(attach.idle_return_due(now, now - 400, None, 300))
        # seuil absent ou nul : mécanisme désactivé
        self.assertFalse(attach.idle_return_due(now, now - 400, now - 400, 0))

    def test_duration_text_is_stable_for_logs_and_notifications(self):
        self.assertEqual(attach.duration_text(20), "20 s")
        self.assertEqual(attach.duration_text(20 * 60), "20 min")
        self.assertEqual(attach.duration_text(90 * 60), "1 h 30")

    def test_threshold_has_a_safe_default(self):
        self.assertEqual(attach.critical_idle_threshold(SimpleNamespace()), 1200.0)
        self.assertEqual(
            attach.critical_idle_threshold(
                SimpleNamespace(attach_critical_idle_s="nope")), 1200.0)
        self.assertEqual(
            attach.critical_idle_threshold(
                SimpleNamespace(attach_critical_idle_s=-5)), 1200.0)
        self.assertEqual(
            attach.critical_idle_threshold(
                SimpleNamespace(attach_critical_idle_s=60)), 60.0)
        # 0 est un choix explicite : le mécanisme est désactivé
        self.assertEqual(
            attach.critical_idle_threshold(
                SimpleNamespace(attach_critical_idle_s=0)), 0.0)

    def test_criticality_is_the_existing_l242c_determination(self):
        directory = tempfile.mkdtemp(prefix="ameesh-test-10044-crit-")
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        cfg = SimpleNamespace(critical_agents=(NAME,), canon="", state_dir=directory)
        self.assertTrue(attach.is_critical(cfg, None, NAME))
        # sans canon ni rôle critique, l'agent ne l'est pas
        plain = SimpleNamespace(critical_agents=(), canon="", state_dir=directory)
        row = {"name": NAME, "roles": []}
        self.assertFalse(attach.is_critical(plain, None, NAME, agent=row))

    def test_unreadable_roles_fall_back_to_critical(self):
        directory = tempfile.mkdtemp(prefix="ameesh-test-10044-crit-")
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        cfg = SimpleNamespace(critical_agents=(), canon="/canon/illisible",
                              state_dir=directory)
        with mock.patch("ameesh.canon.load_configured", side_effect=OSError("boom")):
            self.assertTrue(attach.is_critical(cfg, None, NAME))

    def test_idle_notice_names_the_agent_the_delay_and_the_reattach(self):
        title, body = attach_mail.notice_idle(NAME, 20 * 60)
        self.assertIn(NAME, title)
        self.assertIn(NAME, body)
        self.assertIn("20 min", body)
        self.assertIn("ameesh attach %s" % NAME, body)
        self.assertNotIn("SECRET", body)

    def test_idle_summary_names_the_reattach_after_the_session(self):
        terminal = SimpleNamespace(wrote=False, path="")
        out = io.StringIO()
        with redirect_stdout(out):
            _attach_session_summary(terminal, 100.0, name=NAME,
                                    idle={"waited": 20 * 60})
        text = out.getvalue()
        self.assertIn("critical agent idle", text)
        self.assertIn("ameesh attach %s" % NAME, text)
        self.assertNotIn("[att44] attach:", text)


class ActivityTest(unittest.TestCase):
    """Le journal A0 : l'état écrit par le hook avant l'entrée human_message."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-test-10044-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.makedirs(os.path.join(self.tmp, NAME))
        self.cfg = SimpleNamespace(agent_dir=lambda n: os.path.join(self.tmp, n))

    def _state(self, **payload):
        path = os.path.join(self.tmp, NAME, attach_journal.STATE_FILE)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def test_matching_session_gives_the_last_prompt_time(self):
        stamp = time.time() - 60
        self._state(session="s-1", turn=str(int(stamp * 1000)),
                    prompt_at=str(int(stamp * 1000)), seq=2)
        got = attach_journal.human_activity(self.cfg, NAME, "s-1")
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got[0], stamp, delta=1.0)
        self.assertFalse(got[1])          # Stop reçu : harnais au repos

    def test_prompt_without_stop_marks_the_turn_open(self):
        stamp = time.time() - 60
        self._state(session="s-1", turn=str(int(stamp * 1000)),
                    prompt_at=str(int(stamp * 1000)), seq=1)
        got = attach_journal.human_activity(self.cfg, NAME, "s-1")
        self.assertIsNotNone(got)
        self.assertTrue(got[1])           # prompt sans Stop : tour en cours
        self.assertFalse(attach.idle_return_due(time.time(), time.time() - 3600,
                                                got[0], 60.0, turn_open=got[1]))

    def test_another_session_without_a_prompt_is_not_observable(self):
        self._state(session="s-old", turn=str(int((time.time() - 3600) * 1000)),
                    prompt_at=str(int((time.time() - 3600) * 1000)), seq=2)
        self.assertIsNone(attach_journal.human_activity(self.cfg, NAME, "s-new"))
        # une session neuve dont le premier prompt est daté après `since` est
        # observable : c'est le seul écrivain de cet attach (verrou de session).
        self._state(session="s-new", turn=str(int((time.time() - 10) * 1000)),
                    prompt_at=str(int((time.time() - 10) * 1000)), seq=1)
        self.assertIsNotNone(attach_journal.human_activity(
            self.cfg, NAME, "", since=time.time() - 60))

    def test_stop_only_state_is_not_observable(self):
        # état perdu puis Stop : next_ids daterait `turn` maintenant, mais ce
        # n'est pas un prompt humain ; sans `prompt_at`, aucune preuve.
        attach_journal.next_ids(self.cfg, NAME, "s-1", "Stop")
        state = attach_journal._read_state(
            os.path.join(self.tmp, NAME, attach_journal.STATE_FILE))
        self.assertNotIn("prompt_at", {k: v for k, v in state.items() if v})
        self.assertIsNone(attach_journal.human_activity(self.cfg, NAME, "s-1"))
        # un ancien état (turn seul, sans prompt_at) ne prouve rien non plus
        self._state(session="s-1", turn=str(int(time.time() * 1000)), seq=2)
        self.assertIsNone(attach_journal.human_activity(self.cfg, NAME, "s-1"))

    def test_missing_or_corrupt_state_means_not_observable(self):
        self.assertIsNone(attach_journal.human_activity(self.cfg, NAME, "s-1"))
        self._state(session="s-1", turn="not-a-number",
                    prompt_at="not-a-number", seq=1)
        self.assertIsNone(attach_journal.human_activity(self.cfg, NAME, "s-1"))
        self._state(session="s-1", turn="1", prompt_at="1", seq=1)
        self.assertIsNone(attach_journal.human_activity(self.cfg, NAME, "s-1"))


class ConfigTest(unittest.TestCase):
    """Le seuil est configurable, et une valeur illisible garde le défaut."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ameesh-test-10044-config-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".config", "ameesh"))

    def _load(self, **env):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            return config_mod.load(env=dict(env))

    def test_default_is_twenty_minutes(self):
        self.assertEqual(self._load().attach_critical_idle_s, 1200.0)

    def test_environment_and_file_override(self):
        self.assertEqual(
            self._load(AMEESH_ATTACH_CRITICAL_IDLE_S="90").attach_critical_idle_s,
            90.0)
        with open(os.path.join(self.home, ".config", "ameesh", "config.json"),
                  "w", encoding="utf-8") as handle:
            json.dump({"attach_critical_idle_s": 45}, handle)
        self.assertEqual(self._load().attach_critical_idle_s, 45.0)
        # 0 désactive explicitement
        self.assertEqual(
            self._load(AMEESH_ATTACH_CRITICAL_IDLE_S="0").attach_critical_idle_s, 0.0)

    def test_unreadable_value_keeps_the_safe_default(self):
        self.assertEqual(
            self._load(AMEESH_ATTACH_CRITICAL_IDLE_S="nope").attach_critical_idle_s,
            1200.0)
        self.assertEqual(
            self._load(AMEESH_ATTACH_CRITICAL_IDLE_S="-3").attach_critical_idle_s,
            1200.0)


class AttachIdleEndToEndTest(PgTestCase):
    """Bout en bout avec le faux harnais : bail, réveil, notification, pas de TUI."""

    def setUp(self):
        super().setUp()
        self.register(NAME, "claude", cwd=self.tmp)
        self.notify_log = os.path.join(self.tmp, "notify.log")
        for name, value in (("INPUT_CHECK", attach.INPUT_CHECK),
                            ("INPUT_DELAY", attach.INPUT_DELAY),
                            ("IDLE_STOP_GRACE", attach.IDLE_STOP_GRACE)):
            self.addCleanup(setattr, attach, name, value)
        attach.INPUT_CHECK = 0.02
        attach.IDLE_STOP_GRACE = 1.0

    def _prepare(self, *, critical: bool, threshold: float, state: str = "old",
                 age: float = 3600.0, seq: int = 2):
        cfg = dataclasses.replace(
            self.cfg, attach_critical_idle_s=threshold,
            critical_agents=(NAME,) if critical else ())
        self.db.execute(
            "UPDATE agent_registry SET session_id = 'claude-sess-1',"
            " session_origin = 'claude-sess-1' WHERE name = %s", (NAME,))
        message = mail.send(self.db, "alice", NAME, "question en attente")
        self.db.execute(
            "UPDATE agent_mailbox SET created_at = now() - make_interval(secs => %s)"
            " WHERE id = %s", (age, message))
        directory = cfg.agent_dir(NAME)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, attach_journal.STATE_FILE)
        if state == "old":
            stamp = int((time.time() - age) * 1000)
            payload = {"session": "claude-sess-1", "turn": str(stamp),
                       "prompt_at": str(stamp), "seq": seq}
        else:
            payload = None
        if payload is not None:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
        elif os.path.exists(path):
            os.unlink(path)
        return cfg, message

    def _env(self, marker: str, hang: float, **extra):
        env = {
            "AMEESH_BIN_DIR": FAKEBIN,
            "AMEESH_NOTIFY_SEND_BIN": NOTIFY_SEND,
            "AMEESH_OSASCRIPT_BIN": NOTIFY_SEND,
            "AMEESH_FAKE_NOTIFY_LOG": self.notify_log,
            "AMEESH_TEST_RUN": "touch %s" % shlex.quote(marker),
            "AMEESH_TEST_HANG_AFTER_RESULT": str(hang),
        }
        env.update(extra)
        return env

    def _attach_in_thread(self, cfg, env):
        attach_db = self.connect()
        self.addCleanup(attach_db.close)
        result: dict = {}

        def run() -> None:
            with mock.patch.dict(os.environ, env):
                result["code"] = run_attach(cfg, attach_db, NAME, ttl=30,
                                            max_seconds=20)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, result

    def _wait(self, marker: str, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not os.path.exists(marker) and time.monotonic() < deadline:
            time.sleep(0.01)

    def _notify_lines(self) -> list:
        if not os.path.exists(self.notify_log):
            return []
        with open(self.notify_log, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _log(self, cfg) -> str:
        path = os.path.join(cfg.agent_dir(NAME), "attach.log")
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_critical_idle_returns_the_lease_and_wakes_the_executor(self):
        cfg, message = self._prepare(critical=True, threshold=1.0)
        thread, result = self._attach_in_thread(
            cfg, self._env(os.path.join(self.tmp, "pret"), 30))
        self._wait(os.path.join(self.tmp, "pret"))
        thread.join(15)
        self.assertFalse(thread.is_alive(), "l'attach n'a pas rendu la main")
        self.assertEqual(result.get("code"), 0)
        # bail rendu, courrier dû tout de suite (pas de fenêtre L125)
        self.assertIsNone((registry.get(self.db, NAME) or {}).get("lease_owner"))
        self.assertEqual(attach_mail.due_marker(cfg, NAME), message)
        lease = registry.claim(self.db, NAME, "runner-10044", 3600)
        self.addCleanup(registry.release, self.db, NAME, "runner-10044",
                        int(lease["lease_epoch"]))
        worker = AgentWorker(
            Runner(dataclasses.replace(cfg, mail_batch=90.0), self.db, once=False),
            registry.get(self.db, NAME), lease)
        spec = worker._mail_spec(mail.unread_active(self.db, NAME))
        self.assertIsNotNone(spec)
        self.assertEqual(spec["ids"], [message])
        # notification de bureau : agent, délai, commande de réattache
        lines = self._notify_lines()
        self.assertEqual(len(lines), 1, lines)
        text = " ".join(lines[0])
        self.assertIn(NAME, text)
        self.assertIn("ameesh attach %s" % NAME, text)
        self.assertIn("entrées en attente", text)
        # ligne explicite dans attach.log
        journal = self._log(cfg)
        self.assertIn("critical agent, inputs waiting", journal)
        self.assertIn("returning the lease to the runner", journal)

    def test_open_human_turn_is_not_cut(self):
        # prompt humain ancien mais sans Stop : le harnais travaille encore,
        # aucune coupe même si les entrées attendent depuis une heure.
        cfg, message = self._prepare(critical=True, threshold=1.0, seq=1)
        marker = os.path.join(self.tmp, "pret-tour-ouvert")
        thread, result = self._attach_in_thread(cfg, self._env(marker, 1.2))
        self._wait(marker)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(self._notify_lines(), [])
        journal = self._log(cfg)
        self.assertIn("a human turn is in progress", journal)
        self.assertNotIn("returning the lease to the runner", journal)
        # le détachement ordinaire marque quand même le courrier dû (#7861)
        self.assertEqual(attach_mail.due_marker(cfg, NAME), message)

    def test_non_critical_agent_keeps_the_old_behaviour(self):
        cfg, message = self._prepare(critical=False, threshold=0.5)
        marker = os.path.join(self.tmp, "pret-non-critique")
        thread, result = self._attach_in_thread(cfg, self._env(marker, 1.2))
        self._wait(marker)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(self._notify_lines(), [])
        journal = self._log(cfg)
        self.assertNotIn("critical agent, inputs waiting", journal)
        self.assertNotIn("returning the lease to the runner", journal)
        # le détachement ordinaire marque quand même le courrier dû (#7861)
        self.assertEqual(attach_mail.due_marker(cfg, NAME), message)

    def test_recent_human_activity_resets_the_counter(self):
        # Le journal A0 devient observable pendant l'attach : le compteur part
        # de ce prompt, pas de l'arrivée des entrées. Sans cette remise, la
        # coupe tomberait dès le premier contrôle (entrées vieilles d'une heure).
        cfg, _message = self._prepare(critical=True, threshold=1.0, state=None)
        marker = os.path.join(self.tmp, "pret-recent")
        thread, result = self._attach_in_thread(cfg, self._env(marker, 1.2))
        self._wait(marker)
        time.sleep(0.4)
        path = os.path.join(cfg.agent_dir(NAME), attach_journal.STATE_FILE)
        with open(path, "w", encoding="utf-8") as handle:
            stamp = str(int(time.time() * 1000))
            json.dump({"session": "claude-sess-1", "turn": stamp,
                       "prompt_at": stamp, "seq": 2}, handle)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(self._notify_lines(), [])
        journal = self._log(cfg)
        self.assertNotIn("returning the lease to the runner", journal)

    def test_unobservable_activity_never_cuts(self):
        cfg, _message = self._prepare(critical=True, threshold=0.5, state=None)
        marker = os.path.join(self.tmp, "pret-inobservable")
        thread, result = self._attach_in_thread(cfg, self._env(marker, 1.2))
        self._wait(marker)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(self._notify_lines(), [])
        journal = self._log(cfg)
        self.assertIn("human activity is not observable", journal)
        self.assertNotIn("returning the lease to the runner", journal)


class NoTuiTest(PgTestCase):
    """#7291/#7789 : la décision et le résumé ne touchent jamais la TUI."""

    def setUp(self):
        super().setUp()
        self.register(NAME, "claude", cwd=self.tmp)
        self.notify_log = os.path.join(self.tmp, "notify.log")
        for name, value in (("INPUT_CHECK", attach.INPUT_CHECK),
                            ("IDLE_STOP_GRACE", attach.IDLE_STOP_GRACE)):
            self.addCleanup(setattr, attach, name, value)
        attach.INPUT_CHECK = 0.02
        attach.IDLE_STOP_GRACE = 1.0

    def test_no_idle_byte_reaches_the_harness_terminal(self):
        cfg = dataclasses.replace(
            self.cfg, attach_critical_idle_s=2.0, critical_agents=(NAME,))
        self.db.execute(
            "UPDATE agent_registry SET session_id = 'claude-sess-1',"
            " session_origin = 'claude-sess-1' WHERE name = %s", (NAME,))
        mail.send(self.db, "alice", NAME, "question en attente")
        self.db.execute(
            "UPDATE agent_mailbox SET created_at = now() - interval '1 hour'"
            " WHERE recipient = %s", (NAME,))
        os.makedirs(cfg.agent_dir(NAME), exist_ok=True)
        with open(os.path.join(cfg.agent_dir(NAME), attach_journal.STATE_FILE),
                  "w", encoding="utf-8") as handle:
            stamp = str(int((time.time() - 3600) * 1000))
            json.dump({"session": "claude-sess-1", "turn": stamp,
                       "prompt_at": stamp, "seq": 2}, handle)
        marker = os.path.join(self.tmp, "pret-tui")
        env = {
            "AMEESH_BIN_DIR": FAKEBIN,
            "AMEESH_NOTIFY_SEND_BIN": NOTIFY_SEND,
            "AMEESH_OSASCRIPT_BIN": NOTIFY_SEND,
            "AMEESH_FAKE_NOTIFY_LOG": self.notify_log,
            "AMEESH_TEST_RUN": "touch %s" % shlex.quote(marker),
            "AMEESH_TEST_READ_STDIN": "1",
            "AMEESH_TEST_HANG_AFTER_RESULT": "30",
        }
        attach_db = self.connect()
        self.addCleanup(attach_db.close)
        result: dict = {}
        input_sent = threading.Event()
        human_activity = attach_journal.human_activity

        def observed_activity(*args, **kwargs):
            if not input_sent.is_set():
                return None
            return human_activity(*args, **kwargs)

        def run() -> None:
            with mock.patch.dict(os.environ, env), mock.patch.object(
                    attach_journal, "human_activity", side_effect=observed_activity):
                result["code"] = run_attach(cfg, attach_db, NAME, ttl=30,
                                            max_seconds=90)

        master, slave = pty.openpty()
        saved = {0: os.dup(0), 1: os.dup(1), 2: os.dup(2)}
        for which in (0, 1, 2):
            os.dup2(slave, which)
        os.close(slave)
        blocks: list[str] = []
        stdin_read = threading.Event()

        def read() -> None:
            while True:
                try:
                    block = os.read(master, 65536)
                except OSError:
                    return
                if not block:
                    return
                blocks.append(block.decode("utf-8", "replace"))
                if '"subtype": "stdin"' in "".join(blocks):
                    stdin_read.set()

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 60
            while (not os.path.exists(marker) and thread.is_alive()
                   and time.monotonic() < deadline):
                time.sleep(0.01)
            self.assertTrue(os.path.exists(marker), "le faux harnais n'a pas démarré")
            os.write(master, b"bonjour\n")
            self.assertTrue(stdin_read.wait(60), "le harnais n’a pas lu l’entrée")
            input_sent.set()
            thread.join(15)
            self.assertFalse(thread.is_alive(), "l'attach n'a pas rendu la main")
        finally:
            input_sent.set()
            for which, fd in saved.items():
                os.dup2(fd, which)
                os.close(fd)
            reader.join(timeout=5)
            os.close(master)
        self.assertEqual(result.get("code"), 0)
        text = "".join(blocks).replace("\r\n", "\n")
        # Les lignes d'avant le Popen (bail, attente, argv) précèdent le
        # harnais : seul ce qui est écrit PENDANT qu'il tient le terminal
        # compterait pour la TUI. On part de sa première lecture de stdin.
        start = text.find('{"type": "system", "subtype": "stdin"')
        self.assertGreaterEqual(start, 0, text)
        self.assertIn('"line": "bonjour"', text)
        # le journal d'attach ne touche pas la TUI du harnais
        during = text[start:]
        self.assertNotIn("[att44] attach:", during)
        self.assertNotIn("[att44] harness stopped", during)
        # le résumé de fin de session, lui, est rendu sur le terminal après
        # restore(), avec la commande de réattache
        self.assertIn("attach: critical agent idle", during)
        self.assertIn("ameesh attach %s" % NAME, during)
        self.assertEqual(len(self._lines()), 1)

    def _lines(self) -> list:
        if not os.path.exists(self.notify_log):
            return []
        with open(self.notify_log, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
