# SPDX-License-Identifier: AGPL-3.0-only
"""#11347 : l'exécuteur de l'hôte contrôleur, prouvé par le processus lancé.

Le 28/12, le venv du bureau était rattrapé (lien ``venv`` sur la release de
staging) mais l'exécuteur tournait encore l'ancien venv jusqu'à une relance à
la main : une preuve par le lien installé (``venv-path``) aurait dit « à
jour ». Témoins : le registre déclare un runtime pour la classe
``controleur``, prouvé par la ligne de commande du MainPID de son unité ; un
processus lancé depuis l'ancien venv est rendu en retard même quand le lien
pointe sur le nouveau ; le rattrapage du bureau relance l'unité hors tour, en
se détachant dans une unité transitoire quand il est lancé depuis cette
unité même.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from ameesh import component_probes as cp
from ameesh import deployed_components as dc

REPO = Path(__file__).resolve().parents[1]
REAL = dc.load_registry(REPO / "deploy" / "components.json")
INSTALLER = REPO / "deploy" / "bureau" / "installer-bureau-goal.sh"
OLD, NEW = "a" * 12, "b" * 12
UNIT = "ameesh-runner-agent@bureau.service"


def compiled(**overrides):
    base = {"name": "demo", "host_classes": ["controleur"],
            "placement": "staging", "executor": "bureau", "proof": "process",
            "probe": ["/usr/bin/systemctl", "--user", "show",
                      "--property=MainPID", "--value", UNIT],
            "requires": []}
    base.update(overrides)
    return dc.compile_registry(json.dumps(
        {"schema": dc.SCHEMA, "components": [base]})).get("demo")


def fake_proc(directory, pid, argv):
    path = Path(directory) / str(pid)
    path.mkdir(parents=True)
    (path / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")


def argv_from(directory):
    """La lecture de la couche plateforme, sur un /proc de test."""
    def argv_of(pid):
        try:
            data = (Path(directory) / str(pid) / "cmdline").read_bytes()
        except OSError:
            return []
        return [a.decode() for a in data.split(b"\0") if a]
    return argv_of


def main_pid(pid, returncode=0):
    def run(argv, **kwargs):
        run.calls.append((list(argv), kwargs))
        return SimpleNamespace(returncode=returncode,
                               stdout=("%s\n" % pid).encode(), stderr=b"")
    run.calls = []
    return run


class Registre(unittest.TestCase):
    def test_controller_class_declares_a_runtime_proven_by_its_process(self):
        names = {c.name for c in REAL.for_host_class("controleur")}
        self.assertIn("runtime-controleur", names)
        component = REAL.get("runtime-controleur")
        self.assertEqual("process", component.proof)
        self.assertEqual("bureau", component.executor)
        self.assertIn("MainPID", " ".join(component.probe))
        self.assertTrue(component.probe[-1].startswith("ameesh-runner-agent@"))


class SondeProcessus(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proc = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def probe(self, run):
        return cp.probe_component(compiled(), run=run,
                                  argv_of=argv_from(self.proc))

    def test_the_launched_venv_is_the_identity_not_the_installed_link(self):
        # le lien `venv` pointe déjà sur NEW ; le processus a été lancé de OLD
        fake_proc(self.proc, 4242, [
            "/home/u/.local/share/ameesh/venv-%s/bin/python3" % OLD,
            "/home/u/.local/share/ameesh/venv/bin/ameesh", "run",
            "--agents", "bureau"])
        run = main_pid(4242)
        reading = self.probe(run)
        self.assertEqual(OLD, reading.identity)
        argv, kwargs = run.calls[0]
        self.assertEqual(UNIT, argv[-1])
        self.assertFalse(kwargs.get("shell"))
        # systemctl --user a besoin de son dossier d'exécution, rien d'autre
        self.assertEqual({"PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR"},
                         set(kwargs["env"]))
        self.assertEqual(dc.BEHIND, dc.component_state(
            compiled(), observed=reading.output, expected=NEW, versions={}))

    def test_build_suffix_is_dropped_like_a_venv_path(self):
        fake_proc(self.proc, 7, ["/b/venv-%s-1a2b3c4/bin/python3" % NEW, "x"])
        self.assertEqual(NEW, self.probe(main_pid(7)).identity)

    def test_stopped_unit_or_unreadable_process_is_inconclusive(self):
        for run in (main_pid(0), main_pid("abc"), main_pid(4242, returncode=1),
                    main_pid(99999)):
            reading = self.probe(run)
            self.assertIsNone(reading.identity)
            self.assertTrue(reading.reason)

    def test_a_process_launched_through_the_link_proves_nothing(self):
        fake_proc(self.proc, 8, ["/b/venv/bin/python3", "/b/venv/bin/ameesh"])
        reading = self.probe(main_pid(8))
        self.assertIsNone(reading.identity)

    def test_controller_tag_names_the_class_of_a_host_card(self):
        card = SimpleNamespace(staging=None, tags=["controleur"])
        canon = SimpleNamespace(host=lambda name: card)
        self.assertEqual("controleur", cp.host_class_of([canon], "h"))


def _write(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class RelanceHorsTour(unittest.TestCase):
    """Le rattrapage relance l'exécuteur ; depuis son unité, il se détache."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.root = root
        self.base = root / "base"
        (self.base / ("venv-" + NEW) / "bin").mkdir(parents=True)
        os.symlink(self.base / ("venv-" + NEW), self.base / "venv")
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "calls.log"
        self.state = root / "state"
        self.state.mkdir()
        self.proc = root / "proc"
        (self.proc / "self").mkdir(parents=True)
        fake_proc(self.proc, 100, [str(self.base / ("venv-" + OLD) / "bin/python3")])
        fake_proc(self.proc, 200, [str(self.base / ("venv-" + NEW) / "bin/python3")])
        (self.state / "pid").write_text("100")
        (self.state / "active").write_text("active")
        _write(self.bin / "systemctl", r'''#!/bin/bash
echo "systemctl $*" >> "$LOG"
case "$*" in
  *"show -p MainPID --value"*) cat "$STATE/pid" ;;
  *"show -p ActiveState --value"*) cat "$STATE/active" ;;
  *" cat "*) exit 0 ;;
  *" stop "*) echo 0 > "$STATE/pid"; echo inactive > "$STATE/active" ;;
  *" start "*) echo 200 > "$STATE/pid"; echo active > "$STATE/active" ;;
  *"is-active"*) [ "$(cat "$STATE/active")" = active ] ;;
esac
''')
        _write(self.bin / "systemd-run", '#!/bin/bash\necho "systemd-run $*" >> "$LOG"\n')

    def tearDown(self):
        self._tmp.cleanup()

    def relancer(self, cgroup):
        (self.proc / "self" / "cgroup").write_text(cgroup + "\n")
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.root),
               "BASE": str(self.base), "PROC": str(self.proc),
               "LOG": str(self.log), "STATE": str(self.state),
               "RELANCE_ATTENTE": "0"}
        return subprocess.run(["bash", str(INSTALLER), "relancer"], env=env,
                              capture_output=True, text=True, timeout=30)

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def test_outside_the_unit_it_stops_then_starts_and_proves_the_new_venv(self):
        result = self.relancer("0::/user.slice/app.slice/ameesh-bureau-relance-1.service")
        self.assertEqual(0, result.returncode, result.stderr)
        calls = self.calls()
        self.assertLess(calls.index("stop " + UNIT), calls.index("start " + UNIT))
        self.assertNotIn("systemd-run", calls)
        self.assertIn(NEW, result.stdout)

    def test_inside_its_own_unit_it_detaches_and_never_stops_itself(self):
        result = self.relancer("0::/user.slice/app.slice/%s" % UNIT)
        self.assertEqual(0, result.returncode, result.stderr)
        calls = self.calls()
        self.assertIn("systemd-run --user --collect", calls)
        self.assertNotIn("stop " + UNIT, calls)
        self.assertNotIn("start " + UNIT, calls)

    def test_already_on_the_installed_venv_nothing_is_restarted(self):
        (self.state / "pid").write_text("200")
        result = self.relancer("0::/user.slice/app.slice/x.service")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("stop ", self.calls())

    def test_an_inactive_unit_is_not_started(self):
        (self.state / "pid").write_text("0")
        (self.state / "active").write_text("inactive")
        result = self.relancer("0::/user.slice/app.slice/x.service")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("start ", self.calls())

    def test_the_catchup_ends_with_the_restart_step(self):
        text = INSTALLER.read_text()
        body = text[text.index("\ninstaller() {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("relancer", body)



# ---------------------------------------------------------------------------
# Relecture du gel 65bcb2bd6bde : la preuve partagée et son lot de dérive
# ---------------------------------------------------------------------------

from unittest import mock

from ameesh import component_drift as cd
from ameesh import component_report as cr
from ameesh import mechanics
from ameesh import runner as runner_mod

A40, B40, D40 = "a" * 40, "b" * 40, "d" * 40
NOW = 2_000_000_000.0
HOUR = 3600.0


class History(cr.History):
    """A ← B ← D."""
    parents = {B40: A40, D40: B40}

    def resolve(self, prefix):
        hits = [sha for sha in (A40, B40, D40) if sha.startswith(prefix)]
        return hits[0] if len(hits) == 1 else None

    def descends(self, ancestor, descendant):
        cursor = descendant
        while cursor:
            if cursor == ancestor:
                return True
            cursor = self.parents.get(cursor)
        return False

    def blob_fingerprint(self, sha, path):
        return None


RELEASES = (cr.Release(D40, NOW - HOUR, 30, "2.53.0"),
            (cr.Release(B40, NOW - 5 * HOUR, 20, "2.52.0"),
             cr.Release(A40, NOW - 9 * HOUR, 10, "2.51.18")))
BOUNDS = mechanics.DeployedBounds(staging_missed_releases=1,
                                  root_age_seconds=24 * HOUR,
                                  poste_missed_releases=1, bureau_goal_catchup_age_seconds=9600)
VM = cr.HostEntry("vm-1", "agents", "agents", True)


def tick(ident, host, runner, running, *, age=60.0, agents=None):
    return {"id": ident, "ts": NOW - age,
            "data": {"host": host, "runner": runner,
                     "agents": [runner] if agents is None else agents,
                     "running": running}}


class PreuvePartagee(unittest.TestCase):
    """Le rapport lit le venv lancé par l'exécuteur du contrôleur."""

    def observe(self, rows):
        return cr.runner_observations(rows, REAL, {"vm-1": VM}, now=NOW)

    def report(self, rows):
        release, older = RELEASES
        return cr.build(REAL, [VM], self.observe(rows), release, History(),
                        now=NOW, releases=older)

    def pair(self, report, host, component):
        return next(p for p in report.pairs
                    if p.host == host and p.component == component)

    def test_registry_declares_the_runner_tick_evidence(self):
        self.assertEqual("runner-tick", REAL.get("runtime-controleur").evidence)
        self.assertIn("runner-tick", cr.PROCESS_EVIDENCE)

    def test_a_runner_left_on_an_old_venv_is_behind_and_opens_a_drift_lot(self):
        rep = self.report([tick(5, "ctl", "bureau", "venv-" + A40[:12])])
        pair = self.pair(rep, "ctl", "runtime-controleur")
        self.assertEqual(dc.BEHIND, pair.state)
        self.assertTrue(pair.required)
        plans = cd.assess(rep, BOUNDS, open_lots={}, pilot="pilote", agents={})
        plan = next(p for p in plans
                    if (p.host, p.component) == ("ctl", "runtime-controleur"))
        self.assertEqual("create", plan.action)
        self.assertIn("runtime-controleur", plan.title)

    def test_the_restarted_runner_is_up_to_date(self):
        rep = self.report([tick(5, "ctl", "bureau", "venv-" + A40[:12], age=900),
                           tick(9, "ctl", "bureau", "venv-" + D40[:12])])
        self.assertEqual(dc.UP_TO_DATE,
                         self.pair(rep, "ctl", "runtime-controleur").state)

    def test_a_stale_or_unreadable_tick_proves_nothing(self):
        for rows in ([tick(5, "ctl", "bureau", "venv-" + D40[:12],
                           age=cr.RUNNER_VENV_FRESH_S + 1)],
                     [tick(5, "ctl", "bureau", "")]):
            obs = self.observe(rows)[("ctl", "runtime-controleur")]
            self.assertIsNone(obs.identity)
            self.assertTrue(obs.reason)

    def test_every_runner_of_the_host_must_contain_the_release(self):
        rep = self.report([tick(5, "ctl", "bureau", "venv-" + D40[:12]),
                           tick(6, "ctl", "autre", "venv-" + A40[:12])])
        self.assertNotEqual(dc.UP_TO_DATE,
                            self.pair(rep, "ctl", "runtime-controleur").state)

    def test_staging_hosts_get_no_controller_line(self):
        rep = self.report([tick(5, "vm-1", "dev", "venv-" + A40[:12])])
        self.assertFalse([p for p in rep.pairs
                          if p.component == "runtime-controleur"])


class PublicationParLExecuteur(unittest.TestCase):
    """Sur un vrai Runner (relecture du paquet h-20261229-03 : ``self.name``
    n'existe que sur l'agent, le fil des versions mourait sur AttributeError)."""

    def setUp(self):
        from ameesh import config as config_mod
        self._home = tempfile.TemporaryDirectory()
        with mock.patch.dict(os.environ, {"HOME": self._home.name}):
            cfg = config_mod.load(env={})
            self.process = runner_mod.Runner(cfg, None, agents=["bureau"])

    def tearDown(self):
        self._home.cleanup()

    def publish(self, now, **patches):
        with mock.patch.object(runner_mod.migrations, "require_compatible_writer"), \
                mock.patch("ameesh.scoped_db.ScopedDb", **patches), \
                mock.patch.object(runner_mod.venv_guard, "running_venv",
                                  return_value="/b/venv-" + OLD):
            return self.process.runner_venv_once(now=now)

    def test_the_runner_publishes_the_venv_it_was_launched_from(self):
        process = self.process
        with mock.patch("ameesh.events.record") as record:
            sent = self.publish(100.0)
            # inchangé : pas de nouvelle écriture avant le délai de republication
            self.assertIsNone(self.publish(700.0))
            self.assertIsNotNone(self.publish(100.0 + cr.RUNNER_VENV_REPORT_S))
        self.assertEqual({"host": process.host, "runner": process.runner_id,
                          "agents": ["bureau"], "running": "venv-" + OLD}, sent)
        self.assertTrue(process.runner_id)
        self.assertEqual(2, record.call_count)
        args, kwargs = record.call_args
        self.assertEqual(cr.RUNNER_VENV_EVENT, args[1])
        self.assertEqual("runner-venv:%s:%s" % (process.host, process.runner_id),
                         args[2])
        self.assertEqual("venv-" + OLD, kwargs["running"])
        # ce que publie le runner, le rapport le lit
        row = {"id": 1, "ts": NOW, "data": dict(kwargs)}
        obs = cr.runner_observations([row], REAL, {}, now=NOW)
        self.assertEqual(OLD, obs[(process.host, "runtime-controleur")].identity)

    def test_the_versions_thread_survives_a_publication(self):
        # le fil réel : harness_versions_once puis runner_venv_once, sans lever
        with mock.patch("ameesh.events.record"), \
                mock.patch.object(runner_mod.Runner, "harness_versions_once"):
            self.assertIsNotNone(self.publish(1.0))

    def test_a_publication_failure_never_breaks_the_runner(self):
        self.assertIsNone(self.publish(1.0, side_effect=OSError("x")))


class ExecuteurMuet(unittest.TestCase):
    """Relecture du gel a8c3a2d26318 : un exécuteur antérieur qui ne publie
    pas runner.venv (le scénario du 28/12) est en retard, et le lot de dérive
    s'ouvre, assigné à l'exécutant déclaré (le bureau) ; il se clôt seul
    quand l'exécuteur relancé publie la release."""

    def report(self, observations, release=None):
        active, older = RELEASES
        return cr.build(REAL, [VM], observations, release or active, History(),
                        now=NOW, releases=older)

    def silent(self, rows=()):
        adapter = {("ctl", "vm-adapter"): cr.Observation(D40[:12], "tick", NOW)}
        expected = cr.runner_hosts(adapter, REAL)
        self.assertEqual({"ctl"}, expected)
        out = dict(adapter)
        out.update(cr.runner_observations(rows, REAL, {"vm-1": VM}, now=NOW,
                                          expected=expected))
        return out

    def pair(self, report):
        return next(p for p in report.pairs
                    if (p.host, p.component) == ("ctl", "runtime-controleur"))

    def test_a_runner_that_never_published_is_behind_and_gets_a_bureau_lot(self):
        rep = self.report(self.silent())
        pair = self.pair(rep)
        self.assertEqual(dc.BEHIND, pair.state)
        self.assertIn("aucun relevé", pair.detail)
        plans = cd.assess(rep, BOUNDS, open_lots={}, pilot="pilote",
                          agents={"bureau": "interne"})
        plan = next(p for p in plans
                    if (p.host, p.component) == ("ctl", "runtime-controleur"))
        self.assertEqual("create", plan.action)
        self.assertEqual("bureau", plan.assignee)

    def test_a_runner_that_stopped_publishing_misses_the_later_releases(self):
        rows = [tick(5, "ctl", "bureau", "venv-" + B40[:12], age=4 * HOUR)]
        pair = self.pair(self.report(self.silent(rows)))
        self.assertEqual(dc.BEHIND, pair.state)
        # muet depuis 4 h : seule D (activée il y a 1 h) manque
        self.assertAlmostEqual(HOUR, pair.age_s, delta=1)

    def test_a_fresh_release_leaves_time_to_publish(self):
        fresh = cr.Release(D40, NOW - 600, 30, "2.53.0")
        pair = self.pair(self.report(self.silent(), release=fresh))
        self.assertEqual(dc.INCONCLUSIVE, pair.state)

    def test_the_lot_closes_once_the_restarted_runner_publishes(self):
        rep = self.report(self.silent([tick(9, "ctl", "bureau", "venv-" + D40[:12])]))
        source = cd.source_for("ctl", "runtime-controleur")
        plans = cd.assess(rep, BOUNDS, open_lots={source: {"id": 7, "state": "build"}},
                          pilot="pilote", agents={"bureau": "interne"})
        plan = next(p for p in plans
                    if (p.host, p.component) == ("ctl", "runtime-controleur"))
        self.assertEqual("close", plan.action)


class RelanceChangeLePid(ExecuteurMuet):
    """Relecture du gel 97c9e568af7b : ``runner`` vaut ``hôte:PID`` et change
    à chaque relance. L'ancienne instance, périmée au-delà de la fenêtre de
    fraîcheur, n'est pas un exécuteur muet quand la nouvelle publie ; seul un
    exécuteur que rien ne remplace reste attendu."""

    OLD = cr.RUNNER_VENV_FRESH_S + 2 * HOUR

    def test_a_restart_with_a_new_pid_is_up_to_date_past_the_window(self):
        rows = [tick(5, "ctl", "ctl:1111", "venv-" + B40[:12], age=self.OLD,
                     agents=["bureau"]),
                tick(9, "ctl", "ctl:2222", "venv-" + D40[:12], agents=["bureau"])]
        obs = self.silent(rows)[("ctl", "runtime-controleur")]
        self.assertIsNone(obs.silent_since)
        self.assertEqual(D40[:12], obs.identity)
        rep = self.report(self.silent(rows))
        self.assertEqual(dc.UP_TO_DATE, self.pair(rep).state)
        source = cd.source_for("ctl", "runtime-controleur")
        plans = cd.assess(rep, BOUNDS, open_lots={source: {"id": 7, "state": "build"}},
                          pilot="pilote", agents={"bureau": "interne"})
        plan = next(p for p in plans
                    if (p.host, p.component) == ("ctl", "runtime-controleur"))
        self.assertEqual("close", plan.action)
        # sans lot ouvert, aucun lot de dérive n'est recréé
        plans = cd.assess(rep, BOUNDS, open_lots={}, pilot="pilote",
                          agents={"bureau": "interne"})
        self.assertFalse([p for p in plans
                          if (p.host, p.component) == ("ctl", "runtime-controleur")
                          and p.action == "create"])

    def test_a_restart_serving_more_agents_replaces_the_stopped_instance(self):
        rows = [tick(5, "ctl", "ctl:1111", "venv-" + B40[:12], age=self.OLD,
                     agents=["bureau"]),
                tick(9, "ctl", "ctl:2222", "venv-" + D40[:12],
                     agents=["bureau", "goal"])]
        self.assertEqual(dc.UP_TO_DATE,
                         self.pair(self.report(self.silent(rows))).state)

    def test_a_stopped_runner_nobody_replaces_stays_silent(self):
        rows = [tick(5, "ctl", "ctl:1111", "venv-" + B40[:12], age=4 * HOUR,
                     agents=["goal"]),
                tick(9, "ctl", "ctl:2222", "venv-" + D40[:12], agents=["bureau"])]
        pair = self.pair(self.report(self.silent(rows)))
        self.assertEqual(dc.BEHIND, pair.state)

    def test_a_fresh_runner_started_before_the_last_stale_tick_replaces_nothing(self):
        rows = [tick(4, "ctl", "ctl:2222", "venv-" + D40[:12], age=6 * HOUR,
                     agents=[]),
                tick(5, "ctl", "ctl:1111", "venv-" + B40[:12], age=4 * HOUR,
                     agents=["bureau"]),
                tick(9, "ctl", "ctl:2222", "venv-" + D40[:12], agents=[])]
        self.assertEqual(dc.BEHIND,
                         self.pair(self.report(self.silent(rows))).state)

    def test_two_live_pids_with_the_same_agents_are_both_proven(self):
        # gel 14c5572fe78c : l'instance restée sur l'ancien venv publie avant
        # la nouvelle ; les deux tournent, la ligne n'est pas à jour
        rows = [tick(5, "ctl", "ctl:1111", "venv-" + B40[:12], age=600,
                     agents=["bureau"]),
                tick(9, "ctl", "ctl:2222", "venv-" + D40[:12], agents=["bureau"])]
        obs = self.silent(rows)[("ctl", "runtime-controleur")]
        self.assertIn(B40[:12], (obs.identity,) + obs.also)
        rep = self.report(self.silent(rows))
        self.assertNotEqual(dc.UP_TO_DATE, self.pair(rep).state)
        source = cd.source_for("ctl", "runtime-controleur")
        plans = cd.assess(rep, BOUNDS, open_lots={source: {"id": 7, "state": "build"}},
                          pilot="pilote", agents={"bureau": "interne"})
        self.assertFalse([p for p in plans
                          if (p.host, p.component) == ("ctl", "runtime-controleur")
                          and p.action == "close"])


if __name__ == "__main__":
    unittest.main()
