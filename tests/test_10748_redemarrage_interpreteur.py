# SPDX-License-Identifier: AGPL-3.0-only
"""#10748 : le runner redémarre au repos quand l'interpréteur est remplacé.

Depuis #10741, le préflight signale un exécutable « (deleted) » avec le bon
venv (« interpréteur remplacé, redémarrage au repos dû »). Ce lot planifie le
redémarrage : deux relevés de `/proc/self/exe`, plus aucune réclamation ni
nouveau tour, attente du repos complet (aucun worker, aucun travail de fond,
aucun enfant direct, deux relevés), verrou d'hôte pour qu'un seul runner
redémarre à la fois, trace JSONL, puis `os.execv` de la même invocation (le
verrou est hérité et rendu par la nouvelle image après constat de l'exécutable
sain).

Témoins : exe supprimé au repos → redémarrage réel en sous-processus puis exe
sain ; tour/enfant en cours → attendu jusqu'au repos ; deux runners → un à la
fois.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from ameesh import config as config_mod
from ameesh import registry
from ameesh import runner as runner_mod
from ameesh import runtime_restart

from .support import SRC
from .test_10741_interpreteur_remplace import REAL_PYTHON, env_enfant


class _FakeBackground:
    def __init__(self, running: int = 0) -> None:
        self._running = running

    def running_count(self) -> int:
        return self._running


class _FakeWorker:
    def __init__(self, alive: bool = True) -> None:
        self._alive = alive
        self.wake = threading.Event()

    def is_alive(self) -> bool:
        return self._alive


def _fake_runner(state_dir: str, **kwargs):
    base = dict(
        cfg=types.SimpleNamespace(state_dir=state_dir),
        host="atelier-test",
        runner_id="runner-test",
        restart_for_stale=False,
        _stale_woken=False,
        restart_for_runtime=False,
        _runtime_woken=False,
        _runtime_lock_fd=None,
        _runtime_removed_exe="",
        _runtime_detecte=runtime_restart.Releve(ecart=0.0),
        _runtime_quiet=runtime_restart.Releve(ecart=0.0),
        _runtime_wait_logged=False,
        lock=threading.Lock(),
        workers={},
        background=_FakeBackground(0),
        harness_pids=set(),
        wake_all=threading.Event(),
    )
    base.update(kwargs)
    fake = types.SimpleNamespace(**base)
    fake._runtime_restart_ready = types.MethodType(
        runner_mod.Runner._runtime_restart_ready, fake)
    return fake


class AnalyseLienTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-10748-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.exe = self.root / "python3.12"
        shutil.copyfile(REAL_PYTHON, self.exe)
        self.exe.chmod(0o755)

    def test_meme_interpreteur_supprime_et_remplace_par_fichier_sain(self):
        self.assertEqual(
            runtime_restart.analyse_lien("%s (deleted)" % self.exe, str(self.exe)),
            os.path.realpath(self.exe))

    def test_lien_non_supprime_ignore(self):
        self.assertEqual(
            runtime_restart.analyse_lien(str(self.exe), str(self.exe)), "")

    def test_autre_executable_ignore(self):
        autre = self.root / "autre-python"
        shutil.copyfile(REAL_PYTHON, autre)
        autre.chmod(0o755)
        self.assertEqual(
            runtime_restart.analyse_lien("%s (deleted)" % self.exe, str(autre)), "")

    def test_nouvel_executable_absent_ou_non_executable_ignore(self):
        chemin = self.root / "absent"
        self.assertEqual(
            runtime_restart.analyse_lien("%s (deleted)" % chemin, str(chemin)), "")
        self.exe.chmod(0o644)
        self.assertEqual(
            runtime_restart.analyse_lien("%s (deleted)" % self.exe, str(self.exe)), "")

    def test_interpreteur_remplace_lit_proc_self_exe(self):
        faux = self.root / "proc"
        (faux / "self").mkdir(parents=True)
        (faux / "self" / "exe").symlink_to("%s (deleted)" % self.exe)
        self.assertEqual(
            runtime_restart.interpreteur_remplace(proc=str(faux),
                                                  executable=str(self.exe)),
            os.path.realpath(self.exe))


class ReleveTest(unittest.TestCase):
    def test_deux_releves_espaces_puis_negatif_remet_a_zero(self):
        horloge = [100.0]
        releve = runtime_restart.Releve(ecart=1.0, horloge=lambda: horloge[0])
        self.assertFalse(releve.observer(True))
        horloge[0] = 100.5
        self.assertFalse(releve.observer(True))
        horloge[0] = 101.0
        self.assertTrue(releve.observer(True))
        self.assertTrue(releve.observer(False) is False)
        self.assertFalse(releve.observer(True))
        horloge[0] = 102.0
        self.assertTrue(releve.observer(True))


class VerrouHoteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-10748-")
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name

    def test_un_seul_verrou_a_la_fois(self):
        fd = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(fd)
        try:
            self.assertIsNone(runtime_restart.acquerir_verrou(self.state))
        finally:
            runtime_restart.liberer_verrou(fd)
        fd2 = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(fd2)
        runtime_restart.liberer_verrou(fd2)

    def test_confirmer_reprise_rend_le_verrou_et_trace(self):
        fd = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(fd)
        runtime_restart.heriter_verrou(fd)
        self.assertIn(runtime_restart.LOCK_ENV, os.environ)
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value=""):
            etat = runtime_restart.confirmer_reprise(
                self.state, host="hote", runner_id="runner-1")
        self.assertEqual(etat, "reprise-saine")
        self.assertNotIn(runtime_restart.LOCK_ENV, os.environ)
        fd2 = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(fd2, "le verrou devait être rendu par l'image neuve")
        runtime_restart.liberer_verrou(fd2)
        lignes = [json.loads(ligne) for ligne in
                  (Path(self.state) / runtime_restart.TRACE_NAME).read_text().splitlines()]
        self.assertEqual(lignes[-1]["evenement"], "reprise-saine")
        self.assertEqual(lignes[-1]["host"], "hote")

    def test_confirmer_reprise_encore_remplacee(self):
        fd = runtime_restart.acquerir_verrou(self.state)
        runtime_restart.heriter_verrou(fd)
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value="/usr/bin/python3.12"):
            etat = runtime_restart.confirmer_reprise(
                self.state, host="hote", runner_id="runner-1")
        self.assertEqual(etat, "reprise-encore-remplacee")
        fd2 = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(fd2)
        runtime_restart.liberer_verrou(fd2)

    def test_descripteur_etranger_n_est_pas_rendu(self):
        fd = runtime_restart.acquerir_verrou(self.state)
        self.addCleanup(runtime_restart.liberer_verrou, fd)
        etranger = os.open(os.path.join(self.state, "autre"), os.O_CREAT | os.O_RDWR,
                           0o600)
        self.addCleanup(os.close, etranger)
        os.environ[runtime_restart.LOCK_ENV] = str(etranger)
        self.addCleanup(os.environ.pop, runtime_restart.LOCK_ENV, None)
        self.assertEqual(runtime_restart.confirmer_reprise(self.state), "")
        self.assertIsNone(runtime_restart.acquerir_verrou(self.state),
                          "le vrai verrou ne devait pas être rendu")
        os.fstat(etranger)  # le descripteur étranger reste ouvert

    def test_main_confirme_la_reprise_au_demarrage(self):
        with mock.patch.object(runner_mod, "load_config",
                               return_value=config_mod.Config(
                                   state_dir=self.state, host="hote",
                                   runner_id="runner-1")), \
                mock.patch.object(runner_mod, "_harden_executor_environment",
                                  return_value=True), \
                mock.patch.object(runtime_restart, "confirmer_reprise",
                                  return_value="reprise-saine") as confirmer, \
                mock.patch("ameesh.host_gate.gate_choice"), \
                mock.patch.object(runner_mod, "_connect_at_start",
                                  side_effect=runner_mod.StopRequested(signal.SIGTERM)):
            self.assertEqual(runner_mod.main(["--agents", "x"]), 0)
        confirmer.assert_called_once_with(self.state, host="hote",
                                          runner_id="runner-1")


class RedemarrageAuReposTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-10748-")
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        log = mock.patch.object(runner_mod, "log_async")
        log.start()
        self.addCleanup(log.stop)
        self.enfants = mock.patch.object(runtime_restart, "enfants_actifs",
                                         return_value=[])
        self.enfants.start()
        self.addCleanup(self.enfants.stop)

    def _nettoyer(self, runner):
        runner_mod.Runner.abandonner_redemarrage_interpreteur(runner, "test")

    def test_deux_releves_puis_verrou_et_trace(self):
        fake = _fake_runner(self.state)
        self.addCleanup(self._nettoyer, fake)
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value="/usr/bin/python3.12"):
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertFalse(fake.restart_for_runtime)
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertTrue(fake.restart_for_runtime)
            self.assertTrue(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertIsNotNone(fake._runtime_lock_fd)
            self.assertTrue(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
        self.assertEqual(os.environ[runtime_restart.LOCK_ENV],
                         str(fake._runtime_lock_fd))
        self.assertTrue(os.get_inheritable(fake._runtime_lock_fd))
        lignes = [json.loads(ligne) for ligne in
                  (Path(self.state) / runtime_restart.TRACE_NAME).read_text().splitlines()]
        evenements = [ligne["evenement"] for ligne in lignes]
        self.assertEqual(evenements, ["demande", "redemarrage"])
        self.assertIsNone(runtime_restart.acquerir_verrou(self.state))

    def test_releve_negatif_entre_deux_positifs_ne_confirme_pas(self):
        """Un relevé non supprimé remet le compteur à zéro : [chemin, "", chemin]
        ne confirme pas le remplacement sur le troisième appel."""
        fake = _fake_runner(self.state)
        self.addCleanup(self._nettoyer, fake)
        with mock.patch.object(
                runtime_restart, "interpreteur_remplace",
                side_effect=["/usr/bin/python3.12", "", "/usr/bin/python3.12",
                             "/usr/bin/python3.12"]):
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertFalse(fake.restart_for_runtime)
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertTrue(fake.restart_for_runtime)
            self.assertIsNone(fake._runtime_lock_fd)
            self.assertTrue(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertIsNotNone(fake._runtime_lock_fd)

    def test_tour_en_cours_attend_le_repos_et_bloque_le_second_runner(self):
        fake = _fake_runner(self.state)
        self.addCleanup(self._nettoyer, fake)
        worker = _FakeWorker(alive=True)
        fake.workers = {"agent": worker}
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value="/usr/bin/python3.12"):
            runner_mod.Runner._surveiller_interpreteur_remplace(fake)
            runner_mod.Runner._surveiller_interpreteur_remplace(fake)
            self.assertTrue(fake.restart_for_runtime)
            for _ in range(4):
                self.assertFalse(
                    runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertIsNone(fake._runtime_lock_fd)
            self.assertTrue(worker.wake.is_set())
            trace = (Path(self.state) / runtime_restart.TRACE_NAME).read_text()
            self.assertIn('"demande"', trace)
            self.assertNotIn('"redemarrage"', trace)
            worker._alive = False
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertTrue(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertIsNotNone(fake._runtime_lock_fd)

        autre = _fake_runner(self.state)
        self.addCleanup(self._nettoyer, autre)
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value="/usr/bin/python3.12"):
            runner_mod.Runner._surveiller_interpreteur_remplace(autre)
            runner_mod.Runner._surveiller_interpreteur_remplace(autre)
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(autre))
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(autre))
            self.assertIsNone(autre._runtime_lock_fd)
            trace = (Path(self.state) / runtime_restart.TRACE_NAME).read_text()
            self.assertEqual(trace.count('"attente-verrou"'), 1)
            self._nettoyer(fake)
            self.assertTrue(
                runner_mod.Runner._surveiller_interpreteur_remplace(autre))
            self.assertIsNotNone(autre._runtime_lock_fd)

    def test_background_enfant_ou_harnais_bloquent_le_repos(self):
        for kwargs in (
            {"background": _FakeBackground(1)},
            {"harness_pids": {12345}},
        ):
            fake = _fake_runner(self.state, restart_for_runtime=True, **kwargs)
            with self.subTest(**{cle: type(val).__name__ for cle, val in kwargs.items()}):
                for _ in range(3):
                    self.assertFalse(
                        runner_mod.Runner._runtime_restart_ready(fake))
        fake = _fake_runner(self.state, restart_for_runtime=True)
        with mock.patch.object(runtime_restart, "enfants_actifs",
                               return_value=[4242]):
            for _ in range(3):
                self.assertFalse(runner_mod.Runner._runtime_restart_ready(fake))

    def test_restart_pending_inclut_interpreteur_remplace(self):
        fake = _fake_runner(self.state, restart_for_runtime=True,
                            once=False, dry_run=False, mediated=False,
                            stop=threading.Event(), draining=threading.Event(),
                            sigterm_requested=False)
        self.assertTrue(runner_mod.Runner.restart_pending(fake))

    def test_run_turn_refuse_pendant_redemarrage(self):
        admission = mock.patch("ameesh.migrations.require_compatible_writer")
        admission.start()
        self.addCleanup(admission.stop)
        runner = types.SimpleNamespace(
            draining=threading.Event(), restart_for_runtime=True,
            runner_id="runner-1")
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        worker = types.SimpleNamespace(
            runner=runner, db=object(), name="remplace", epoch=1, fast_failure=True,
            agent=None, _attach_pending=lambda: False, _session_lock=mock.Mock(),
            resident=object(), state_dir=state_dir.name, _servir=mock.Mock(),
            _release_turn_memory=lambda *a, **k: None,
            _purge_turn_context=lambda: None,
            _sweep_child_reports=lambda: None,
            _settle_launched_turn_wake=lambda *a, **k: None,
            _settle_runner_retry=lambda *a, **k: None)
        worker._run_guarded_turn = types.MethodType(
            runner_mod.AgentWorker._run_guarded_turn, worker)
        worker._run_turn_or_defer = types.MethodType(
            runner_mod.AgentWorker._run_turn_or_defer, worker)
        worker._with_turn_id = runner_mod.AgentWorker._with_turn_id
        with mock.patch.object(registry, "restore_prompt", return_value=True) as restore, \
                mock.patch.object(registry, "get", return_value={}), \
                mock.patch.object(registry, "set_status") as set_status:
            self.assertFalse(runner_mod.AgentWorker.run_turn(worker, {}))
        restore.assert_called_once_with(worker.db, "remplace", "runner-1", 1)
        self.assertEqual(set_status.call_args[0][:3], (worker.db, "remplace", "queued"))
        self.assertIn("interpreter replaced",
                      set_status.call_args.kwargs["status_text"])
        self.assertFalse(worker.fast_failure)

    def test_stale_ne_contourne_pas_le_redemarrage_interpreteur(self):
        """#10748 (revue cx2) : code périmé constaté avec un interpréteur
        remplacé ne déclenche pas la sortie stale sans repos complet ni verrou."""
        fake = _fake_runner(self.state, restart_for_stale=True)
        self.addCleanup(self._nettoyer, fake)
        worker = _FakeWorker(alive=True)
        fake.workers = {"agent": worker}
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value="/usr/bin/python3.12"):
            # remplacement observé une fois : la confirmation est en cours,
            # le chemin stale ne doit pas partir avant elle.
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertFalse(
                runner_mod.Runner._stale_restart_ready(fake))
            # confirmé : le chemin strict attend le tour et le repos.
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertTrue(fake.restart_for_runtime)
            self.assertFalse(
                runner_mod.Runner._stale_restart_ready(fake))
            self.assertIsNone(fake._runtime_lock_fd)
            worker._alive = False
            while fake._runtime_lock_fd is None:
                self.assertFalse(
                    runner_mod.Runner._stale_restart_ready(fake))
                if runner_mod.Runner._surveiller_interpreteur_remplace(fake):
                    break
            self.assertIsNotNone(fake._runtime_lock_fd)
            self.assertFalse(
                runner_mod.Runner._stale_restart_ready(fake))
            trace = (Path(self.state) / runtime_restart.TRACE_NAME).read_text()
            self.assertIn('"redemarrage"', trace)
            self.assertNotIn('"annule"', trace)

    def test_stale_seul_reste_sans_verrou_hote(self):
        fake = _fake_runner(self.state, restart_for_stale=True)
        self.addCleanup(self._nettoyer, fake)
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value=""):
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
        self.assertFalse(fake.restart_for_runtime)
        self.assertTrue(runner_mod.Runner._stale_restart_ready(fake))

    def test_stale_pose_avant_la_confirmation_interpreteur(self):
        fake = _fake_runner(self.state, restart_for_stale=True)
        self.addCleanup(self._nettoyer, fake)
        with mock.patch.object(runtime_restart, "interpreteur_remplace",
                               return_value="/usr/bin/python3.12"):
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertFalse(
                runner_mod.Runner._stale_restart_ready(fake))
            self.assertFalse(
                runner_mod.Runner._surveiller_interpreteur_remplace(fake))
            self.assertTrue(fake.restart_for_runtime)
            self.assertFalse(
                runner_mod.Runner._stale_restart_ready(fake))

    def test_arret_pendant_le_remplacement_rend_le_verrou(self):
        fake = _fake_runner(self.state)
        fake.stop_on_signal = lambda: True
        fake.abandonner_redemarrage_interpreteur = types.MethodType(
            runner_mod.Runner.abandonner_redemarrage_interpreteur, fake)
        fd = runtime_restart.acquerir_verrou(self.state)
        fake._runtime_lock_fd = fd
        runtime_restart.heriter_verrou(fd)
        with mock.patch.object(runner_mod, "_message_remplacement"):
            self.assertEqual(runner_mod._replace_image_or_stop(fake), 0)
        self.assertNotIn(runtime_restart.LOCK_ENV, os.environ)
        libre = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(libre, "le verrou devait être rendu à l'annulation")
        runtime_restart.liberer_verrou(libre)
        trace = (Path(self.state) / runtime_restart.TRACE_NAME).read_text()
        self.assertIn('"annule"', trace)

    def test_echec_exec_rend_le_verrou(self):
        fake = _fake_runner(self.state)
        fake.stop_on_signal = lambda: False
        fake.abandonner_redemarrage_interpreteur = types.MethodType(
            runner_mod.Runner.abandonner_redemarrage_interpreteur, fake)
        fd = runtime_restart.acquerir_verrou(self.state)
        fake._runtime_lock_fd = fd
        runtime_restart.heriter_verrou(fd)
        with mock.patch.object(runner_mod, "_restart_with_installed_code",
                               return_value=False), \
                mock.patch.object(runner_mod, "_message_remplacement"):
            self.assertEqual(runner_mod._replace_image_or_stop(fake),
                             runner_mod.EXIT_RESTART)
        self.assertNotIn(runtime_restart.LOCK_ENV, os.environ)
        libre = runtime_restart.acquerir_verrou(self.state)
        self.assertIsNotNone(libre)
        runtime_restart.liberer_verrou(libre)

    def test_sweep_ne_reclame_pas(self):
        fake = _fake_runner(
            self.state, restart_for_runtime=True,
            power_hold=threading.Event(), draining=threading.Event(),
            _gate_settled=threading.Event(), db=object())
        fake._gate_settled.set()
        fake.report_liveness = lambda *a, **k: None
        fake.role_evaluation_once = lambda: None
        fake.expire_delegations_once = lambda: None
        fake.expire_operator_pauses_once = lambda: None
        fake.lift_device_gates_once = lambda: None
        fake.prune_events_once = lambda *a, **k: None
        fake.human_effort_once = lambda *a, **k: None
        fake.release_stopped_lots_once = mock.Mock(return_value=[])
        fake.release_closed_host_lots_once = mock.Mock(return_value=[])
        with mock.patch("ameesh.migrations.require_compatible_writer"), \
                mock.patch.object(registry, "reap", return_value=[]), \
                mock.patch.object(registry, "claimable") as claimable:
            runner_mod.Runner.sweep(fake)
        fake.release_stopped_lots_once.assert_not_called()
        claimable.assert_not_called()


class RedemarrageReelTest(unittest.TestCase):
    """Témoin de bout en bout : exe supprimé au repos → exec réel → exe sain."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ameesh-10748-e2e-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.venv = self.root / "venv"
        (self.venv / "bin").mkdir(parents=True)
        self.exe = self.venv / "bin" / "python"
        shutil.copyfile(REAL_PYTHON, self.exe)
        self.exe.chmod(0o755)
        self.state = self.root / "state"
        self.script = self.root / "runner_witness.py"
        self.script.write_text(
            "import os, sys, time\n"
            "from ameesh import runtime_restart\n"
            "state_dir = sys.argv[1]\n"
            "etat = runtime_restart.confirmer_reprise(\n"
            "    state_dir, host='hote-test', runner_id='runner-test')\n"
            "if etat:\n"
            "    print('reprise=%s' % etat, flush=True)\n"
            "    print('sain=%d' % (0 if runtime_restart.interpreteur_remplace() else 1),\n"
            "          flush=True)\n"
            "    print('pid=%d' % os.getpid(), flush=True)\n"
            "    raise SystemExit(0)\n"
            "print('ready', flush=True)\n"
            "sys.stdin.readline()\n"
            "releve = runtime_restart.Releve(ecart=0.05)\n"
            "while not releve.observer(bool(runtime_restart.interpreteur_remplace())):\n"
            "    time.sleep(0.02)\n"
            "ancien = runtime_restart.interpreteur_remplace()\n"
            "runtime_restart.tracer(state_dir, 'demande', host='hote-test',\n"
            "                       runner_id='runner-test', ancien_exe=ancien)\n"
            "fd = runtime_restart.acquerir_verrou(state_dir)\n"
            "assert fd is not None\n"
            "runtime_restart.heriter_verrou(fd)\n"
            "runtime_restart.tracer(state_dir, 'redemarrage', host='hote-test',\n"
            "                       runner_id='runner-test', ancien_exe=ancien)\n"
            "print('redemarrage', flush=True)\n"
            "argv = list(getattr(sys, 'orig_argv', [sys.executable] + sys.argv))\n"
            "os.execv(argv[0], argv)\n")

    def test_exe_deleted_au_repos_redemarre_puis_exe_sain(self):
        if not os.path.isfile(REAL_PYTHON) or not sys.platform.startswith("linux"):
            self.skipTest("preuve /proc de l'exe : Linux")
        env = env_enfant()
        env["PYTHONPATH"] = os.pathsep.join(
            [str(SRC)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
        enfant = subprocess.Popen(
            [str(self.exe), str(self.script), str(self.state)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env)
        self.addCleanup(self._arreter, enfant)
        self.assertEqual(enfant.stdout.readline().strip(), "ready")
        # remplacement système du binaire (nouvel inode), sous le processus
        temporaire = self.exe.with_name(self.exe.name + ".nouveau")
        shutil.copyfile(REAL_PYTHON, temporaire)
        temporaire.chmod(0o755)
        time.sleep(0.2)
        os.replace(temporaire, self.exe)
        enfant.stdin.write("go\n")
        enfant.stdin.flush()
        enfant.stdin.close()
        sortie = enfant.stdout.read()
        erreur = enfant.stderr.read()
        enfant.wait(timeout=30)
        self.assertEqual(enfant.returncode, 0, sortie + erreur)
        self.assertIn("redemarrage", sortie)
        self.assertIn("reprise=reprise-saine", sortie)
        self.assertIn("sain=1", sortie)
        self.assertIn("pid=%d" % enfant.pid, sortie,
                      "l'exec garde le même processus")
        lignes = [json.loads(ligne) for ligne in
                  (self.state / runtime_restart.TRACE_NAME).read_text().splitlines()]
        evenements = [ligne["evenement"] for ligne in lignes]
        self.assertEqual(evenements, ["demande", "redemarrage", "reprise-saine"])
        self.assertTrue(all(ligne["pid"] == enfant.pid for ligne in lignes))
        fd = runtime_restart.acquerir_verrou(str(self.state))
        self.assertIsNotNone(fd, "le verrou d'hôte devait être rendu à la reprise")
        runtime_restart.liberer_verrou(fd)

    @staticmethod
    def _arreter(enfant):
        if enfant.poll() is None:
            enfant.kill()
        try:
            enfant.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for flux in (enfant.stdin, enfant.stdout, enfant.stderr):
            if flux is not None and not flux.closed:
                flux.close()


if __name__ == "__main__":
    unittest.main()
