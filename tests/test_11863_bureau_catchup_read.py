# SPDX-License-Identifier: AGPL-3.0-only
"""#11863: la lecture de la release active par le rattrapage de bureau-goal.

Depuis son installation, chaque passage de la minuterie #11573 sortait en
code 3 (« release active illisible ») sans dire pourquoi, et l'adaptateur
restait en arrière des tags. La lecture accepte désormais un database.env
lisible par le groupe (il ne porte qu'un chemin), tourne avec le HOME du
service de l'adaptateur, et rend la classe de l'échec sans son message.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy/bureau/rattrapage-bureau-goal.py"
SPEC = importlib.util.spec_from_file_location(
    "rattrapage_bureau_goal_11863", HELPER)
h = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = h
SPEC.loader.exec_module(h)

A = "a" * 40


class DatabaseEnvModeTest(unittest.TestCase):
    def env_file(self, mode):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "database.env"
        path.write_text("AMEESH_CONFIG=/etc/ameesh-vm-adapter/config.json\n")
        path.chmod(mode)
        return path

    def read(self, path):
        account = mock.Mock(pw_uid=os.getuid())
        with mock.patch.object(h.pwd, "getpwnam", return_value=account):
            return h.env_config_path(path)

    def test_group_readable_file_is_accepted(self):
        for mode in (0o600, 0o640, 0o644):
            with self.subTest(mode=oct(mode)):
                self.assertEqual(self.read(self.env_file(mode)),
                                 Path("/etc/ameesh-vm-adapter/config.json"))

    def test_group_or_other_writable_file_is_refused(self):
        for mode in (0o620, 0o602, 0o660):
            with self.subTest(mode=oct(mode)), \
                    self.assertRaisesRegex(h.Refused, "unsafe"):
                self.read(self.env_file(mode))


class QueryTest(unittest.TestCase):
    def test_child_runs_with_the_adapter_service_home(self):
        rows = json.dumps([{"id": 1, "ts": 2, "data": {"sha": A}}]).encode()
        with mock.patch.object(h, "run_child",
                               return_value=(0, rows, b"")) as child:
            self.assertEqual(h.select_release(
                h.query_attestations(Path("/etc/x.json"))).sha, A)
        argv = child.call_args.args[0]
        self.assertEqual(argv[:5], ["/usr/sbin/runuser", "-u",
                                    h.ADAPTER_USER, "--", "/usr/bin/env"])
        self.assertIn("HOME=" + str(h.ADAPTER_HOME), argv)
        self.assertIn("AMEESH_CONFIG=/etc/x.json", argv)

    def test_launched_process_sees_the_adapter_home_whatever_runuser_sets(self):
        # runuser resets HOME to the target's passwd home: run the command it
        # executes after "--" under a foreign HOME, as runuser would, and
        # read what the Python process actually receives.
        with mock.patch.object(h, "run_child",
                               return_value=(0, b"[]", b"")) as child:
            h.query_attestations(Path("/etc/x.json"))
        argv = list(child.call_args.args[0])
        tail = argv[argv.index("--") + 1:]
        py = tail.index(str(h.ADAPTER_BASE / "venv/bin/python"))
        tail[py] = sys.executable
        tail[-1] = ("import json, os; print(json.dumps("
                    "[os.environ.get('HOME'), os.environ.get('AMEESH_CONFIG')]))")
        out = subprocess.run(tail, env={"PATH": "/usr/bin:/bin",
                                        "HOME": "/home/ameesh-vmadapter"},
                             capture_output=True, timeout=60, check=True)
        self.assertEqual(json.loads(out.stdout),
                         [str(h.ADAPTER_HOME), "/etc/x.json"])

    def test_failure_names_the_class_never_the_output(self):
        cases = [
            ((2, b'{"error": "OperationalError"}\n', b"password=s3cret"),
             "OperationalError"),
            ((1, b"password=s3cret host=db", b""), "exit 1"),
            ((2, b'{"error": "bad class; password=s3cret"}', b""), "exit 2"),
            ((124, b"", b""), "timeout"),
        ]
        for result, reason in cases:
            with self.subTest(reason=reason), \
                    mock.patch.object(h, "run_child", return_value=result), \
                    self.assertRaises(h.Refused) as caught:
                h.query_attestations(Path("/etc/x.json"))
            self.assertEqual(str(caught.exception),
                             "active release unreadable: " + reason)
            self.assertNotIn("s3cret", str(caught.exception))

    def test_embedded_script_reports_the_exception_class(self):
        captured = {}

        def fake(argv, **kw):
            captured["script"] = argv[-1]
            return 1, b"", b""

        with mock.patch.object(h, "run_child", side_effect=fake), \
                self.assertRaises(h.Refused):
            h.query_attestations(Path("/etc/x.json"))
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "ameesh"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("")
            (pkg / "db.py").write_text("")
            (pkg / "config.py").write_text(
                "def load():\n"
                "    raise PermissionError('/root/.pgpass: secret detail')\n")
            env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": tmp,
                   "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.run([sys.executable, "-c", captured["script"]],
                                  env=env, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout), {"error": "PermissionError"})
        self.assertNotIn(b"secret", proc.stdout)
        self.assertEqual(h.read_failure(proc.returncode, proc.stdout),
                         "PermissionError")


if __name__ == "__main__":
    unittest.main()
