# SPDX-License-Identifier: AGPL-3.0-only
"""#10436 : sondes de version des composants et lecture statique des helpers.

Les témoins portent sur le contrat de V2 (étude #10426, axe 5) : argv fixes
et sans shell, sonde en échec = non-concluant, empreinte sans tag de release =
non-concluant, helper root jamais exécuté, aucun transport root ni accès au
mesh. Aucun geste d'hôte, aucune porte : observation seule.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from ameesh import component_probes as cp
from ameesh import deployed_components as dc

REPO = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO / "deploy" / "components.json"
CATCHUP_SOURCE = REPO / "deploy" / "vm-adapter" / "remote" / "adapter-catchup.py"
REINSTALL_SOURCE = REPO / "deploy" / "vm-adapter" / "remote" / "adapter-reinstall.py"

A, B, C = (letter * 40 for letter in "abc")
EXPIRY = datetime(2027, 2, 1, tzinfo=timezone.utc)


def component(**overrides):
    base = {"name": "demo", "host_classes": ["agents"],
            "placement": "staging", "executor": "staging",
            "proof": "venv-path", "probe": ["/bin/true"], "requires": []}
    base.update(overrides)
    return base


def registry(*components):
    return dc.compile_registry(json.dumps(
        {"schema": dc.SCHEMA, "components": list(components)}))


def compiled(**overrides):
    return registry(component(**overrides)).get(overrides.get("name", "demo"))


class GitRepo:
    """Un petit dépôt Git de test, avec ses propres tags de release."""

    def __init__(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "test")
        self.git("checkout", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.path), *args],
                              check=True, capture_output=True, text=True)

    def commit(self, relative, content, tag=None, *, annotated=False):
        target = self.path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", tag or "commit")
        if tag:
            if annotated:
                self.git("tag", "-a", tag, "-m", tag)
            else:
                self.git("tag", tag)

    def close(self):
        self._temporary.cleanup()


def helper_file(directory, name, content, *, mode=0o644):
    path = Path(directory) / name
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return str(path)


def helper_text(marker=None):
    body = ["#!/usr/bin/python3 -I", "# helper de test"]
    if marker is not None:
        body += ["from pathlib import Path",
                 "Path(%r).write_text('executed')" % str(marker)]
    body += ["EXPIRES = dt.datetime(2027, 2, 1, tzinfo=dt.timezone.utc)", ""]
    return "\n".join(body)


def fake_result(stdout=b"", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")


def git_only(seen):
    """Un runner réel pour git ; toute autre commande est un défaut."""
    def run(argv, **kwargs):
        seen.append(list(argv))
        if argv[0] != "git":
            raise AssertionError("unexpected command: %r" % (argv,))
        return subprocess.run(argv, **kwargs)
    return run


class ProbeRunTest(unittest.TestCase):
    def test_fixed_argv_runs_without_a_shell(self):
        calls = []

        def run(argv, **kwargs):
            calls.append((list(argv), dict(kwargs)))
            return fake_result(("/opt/x/venv-" + A[:12] + "\n").encode())

        reading = cp.run_probe(
            compiled(probe=["/usr/bin/readlink", "/opt/x"]), run=run)
        self.assertEqual(A[:12], reading.identity)
        self.assertTrue(reading.conclusive)
        argv, kwargs = calls[0]
        self.assertEqual(["/usr/bin/readlink", "/opt/x"], argv)
        self.assertIs(False, kwargs["shell"])
        self.assertIs(subprocess.DEVNULL, kwargs["stdin"])
        self.assertEqual(cp.PROBE_TIMEOUT_S, kwargs["timeout"])
        self.assertEqual("/", kwargs["cwd"])
        self.assertEqual(cp.PROBE_ENV, kwargs["env"])

    def test_failed_probe_is_never_conclusive(self):
        cases = {
            "exit": lambda *a, **k: fake_result(returncode=1),
            "timeout": lambda *a, **k: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(cmd="x", timeout=1)),
            "oserror": lambda *a, **k: (_ for _ in ()).throw(OSError("x")),
            "empty": lambda *a, **k: fake_result(b""),
            "unreadable": lambda *a, **k: fake_result(b"n/a\n"),
            "non-utf8": lambda *a, **k: fake_result(b"\xff\xfe"),
            "too-long": lambda *a, **k: fake_result(
                b"x" * (cp.MAX_PROBE_OUTPUT + 1)),
            "no-output": lambda *a, **k: SimpleNamespace(
                returncode=0, stdout=None, stderr=b""),
        }
        for label, run in cases.items():
            with self.subTest(label):
                reading = cp.run_probe(
                    compiled(probe=["/usr/bin/readlink", "/opt/x"]), run=run)
                self.assertFalse(reading.conclusive)
                self.assertIsNone(reading.identity)
                self.assertTrue(reading.reason)

    def test_component_without_probe_is_inconclusive(self):
        reading = cp.run_probe(compiled(probe=None))
        self.assertFalse(reading.conclusive)
        self.assertIn("sonde absente", reading.reason)

    def test_version_proof_compares_the_reported_value(self):
        reading = cp.run_probe(
            compiled(proof="version", probe=["/usr/bin/ameesh", "--version"]),
            run=lambda *a, **k: fake_result(b"ameesh 2.27.1\n"))
        self.assertEqual("2.27.1", reading.identity)


class HelperReadingTest(unittest.TestCase):
    def test_real_helpers_are_read_without_being_executed(self):
        for source, expires in ((REINSTALL_SOURCE, EXPIRY),
                                (CATCHUP_SOURCE, None)):
            with self.subTest(source=source.name):
                reading = cp.read_helper(str(source))
                self.assertTrue(reading.readable)
                self.assertEqual(expires, reading.expires_at)
                self.assertEqual(
                    hashlib.sha256(source.read_bytes()).hexdigest(),
                    reading.fingerprint)

    def test_expires_constant_is_read_statically(self):
        self.assertEqual(
            EXPIRY, cp.parse_expires("EXPIRES = dt.datetime(2027, 2, 1, "
                                     "tzinfo=dt.timezone.utc)\n"))
        self.assertEqual(
            EXPIRY, cp.parse_expires("from datetime import datetime, timezone\n"
                                     "EXPIRES = datetime(2027, 2, 1, "
                                     "tzinfo=timezone.utc)\n"))
        # Une échéance naïve est lue en UTC, jamais en heure locale.
        self.assertEqual(
            EXPIRY, cp.parse_expires("EXPIRES = datetime(2027, 2, 1)\n"))
        self.assertIsNone(cp.parse_expires("VALUE = 1\n"))

    def test_unreadable_or_ambiguous_expires_is_inconclusive(self):
        for text in ("EXPIRES = object()\n",
                     "EXPIRES = dt.datetime(2027, 13, 1)\n",
                     "EXPIRES = dt.datetime(2027, 2, 1)\n"
                     "EXPIRES = dt.datetime(2027, 3, 1)\n",
                     "EXPIRES = dt.datetime(2027, 2, 1, fold=1)\n",
                     "def (:\n"):
            with self.subTest(text=text):
                with tempfile.TemporaryDirectory() as directory:
                    path = helper_file(directory, "helper", text)
                    reading = cp.read_helper(path)
                    self.assertIsNotNone(reading.fingerprint)
                    self.assertFalse(reading.readable)
                    self.assertTrue(reading.reason)

    def test_helper_reader_refuses_relative_and_symlink_paths(self):
        relative = cp.read_helper("deploy/vm-adapter/remote/adapter-catchup.py")
        self.assertFalse(relative.readable)
        self.assertIn("absolu", relative.reason)
        with tempfile.TemporaryDirectory() as directory:
            target = helper_file(directory, "helper", helper_text())
            link = Path(directory) / "link"
            link.symlink_to(target)
            reading = cp.read_helper(str(link))
            self.assertIsNone(reading.fingerprint)
            self.assertIn("illisible", reading.reason)

    def test_helper_text_is_never_decoded_as_code(self):
        marker = Path(tempfile.gettempdir()) / ("10436-marker-%s" % os.getpid())
        if marker.exists():
            marker.unlink()
        with tempfile.TemporaryDirectory() as directory:
            path = helper_file(directory, "helper", helper_text(marker),
                               mode=0o755)
            reading = cp.read_helper(path)
            self.assertEqual(EXPIRY, reading.expires_at)
            self.assertFalse(marker.exists())
        if marker.exists():
            marker.unlink()


class ReleaseTagTest(unittest.TestCase):
    def setUp(self):
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)

    def test_first_release_tag_carrying_the_content_wins(self):
        first, second = helper_text(), helper_text().replace("test", "autre")
        self.repo.commit("deploy/helper.py", first, "v1.0.0")
        self.repo.commit("deploy/helper.py", second, "v1.1.0")
        # Le contenu initial revient dans une release ultérieure : c'est
        # toujours la première qui le porte qui nomme l'empreinte.
        self.repo.commit("deploy/helper.py", first, "v2.0.0")
        found = cp.release_fingerprints(self.repo.path, "deploy/helper.py")
        self.assertEqual("v1.0.0", found[hashlib.sha256(
            first.encode()).hexdigest()])
        self.assertEqual("v1.1.0", found[hashlib.sha256(
            second.encode()).hexdigest()])

    def test_annotated_tags_are_peeled(self):
        content = helper_text()
        self.repo.commit("deploy/helper.py", content, "v3.0.0",
                         annotated=True)
        found = cp.release_fingerprints(self.repo.path, "deploy/helper.py")
        self.assertEqual("v3.0.0", found[hashlib.sha256(
            content.encode()).hexdigest()])

    def test_missing_source_or_repository_is_empty(self):
        self.repo.commit("deploy/helper.py", helper_text(), "v1.0.0")
        self.assertEqual(
            {}, cp.release_fingerprints(self.repo.path, "deploy/absent.py"))
        self.assertEqual(
            {}, cp.release_fingerprints("/nonexistent/repo", "deploy/helper.py"))

    def test_a_directory_is_not_file_content(self):
        self.repo.commit("deploy/helper.py", helper_text(), "v1.0.0")
        self.assertEqual(
            {}, cp.release_fingerprints(self.repo.path, "deploy"))


class FingerprintProbeTest(unittest.TestCase):
    def setUp(self):
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.content = helper_text()
        self.repo.commit("deploy/helper.py", self.content, "v1.0.0")
        self.digest = hashlib.sha256(self.content.encode()).hexdigest()
        self.installed = helper_file(self.temporary.name, "ameesh-helper",
                                     self.content)

    def root_component(self, **overrides):
        base = component(name="adapter-catchup", placement="root",
                         executor="bureau", proof="fingerprint",
                         probe=["/usr/bin/sha256sum", self.installed],
                         source="deploy/helper.py")
        base.update(overrides)
        return registry(base).get(base["name"])

    def test_root_helper_is_read_statically_and_named_by_its_tag(self):
        reading = cp.probe_component(self.root_component(),
                                     repo=str(self.repo.path))
        self.assertTrue(reading.conclusive)
        self.assertEqual("v1.0.0", reading.identity)
        self.assertEqual(self.digest, reading.fingerprint)
        self.assertEqual(EXPIRY, reading.expires_at)
        # Le probe déclaré (sha256sum) n'est pas lancé : la lecture suffit.
        self.assertEqual(self.content, Path(self.installed).read_text())

    def test_fingerprint_without_a_release_tag_is_inconclusive(self):
        unknown = helper_file(self.temporary.name, "unknown", "VALUE = 1\n")
        reading = cp.probe_component(
            self.root_component(
                probe=["/usr/bin/sha256sum", unknown]),
            repo=str(self.repo.path))
        self.assertFalse(reading.conclusive)
        self.assertIn("sans tag", reading.reason)

    def test_malformed_helper_text_is_inconclusive(self):
        bad = "EXPIRES = dt.datetime(2027, 13, 1)\n"
        self.repo.commit("deploy/bad.py", bad, "v2.0.0")
        installed = helper_file(self.temporary.name, "bad-helper", bad)
        reading = cp.probe_component(
            self.root_component(
                source="deploy/bad.py",
                probe=["/usr/bin/sha256sum", installed]),
            repo=str(self.repo.path))
        self.assertFalse(reading.conclusive)
        self.assertIn("EXPIRES", reading.reason)

    def test_missing_source_or_repository_is_inconclusive(self):
        reading = cp.probe_component(
            self.root_component(source=None), repo=str(self.repo.path))
        self.assertIn("source absente", reading.reason)
        reading = cp.probe_component(self.root_component(), repo=None)
        self.assertIn("dépôt absent", reading.reason)

    def test_helper_without_a_path_is_inconclusive(self):
        reading = cp.probe_component(
            self.root_component(probe=["/usr/local/sbin/ameesh-vm-adapter-"
                                       "catchup", "--version"]),
            repo=str(self.repo.path))
        self.assertFalse(reading.conclusive)
        self.assertIn("chemin du helper", reading.reason)


class HelperNeverExecutedTest(unittest.TestCase):
    def test_helper_probe_never_runs_the_helper(self):
        marker = Path(tempfile.gettempdir()) / ("10436-exec-%s" % os.getpid())
        if marker.exists():
            marker.unlink()
        repo = GitRepo()
        self.addCleanup(repo.close)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        content = helper_text(marker)
        repo.commit("deploy/helper.py", content, "v1.0.0")
        installed = helper_file(temporary.name, "ameesh-helper", content,
                                mode=0o755)
        item = registry(component(
            name="adapter-catchup", placement="root", executor="bureau",
            proof="fingerprint", probe=["/usr/bin/sha256sum", installed],
            source="deploy/helper.py")).get("adapter-catchup")
        seen = []
        reading = cp.probe_component(item, repo=str(repo.path),
                                     run=git_only(seen))
        self.assertEqual("v1.0.0", reading.identity)
        self.assertFalse(marker.exists(), "the helper was executed")
        self.assertTrue(seen)
        for argv in seen:
            self.assertEqual("git", argv[0])
            self.assertNotIn(installed, argv)
            self.assertNotIn("sudo", argv)
            self.assertNotIn("ssh", argv)
        self.assertFalse(marker.exists())


class DoctorLinesTest(unittest.TestCase):
    def setUp(self):
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.content = helper_text()
        self.repo.commit("deploy/helper.py", self.content, "v1.0.0")
        self.installed = helper_file(self.temporary.name, "ameesh-helper",
                                     self.content)
        self.registry = registry(
            component(name="adapter-catchup", placement="root",
                      executor="bureau", proof="fingerprint",
                      probe=["/usr/bin/sha256sum", self.installed],
                      source="deploy/helper.py"),
            component(name="runtime", probe=["/usr/bin/readlink", "/venv"]))
        self.seen = []

        def run(argv, **kwargs):
            self.seen.append(list(argv))
            if argv[0] == "git":
                return subprocess.run(argv, **kwargs)
            if argv[:1] == ["/usr/bin/readlink"]:
                return fake_result(("venv-" + A[:12] + "\n").encode())
            raise AssertionError("unexpected command: %r" % (argv,))

        self.run = run

    def canons(self, kind="agents", tags=None):
        host = SimpleNamespace(staging=(SimpleNamespace(kind=kind)
                                        if kind else None),
                               tags=tags or [])
        return [SimpleNamespace(host=lambda name: host)]

    def test_lines_report_every_component_of_the_host_class(self):
        lines = cp.component_lines(
            self.registry, "agents", repo=str(self.repo.path),
            run=self.run, now=datetime(2026, 12, 13, tzinfo=timezone.utc))
        self.assertEqual(2, len(lines))
        self.assertIn("adapter-catchup = v1.0.0", lines[0])
        self.assertIn("échéance 2027-02-01", lines[0])
        self.assertIn("empreinte %s" % hashlib.sha256(
            self.content.encode()).hexdigest()[:12], lines[0])
        self.assertEqual("runtime = " + A[:12], lines[1])

    def test_doctor_lines_use_the_canon_host_kind(self):
        lines = cp.doctor_lines(
            SimpleNamespace(host="h1"), canons=self.canons("workstation"),
            registry=self.registry, repo=str(self.repo.path), run=self.run)
        self.assertEqual([], lines)  # aucune classe "poste" dans ce registre

    def test_unknown_host_class_is_said(self):
        self.assertEqual(
            ["non-concluant (classe d'hôte inconnue)"],
            cp.doctor_lines(SimpleNamespace(host="h1"), canons=[],
                            registry=self.registry))

    def test_host_class_falls_back_to_a_host_tag(self):
        self.assertEqual("agents", cp.host_class_of(
            self.canons(kind=None, tags=["agents"]), "h1"))
        self.assertEqual("poste", cp.host_class_of(
            self.canons(kind="workstation"), "h1"))
        self.assertIsNone(cp.host_class_of(self.canons(kind="inconnu"), "h1"))

    def test_helper_is_not_executed_by_the_doctor_either(self):
        cp.component_lines(self.registry, "agents", repo=str(self.repo.path),
                           run=self.run)
        for argv in self.seen:
            self.assertNotIn(self.installed, argv)


class ExpiryLineTest(unittest.TestCase):
    def reading(self):
        return cp.ProbeReading("adapter-reinstall", "fingerprint",
                               identity="v1.0.0", fingerprint=A,
                               expires_at=EXPIRY)

    def test_due_soon_and_expired_are_visible(self):
        early = cp.format_reading(
            self.reading(), now=EXPIRY - timedelta(days=2))
        self.assertNotIn("proche", early)
        self.assertNotIn("dépassée", early)
        soon = cp.format_reading(
            self.reading(), now=EXPIRY - timedelta(hours=1))
        self.assertIn("proche", soon)
        late = cp.format_reading(
            self.reading(), now=EXPIRY + timedelta(hours=1))
        self.assertIn("dépassée", late)


class RegistryDataSourceTest(unittest.TestCase):
    def test_declared_helpers_have_a_repository_source(self):
        registry = dc.load_registry(REGISTRY_PATH)
        expected = {"adapter-catchup":
                    "deploy/vm-adapter/remote/adapter-catchup.py",
                    "adapter-reinstall":
                    "deploy/vm-adapter/remote/adapter-reinstall.py"}
        for name, source in expected.items():
            with self.subTest(name=name):
                item = registry.get(name)
                self.assertEqual("fingerprint", item.proof)
                self.assertEqual(source, item.source)
                self.assertTrue((REPO / source).is_file())

    def test_source_is_validated(self):
        for bad in ("/absolute", "../up", "a/../b", "a//b", "a:b", "",
                    "a/./b", 12):
            with self.subTest(bad=bad):
                with self.assertRaises(dc.RegistryError):
                    registry(component(proof="fingerprint", source=bad))
        item = registry(component(proof="fingerprint",
                                  source="deploy/helper.py")).get("demo")
        self.assertEqual("deploy/helper.py", item.source)
        self.assertIsNone(registry(component()).get("demo").source)

    def test_component_probes_has_no_root_or_mesh_transport(self):
        source = Path(cp.__file__).read_text(encoding="utf-8")
        for marker in ("from . import db", "from .db", "psycopg",
                       "shell=True", "/environ", "\"environ\"", "sudo ",
                       "ssh "):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, source)
        # #11347 : la preuve `process` ne lit de /proc que la ligne de
        # commande du MainPID, jamais son environnement ni sa mémoire
        self.assertEqual({"cmdline"}, set(re.findall(
            r'os\.path\.join\(str\(proc_root\), str\(int\(pid\)\), "(\w+)"\)',
            source)))
        self.assertEqual(1, source.count("os.path.join(str(proc_root)"))


if __name__ == "__main__":
    unittest.main()
