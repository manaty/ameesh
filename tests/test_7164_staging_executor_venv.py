# SPDX-License-Identifier: AGPL-3.0-only
"""#7164 : le venv de l'exécuteur de staging suit le commit qu'il déploie.

Le compte dédié n'est jamais touché par `vm.sh` : sans geste opérateur, un
correctif de l'exécuteur (#7053) restait inactif. Après chaque passe
`completed`, l'exécuteur dérive le paquet scellé du commit déployé, prépare
et active son venv (avance seulement, retour si le lancement échoue), et
enregistre la version réellement lancée ; `staging_executor_stale` part quand
elle reste en retard. Témoins : la séquence des étapes sur un vrai dépôt git
(étapes simulées), la passe de l'exécuteur du #4880, l'alerte, et la
dérivation du paquet sur le banc synthétique de #5666.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ameesh import staging_executor, staging_watch
from tests import test_4880_staging_executor as fixture
from tests import test_5666_venv_staging as banc

REAL_RUN = subprocess.run


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
               GIT_CONFIG_NOSYSTEM="1", HOME=repo)
    return REAL_RUN(["git", "-C", repo, *args], env=env, check=True,
                    capture_output=True, text=True).stdout.strip()


class Hote(unittest.TestCase):
    """Un clone dédié à deux commits et un venv de bascule sur l'ancien."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="7164-venv-")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.repo = os.path.join(self.root, "clone")
        os.mkdir(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "old")
        self.old = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "new")
        self.new = _git(self.repo, "rev-parse", "HEAD")
        self.share = os.path.join(self.root, "share")
        os.makedirs(os.path.join(self.share, "venv"))
        os.makedirs(os.path.join(self.share, "venv-" + self.old[:7]))
        os.symlink("venv-" + self.old[:7],
                   os.path.join(self.share, staging_executor.BASCULE_CURRENT))
        self.work = os.path.join(self.root, "auto")
        os.mkdir(self.work)
        self.package = os.path.join(self.root, "paquet-operateur")
        self.options = dict(venv_update=dict(
            venv=os.path.join(self.share, "venv"), package=self.package,
            work=self.work, python="/usr/bin/python3"))
        self.steps = []
        self.failing = {}

    def step(self, argv, cwd=None):
        self.steps.append(argv)
        name = "launch" if "-m" in argv else argv[3]
        if name == "deriver":
            os.mkdir(argv[argv.index("--output") + 1])
        if name == "activer":
            link = os.path.join(self.share, staging_executor.BASCULE_CURRENT)
            os.unlink(link)
            os.symlink("venv-" + argv[argv.index("--version") + 1], link)
        if name == "retour":
            link = os.path.join(self.share, staging_executor.BASCULE_CURRENT)
            os.unlink(link)
            os.symlink("venv-" + self.old[:7], link)
        error = self.failing.get(name)
        if isinstance(error, list):
            return error.pop(0) if error else None
        return error

    def refresh(self, sha=None, *, force=False):
        with mock.patch.object(staging_executor, "_venv_step", side_effect=self.step):
            return staging_executor.refresh_venv(
                self.options, self.repo, "/tree", sha or self.new, force=force)

    def names(self):
        return ["launch" if "-m" in argv else argv[3] for argv in self.steps]

    def live(self):
        return staging_executor.executor_venv(self.options)["live"]


class RefreshTest(Hote):
    def test_sealed_route_in_order_then_package_becomes_the_base(self):
        result = self.refresh()
        self.assertEqual(result, {"state": "installed", "from": self.old[:7],
                                  "to": self.new[:7]})
        self.assertEqual(self.names(), ["deriver", "produire", "preparer",
                                        "activer", "launch"])
        derive, manifest, prepare, activate, launch = self.steps
        package = os.path.join(self.work, "paquet-" + self.new[:7])
        # Derived from the operator package, from the deployed tree's tools.
        self.assertEqual(derive[2], "/tree/deploy/mise-a-jour/venv-staging.py")
        self.assertEqual(derive[derive.index("--lock") + 1],
                         os.path.join(self.package, "requirements-staging.lock"))
        self.assertIn("--scelle", manifest)
        # Never the index: the four locked options of #5711 go together.
        for option in ("--lock", "--wheelhouse", "--manifeste", "--verificateur"):
            self.assertIn(option, prepare)
        self.assertEqual(prepare[prepare.index("--lock") + 1],
                         os.path.join(package, "requirements-staging.lock"))
        self.assertEqual(activate[activate.index("--precedent") + 1], self.old[:7])
        self.assertEqual(launch[0], os.path.join(
            self.share, "venv-courant", "bin", "python"))
        self.assertEqual(self.live(), self.new[:7])
        self.assertEqual(os.path.realpath(os.path.join(self.work, "paquet-courant")),
                         os.path.realpath(package))

    def test_next_refresh_derives_from_the_last_installed_package(self):
        self.refresh()
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "next")
        later = _git(self.repo, "rev-parse", "HEAD")
        self.steps.clear()
        self.assertEqual(self.refresh(later)["state"], "installed")
        derive = self.steps[0]
        self.assertEqual(derive[derive.index("--lock") + 1], os.path.join(
            os.path.realpath(os.path.join(self.work, "paquet-" + self.new[:7])),
            "requirements-staging.lock"))
        # The base is kept until the next one replaces it; older go.
        self.assertEqual(sorted(os.listdir(self.work)), sorted([
            "paquet-courant", "paquet-" + self.new[:7], "paquet-" + later[:7]]))

    def test_current_venv_is_left_alone(self):
        self.assertEqual(self.refresh(self.old),
                         {"state": "current", "from": self.old[:7]})
        self.assertEqual(self.steps, [])

    def test_backward_move_is_refused(self):
        _git(self.repo, "checkout", "-q", "--orphan", "other")
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "elsewhere")
        other = _git(self.repo, "rev-parse", "HEAD")
        result = self.refresh(other)
        self.assertEqual((result["state"], result["reason"]),
                         ("refused", "not a fast-forward from venv-" + self.old[:7]))
        self.assertEqual(self.steps, [])

    def test_failed_step_stops_before_activation(self):
        self.failing["produire"] = "venv-staging: roue absente du wheelhouse : x"
        result = self.refresh()
        self.assertEqual((result["state"], result["step"]), ("refused", "manifest"))
        self.assertIn("roue absente", result["reason"])
        self.assertEqual(self.names(), ["deriver", "produire"])
        self.assertEqual(self.live(), self.old[:7])
        self.assertFalse(os.path.lexists(os.path.join(self.work, "paquet-courant")))

    def test_dependency_change_takes_the_operator_package_again(self):
        """Relecture N3 : un paquet refait à la main est repris sans geste."""
        self.refresh()
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "deps")
        later = _git(self.repo, "rev-parse", "HEAD")
        self.steps.clear()
        # From the last installed package, the install refuses the new
        # dependency; from the operator package (redone), it passes.
        self.failing["produire"] = ["venv-staging: roue absente du lock : new-dep"]
        self.assertEqual(self.refresh(later)["state"], "installed")
        self.assertEqual(self.names(), ["deriver", "produire", "deriver", "produire",
                                        "preparer", "activer", "launch"])
        first, second = self.steps[0], self.steps[2]
        self.assertEqual(first[first.index("--lock") + 1], os.path.join(
            os.path.realpath(os.path.join(self.work, "paquet-" + self.new[:7])),
            "requirements-staging.lock"))
        self.assertEqual(second[second.index("--lock") + 1],
                         os.path.join(self.package, "requirements-staging.lock"))

    def test_launch_failure_returns_to_the_previous_venv(self):
        self.failing["launch"] = "ModuleNotFoundError: No module named 'ameesh'"
        result = self.refresh()
        self.assertEqual((result["state"], result["step"]), ("rolled back", "launch"))
        self.assertEqual(self.names()[-2:], ["launch", "retour"])
        self.assertEqual(self.live(), self.old[:7])

    def test_unconfigured_and_errors_are_never_raised(self):
        self.assertEqual(staging_executor.refresh_venv({}, self.repo, "/t", self.new),
                         {"state": "unconfigured"})
        with mock.patch.object(staging_executor, "_refresh_venv",
                               side_effect=OSError("boom")):
            result = staging_executor.refresh_venv(self.options, self.repo,
                                                   "/t", self.new)
        self.assertEqual(result["state"], "refused")

    def test_settings_require_absolute_paths(self):
        path = os.path.join(self.root, "staging.json")
        base = ('{"candidates": ["a", "b"], "key": "k", "project": "p", '
                '"role": "r", "repo": "/r", "bascule_env": "/b", "github": "o/r"')
        with open(path, "w") as fh:
            fh.write(base + ', "venv_update": {"venv": "rel", "package": "/p", '
                     '"work": "/w"}}')
        with self.assertRaises(ValueError):
            staging_executor.settings(path)
        with open(path, "w") as fh:
            fh.write(base + ', "venv_update": {"venv": "/v", "package": "/p", '
                     '"work": "/w"}}')
        self.assertEqual(staging_executor.settings(path)["venv_update"]["python"],
                         "/usr/bin/python3")


class InterpreterTest(Hote):
    """#9685 : un Python hôte mis à jour reconstruit le venv du même commit."""

    def test_forced_rebuild_qualifies_the_version_with_the_interpreter(self):
        with mock.patch.object(staging_executor, "_interpreter_digest",
                               return_value=("/usr/bin/python3.12", "a" * 64)):
            result = self.refresh(self.old, force=True)
        version = self.old[:7] + "-" + "a" * 7
        self.assertEqual(result, {"state": "installed", "from": self.old[:7],
                                  "to": version})
        self.assertEqual(self.names(), ["deriver", "produire", "preparer",
                                        "activer", "launch"])
        manifest = self.steps[1]
        self.assertEqual(manifest[manifest.index("--version") + 1], version)
        activate = self.steps[3]
        self.assertEqual(activate[activate.index("--version") + 1], version)
        self.assertEqual(activate[activate.index("--precedent") + 1],
                         self.old[:7])
        self.assertEqual(self.live(), self.old[:7])
        self.assertIn("-" + "a" * 7,
                      os.readlink(os.path.join(self.share,
                                               staging_executor.BASCULE_CURRENT)))

    def test_a_suffixed_live_build_keeps_its_commit_and_raw_precedent(self):
        suffixed = "venv-" + self.old[:7] + "-abcdef0"
        os.mkdir(os.path.join(self.share, suffixed))
        link = os.path.join(self.share, staging_executor.BASCULE_CURRENT)
        os.unlink(link)
        os.symlink(suffixed, link)
        with mock.patch.object(staging_executor.sys, "prefix",
                               str(os.path.join(self.share, suffixed))):
            version = staging_executor.executor_venv(self.options)
        self.assertEqual(version["running"], self.old[:7])
        self.assertEqual(version["live"], self.old[:7])
        self.assertEqual(version["build"], self.old[:7] + "-abcdef0")
        with mock.patch.object(staging_executor, "_interpreter_digest",
                               return_value=("/usr/bin/python3.12", "b" * 64)), \
                mock.patch.object(staging_executor.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=self.old + "\n")
            result = self.refresh(self.old, force=True)
        self.assertEqual(result["to"], self.old[:7] + "-" + "b" * 7)
        activate = self.steps[3]
        self.assertEqual(activate[activate.index("--precedent") + 1],
                         self.old[:7] + "-abcdef0")

    def test_interpreter_drift_only_for_the_live_base_symlink(self):
        root = Path(self.root)
        share = Path(self.share)
        interpreter = root / "python3.12"
        interpreter.write_bytes(b"new interpreter")
        interpreter.chmod(0o755)
        live = share / ("venv-" + self.old[:7])
        (live / "bin").mkdir(parents=True, exist_ok=True)
        python = live / "bin" / "python"
        if os.path.lexists(python):
            python.unlink()
        os.symlink(interpreter, python)
        self.options["venv_update"] = dict(
            venv=str(share / "venv"), package=self.package, work=self.work,
            python=str(interpreter))
        probe = root / "probe.sh"
        probe.write_text("#!/bin/sh\nexit 0\n")
        pin = str(share / staging_executor.BASCULE_CURRENT
                  / "bin" / "python")
        self.options["expected_sha256"] = {
            pin: "0" * 64,
            str(probe): staging_executor._sha256(probe),
        }
        # Le banc vit sous le TMPDIR du harnais (dossier de groupe) : la
        # garde de propriété a ses propres témoins, on l'isole ici.
        with mock.patch.object(staging_executor, "path_problem",
                               return_value=None):
            drift = staging_executor.interpreter_drift(self.options)
            self.assertEqual(drift["paths"], [pin])
            self.assertEqual(drift["sha256"],
                             staging_executor._sha256(interpreter))
            # Un autre épinglage qui diffère n'est pas un simple changement
            # d'interpréteur : le refus ordinaire garde la main.
            with open(probe, "a") as handle:
                handle.write("# modified\n")
            self.assertEqual(
                staging_executor.interpreter_drift(self.options), {})
            # Un lien qui ne vise plus l'interpréteur configuré n'est pas
            # réparé en silence non plus.
            self.options["expected_sha256"] = {pin: "0" * 64}
            os.unlink(python)
            os.symlink(root / "other-python", python)
            self.assertEqual(
                staging_executor.interpreter_drift(self.options), {})


class CompletedPassTest(unittest.TestCase):
    """La passe du #4880 : le venv suit une passe completed, et elle seule."""

    def tick(self, child=None):
        case = fixture.ExecutorTest("test_attested_foreign_run_allows_next_attempt")
        if child:
            # Bound by setUp: patched before it.
            patch = mock.patch.object(fixture.ExecutorTest, "run_child", child)
            patch.start()
            self.addCleanup(patch.stop)
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.foreign, case.attested = [], []
        case.cfg.canon, case.cfg.canon_ref = "", ""
        case.options["venv_update"] = dict(venv="/v", package="/p", work="/w",
                                           python="/usr/bin/python3")
        records = []
        original = case.record

        def record(kind, key, project, data):
            records.append(dict(data))
            return original(kind, key, project, data)
        staging_executor.storage.of.return_value.events.record = record
        refreshed = dict(state="installed", **{"from": "1111111", "to": "aaaaaaa"})
        patches = [mock.patch.object(staging_executor, "refresh_venv",
                                     return_value=refreshed),
                   mock.patch.object(staging_executor, "executor_venv",
                                     return_value=dict(running="1111111",
                                                       live="aaaaaaa"))]
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(patch) for patch in patches]
            result = staging_executor.tick(case.db, case.cfg, case.options)
        return result, records, mocks[0]

    def test_completed_pass_records_the_outcome_after_the_terminal_record(self):
        result, records, refresh = self.tick()
        self.assertEqual(result["state"], "completed")
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[2:], ("tree", "a" * 40))
        terminal, final = records[-2:]
        self.assertEqual((terminal["state"], final["state"]), ("completed", "completed"))
        # Review B2: the terminal record says the refresh is under way.
        self.assertEqual(terminal["venv_refresh"]["state"], "running")
        self.assertIsInstance(terminal["venv_refresh"]["started"], float)
        self.assertEqual(final["venv_refresh"]["state"], "installed")
        self.assertEqual(final["executor_venv"]["live"], "aaaaaaa")
        # The version is carried from the take of the request on.
        self.assertTrue(all("executor_venv" in data for data in records))

    def test_failed_pass_does_not_touch_the_venv(self):
        result, records, refresh = self.tick(
            lambda self, argv, env, *a, **k: (1, False))
        self.assertEqual(result["state"], "failed")
        refresh.assert_not_called()
        self.assertNotIn("venv_refresh", records[-1])


class DriftTickTest(unittest.TestCase):
    """#9685 : la dérive d'interpréteur est réparée avant les empreintes."""

    def test_drift_rebuilds_and_reloads_the_repinned_config(self):
        case = fixture.ExecutorTest(
            "test_attested_foreign_run_allows_next_attempt")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.foreign, case.attested = [], []
        case.cfg.canon, case.cfg.canon_ref = "", ""
        case.options["venv_update"] = dict(
            venv="/v", package="/p", work="/w", python="/usr/bin/python3")
        config = Path(case.options["config_path"])
        initial = {"/v/bin/python": "0" * 64}

        def write(pins):
            data = dict(case.options, expected_sha256=pins,
                        config_path=str(config))
            config.write_text(json.dumps(data))
            config.chmod(0o600)
        write(initial)
        case.options["expected_sha256"] = initial
        records = []
        original = case.record

        def record(kind, key, project, data):
            records.append(dict(data))
            return original(kind, key, project, data)
        staging_executor.storage.of.return_value.events.record = record

        def rebuild(options, drift):
            write({"/v/bin/python": "b" * 64})
            return {"state": "installed", "from": "1111111",
                    "to": "1111111-" + "b" * 7}

        drift = {"build": "1111111", "interpreter": "/usr/bin/python3",
                 "sha256": "b" * 64, "previous": "0" * 64,
                 "paths": ["/v/bin/python"]}
        with mock.patch.object(staging_executor, "interpreter_drift",
                               return_value=drift), \
                mock.patch.object(staging_executor, "rebuild_interpreter",
                                  side_effect=rebuild), \
                mock.patch.object(staging_executor, "refresh_venv",
                                  return_value={"state": "installed"}), \
                mock.patch.object(staging_executor, "executor_venv",
                                  return_value=dict(running="1111111",
                                                    live="1111111")):
            result = staging_executor.tick(case.db, case.cfg, case.options)
        self.assertEqual(result["state"], "completed")
        # `fingerprints` (le mock du banc #4880) a lu la config réépinglée.
        self.assertEqual(
            staging_executor.fingerprints.call_args.args[0]["expected_sha256"],
            {"/v/bin/python": "b" * 64})
        self.assertTrue(any("interpreter_refresh" in data for data in records))

    def test_unreadable_repinned_config_blocks_with_a_named_reason(self):
        case = fixture.ExecutorTest(
            "test_attested_foreign_run_allows_next_attempt")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.foreign, case.attested = [], []
        case.cfg.canon, case.cfg.canon_ref = "", ""
        case.options["venv_update"] = dict(
            venv="/v", package="/p", work="/w", python="/usr/bin/python3")
        config = Path(case.options["config_path"])
        config.write_text(json.dumps(dict(case.options, expected_sha256={
            "/v/bin/python": "0" * 64}, config_path=str(config))))
        config.chmod(0o600)
        drift = {"build": "1111111", "interpreter": "/usr/bin/python3",
                 "sha256": "b" * 64, "previous": "0" * 64,
                 "paths": ["/v/bin/python"]}
        with mock.patch.object(staging_executor, "interpreter_drift",
                               return_value=drift), \
                mock.patch.object(staging_executor, "rebuild_interpreter",
                                  return_value={"state": "installed"}), \
                mock.patch.object(staging_executor, "settings",
                                  side_effect=ValueError("boom")):
            result = staging_executor.tick(case.db, case.cfg, case.options)
        self.assertEqual(result["state"], "blocked")
        self.assertTrue(result["reason"].startswith(
            staging_executor.INTERPRETER_REFUSAL))
        self.assertIn("ValueError", result["reason"])


class AlertTest(unittest.TestCase):
    SHA = "a" * 40
    LATER = "b" * 40

    NOW = 1_800_000_000.0

    def findings(self, data, *, attested=(), descends=None, ident=5,
                 now=None):
        # #9911 : la seule ascendance du banc est SHA → LATER ; un bouchon
        # « tout descend de tout » ferait passer chaque venv pour en avance.
        if descends is None:
            def descends(a, d):
                return (a, d) == (self.SHA, self.LATER)
        return staging_watch.executor_version_findings(
            [("mesh", dict(id=ident, data=dict(dict(
                state="completed", sha=self.SHA, notify="mesh-design"), **data)))],
            now=self.NOW if now is None else now,
            attested=attested, descends=descends)

    def test_refresh_under_way_is_quiet_until_its_bound(self):
        """Relecture B2 : pas de fausse alerte pendant la mise à jour."""
        data = dict(executor_venv=dict(running="1111111", live="1111111"),
                    venv_refresh=dict(state="running", started=self.NOW))
        self.assertEqual(self.findings(data, now=self.NOW + 600), [])
        alert, = self.findings(
            data, now=self.NOW + staging_watch.EXECUTOR_REFRESH_S + 1)
        self.assertIn("never recorded its outcome", alert["detail"])

    def test_executor_on_the_deployed_commit_is_silent(self):
        self.assertEqual(self.findings(dict(executor_venv=dict(
            running="1111111", live="aaaaaaa"))), [])

    def test_executor_older_than_7164_alerts(self):
        alert, = self.findings({})
        self.assertEqual((alert["type"], alert["reason"]),
                         ("staging_executor_stale", "mesh"))
        self.assertIn("not recorded", alert["detail"])
        self.assertEqual(alert["orchestrators"], ["mesh-design"])

    def test_refused_refresh_alerts_with_its_reason(self):
        alert, = self.findings(dict(
            executor_venv=dict(running="1111111", live="1111111"),
            venv_refresh=dict(state="refused", step="manifest",
                              reason="roue absente du wheelhouse")))
        self.assertEqual(alert["executor_venv"], "1111111")
        self.assertIn("refused at manifest: roue absente", alert["detail"])

    def test_later_staging_by_another_path_alerts(self):
        ok = dict(executor_venv=dict(running="1111111", live="aaaaaaa"))
        attested = [dict(id=9, data=dict(sha=self.LATER))]
        alert, = self.findings(ok, attested=attested)
        self.assertEqual(alert["sha"], self.LATER)
        # Its own pass's attestation (older id), or an unproved ancestry: quiet.
        self.assertEqual(self.findings(ok, attested=attested, ident=10), [])
        self.assertEqual(self.findings(ok, attested=attested,
                                       descends=lambda a, d: False), [])

    def test_newest_completed_record_is_read(self):
        rows = [dict(id=3, data=dict(state="failed")),
                dict(id=2, data=dict(state="completed", sha=self.SHA)),
                dict(id=1, data=dict(state="completed", sha="c" * 40))]
        events = mock.Mock()
        events.latest_type.return_value = [dict(object="staging-request:mesh")]
        events.recent_type.return_value = rows
        with mock.patch.object(staging_watch.storage, "of",
                               return_value=mock.Mock(events=events)):
            (key, row), = staging_watch.executor_versions(object())
        self.assertEqual((key, row["id"]), ("mesh", 2))

    def tick(self, version, *, ident=6, host="ameesh-agents-1"):
        return {("mesh", host): dict(id=ident, ts=self.NOW, data=dict(
            key="mesh", host=host, executor_venv=version))}

    def test_install_after_the_last_pass_is_read_from_a_later_tick(self):
        """#7259 : exécutant mis à jour après la dernière passe, sans nouvelle
        passe : aucune alerte."""
        old = dict(host="ameesh-agents-1",
                   executor_venv=dict(running="1111111", live="1111111"),
                   venv_refresh=dict(state="refused", step="manifest"))
        self.assertEqual(staging_watch.executor_version_findings(
            [("mesh", dict(id=5, data=dict(old, state="completed", sha=self.SHA)))],
            now=self.NOW, ticks=self.tick(dict(running="aaaaaaa",
                                               live="aaaaaaa"))), [])
        # A refresh marked under way past its bound is settled by the tick.
        running = dict(old, venv_refresh=dict(state="running", started=0))
        self.assertEqual(staging_watch.executor_version_findings(
            [("mesh", dict(id=5, data=dict(running, state="completed",
                                           sha=self.SHA)))],
            now=self.NOW, ticks=self.tick(dict(running="aaaaaaa"))), [])

    def test_a_stale_tick_names_its_source(self):
        data = dict(host="ameesh-agents-1",
                    executor_venv=dict(running="1111111", live="aaaaaaa"))
        alert, = staging_watch.executor_version_findings(
            [("mesh", dict(id=5, data=dict(data, state="completed", sha=self.SHA)))],
            now=self.NOW, ticks=self.tick(dict(running="2222222",
                                               live="2222222")))
        self.assertEqual(alert["executor_venv"], "2222222")
        self.assertIn("the tick of ameesh-agents-1 at", alert["detail"])

    def test_an_older_or_foreign_tick_is_not_read(self):
        data = dict(host="ameesh-agents-1",
                    executor_venv=dict(running="1111111", live="1111111"))
        rows = [("mesh", dict(id=5, data=dict(data, state="completed",
                                              sha=self.SHA)))]
        for ticks in (self.tick(dict(running="aaaaaaa"), ident=4),
                      self.tick(dict(running="aaaaaaa"), host="ameesh-agents-2"),
                      self.tick({})):
            alert, = staging_watch.executor_version_findings(
                rows, now=self.NOW, ticks=ticks)
            self.assertIn("version read from its last completed pass",
                          alert["detail"])
        # No reading anywhere: "not recorded", and only then.
        alert, = staging_watch.executor_version_findings(
            [("mesh", dict(id=5, data=dict(state="completed", sha=self.SHA,
                                           host="ameesh-agents-1")))],
            now=self.NOW, ticks=self.tick({}))
        self.assertIn("not recorded", alert["detail"])

    def test_newest_tick_per_key_and_host(self):
        events = mock.Mock()
        events.latest_type.return_value = [
            dict(id=3, data=dict(key="mesh", host="h1")),
            dict(id=7, data=dict(key="mesh", host="h1")),
            dict(id=2, data=dict(key="mesh", host="h2")),
            dict(id=9, data="?")]
        with mock.patch.object(staging_watch.storage, "of",
                               return_value=mock.Mock(events=events)):
            ticks = staging_watch.executor_ticks(object())
        self.assertEqual({k: v["id"] for k, v in ticks.items()},
                         {("mesh", "h1"): 7, ("mesh", "h2"): 2})

    def test_alert_type_is_wired(self):
        from ameesh import alert_briefs, exploitation, notify
        self.assertIn("staging_executor_stale", exploitation.ALERT_TYPES)
        self.assertIn("staging_executor_stale", alert_briefs.BRIEFED_TYPES)
        self.assertIn("staging_executor_stale", notify.TYPE_LABELS)


class PinnedCanonTest(unittest.TestCase):
    """Pilote 13/11 01:17 : un canon_ref épinglé ne promet plus de passe."""

    def test_pinned_ref_names_the_pin_and_the_bump(self):
        data = dict(canon_ref="a" * 40, canon_refresh=dict(state="pinned",
                                                           ref="a" * 40))
        alert, = staging_watch.canon_drift_findings(
            [("mesh", data)], head="b" * 40,
            first_ahead=lambda ref, head: 1_800_000_000.0,
            now=1_800_000_000.0 + 2 * 86400)
        self.assertIn("pinned", alert["detail"])
        self.assertIn("operator bump", alert["detail"])
        self.assertNotIn("next completed pass", alert["detail"])


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "production venv proof requires a root-owned interpreter home")
class DeriverTest(unittest.TestCase):
    """La dérivation sur le banc synthétique de #5666, sans réseau."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="7164-deriver-")
        self.addCleanup(tmp.cleanup)
        parent = Path(tmp.name)
        # Reproduce the guest parent: mkdir inherits SGID even with mode 0700.
        parent.chmod(0o2700)
        self.root = parent / "fixture"
        self.root.mkdir(mode=0o700)
        self.assertTrue(self.root.stat().st_mode & 0o2000)
        self.paquet = banc.Paquet(self.root)
        self.assertEqual(0o700, self.root.stat().st_mode & 0o7777)
        self.assertEqual(0o700, self.paquet.sortie.stat().st_mode & 0o7777)
        neuves = self.root / "neuves"
        neuves.mkdir(mode=0o700)
        neuves.chmod(0o700)
        self.nouvelle = banc._roue(
            neuves, "ameesh", "1.1", requires=("tiny-dep>=1.0",),
            scripts=("ameesh", "agent-mail"), module_name="ameesh")
        self.sortie = self.paquet.sortie / "paquet"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.paquet.garde())
        for patch in banc._patches(self.nouvelle):
            stack.enter_context(patch)

    def deriver(self):
        return banc.module._deriver(
            self.paquet.depot, sha=self.paquet.sha, lock_path=self.paquet.lock,
            wheelhouse=self.paquet.wheelhouse, python=self.paquet.python,
            output=self.sortie)

    def test_only_the_ameesh_wheel_changes_and_the_package_produces(self):
        resultat = self.deriver()
        self.assertEqual(resultat["wheel_sha256"], self.nouvelle["sha256"])
        lock = banc.module._lire_lock(self.sortie / "requirements-staging.lock")
        self.assertEqual(lock["records"]["ameesh"]["version"], "1.1")
        self.assertEqual(lock["records"]["ameesh"]["hashes"], (self.nouvelle["sha256"],))
        self.assertEqual(lock["records"]["tiny-dep"]["hashes"], (self.paquet.tiny["sha256"],))
        self.assertEqual(sorted(p.name for p in (self.sortie / "wheelhouse").iterdir()),
                         sorted([self.nouvelle["filename"], self.paquet.setuptools["filename"],
                                 self.paquet.tiny["filename"]]))
        # The derived package passes the production it feeds (real pip, offline).
        document = banc.module._produire(
            self.paquet.depot, sha=self.paquet.sha, tag=None,
            lock_path=self.sortie / "requirements-staging.lock",
            wheelhouse=self.sortie / "wheelhouse", python=self.paquet.python,
            output=self.paquet.sortie / "derive.json", scelle=True,
            travail=self.root / "travail")
        self.assertEqual(document["lock"]["sha256"], resultat["lock_sha256"])

    def test_existing_output_or_incoherent_base_is_refused(self):
        self.sortie.mkdir()
        with self.assertRaises(banc.module.Erreur):
            self.deriver()
        self.sortie.rmdir()
        (self.paquet.wheelhouse / self.paquet.tiny["filename"]).unlink()
        with self.assertRaises(banc.module.Erreur):
            self.deriver()
        self.assertFalse(self.sortie.exists())


if __name__ == "__main__":
    unittest.main()
