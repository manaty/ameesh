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


if __name__ == "__main__":
    unittest.main()
