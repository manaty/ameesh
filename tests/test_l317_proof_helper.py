# SPDX-License-Identifier: AGPL-3.0-only
"""Proof provenance is isolated from caller-supplied evidence and worker code."""
import json
import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests import support
from ameesh.modules import it
from ameesh.modules.it import proof_service
from ameesh.modules.it.execution import execute


class ProofHelperTest(unittest.TestCase):
    def payload(self, **changes):
        return dict(project="acme", lot=1, artifact="/artifact", runner=None,
                    arguments=[], timeout=60, **changes)

    def test_caller_cannot_supply_evidence_fields(self):
        for fields in ({"output": "invented"}, {"exit_code": 0}, {"command": ["true"]},
                       {"sha256": "a" * 64}, {"binding_id": 1}):
            with self.subTest(fields=fields), mock.patch.object(it, "prove") as prove:
                with self.assertRaisesRegex(ValueError, "execution inputs only"):
                    proof_service.produce(mock.Mock(), dict(self.payload(), **fields),
                                          invoker="uid:1000", execution_user="worker")
                prove.assert_not_called()

    def test_unapproved_runner_cannot_turn_true_into_execution_evidence(self):
        with mock.patch.object(it, "prove") as prove:
            with self.assertRaisesRegex(ValueError, "not approved"):
                proof_service.produce(mock.Mock(), dict(self.payload(), runner="/bin/true"),
                                      invoker="uid:1000", execution_user="worker",
                                      allowed_runners=["/usr/bin/python3"])
        prove.assert_not_called()

    def test_project_is_checked_and_observed_execution_supplies_evidence(self):
        with mock.patch.object(it, "item", return_value={"app": "other"}), \
                mock.patch.object(it, "prove") as prove:
            with self.assertRaisesRegex(ValueError, "does not own"):
                proof_service.produce(mock.Mock(), self.payload(), invoker="uid:1000", execution_user="worker")
            prove.assert_not_called()
        db = mock.Mock()
        db.query.return_value = []          # no QA policy installed: the legacy proof stays allowed
        with mock.patch.object(it, "item", return_value={"app": "acme"}), \
                mock.patch.object(it, "prove", return_value={"id": 17}) as prove:
            result = proof_service.produce(db, self.payload(), invoker="uid:1000", execution_user="worker")
        self.assertEqual(result, {"id": 17})
        prove.assert_called_once_with(mock.ANY, 1, "/artifact", actor="uid:1000", runner=None,
                                      arguments=[], timeout=60., execution_user="worker", snapshot_root=None,
                                      snapshot_limits=None, identity=None, invoker="uid:1000")

    def test_cli_uses_fixed_privileged_entry_without_evidence_or_config_arguments(self):
        process = mock.Mock(returncode=0, stdout=json.dumps({"milestone": {"id": 17}}))
        with mock.patch.object(proof_service.subprocess, "run", return_value=process) as run:
            self.assertEqual(proof_service.request("acme", 1, "/artifact"), {"id": 17})
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["sudo", "-n", proof_service.HELPER])
        self.assertEqual(set(json.loads(kwargs["input"])), set(self.payload()))
        self.assertNotIn("env", kwargs)

    def test_worker_has_no_parent_environment_credentials_or_groups(self):
        account = mock.Mock(pw_uid=65534, pw_gid=65534, pw_dir="/nonexistent")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        artifact = Path(folder.name, "artifact")
        artifact.write_text("artifact")
        process = mock.MagicMock()
        process.__enter__.return_value = process
        process.wait.return_value = 0
        process.stdout.read.side_effect = [b"smoke", b""]
        with mock.patch("pwd.getpwnam", return_value=account), \
                mock.patch("os.geteuid", return_value=0), \
                mock.patch("subprocess.Popen", return_value=process) as popen, \
                mock.patch.object(proof_service, "private_path", return_value=folder.name), \
                mock.patch("os.seteuid"), mock.patch("os.setegid"), mock.patch("os.setgroups"), \
                mock.patch("ameesh.modules.it.snapshot_limits.store_lock", side_effect=lambda root, deadline: contextlib.nullcontext()), \
                mock.patch("ameesh.modules.it.snapshot_limits.copy_timer", side_effect=lambda deadline: contextlib.nullcontext()), \
                mock.patch("ameesh.modules.it.execution.time.monotonic", return_value=1000.0):
            # Deterministic copy deadline and clock: no real SIGALRM or wall-clock
            # timeout can turn this mocked call red on a loaded runner.
            execute(artifact, execution_user="worker", snapshot_root=folder.name)
        _, options = popen.call_args
        self.assertEqual(options["user"], 65534)
        self.assertEqual(options["group"], 65534)
        self.assertEqual(options["extra_groups"], [])
        self.assertEqual(set(options["env"]), {"PATH", "HOME", "LANG"})
        self.assertEqual(options["cwd"], "/")

    def test_real_worker_drops_root_and_cannot_see_credential_environment(self):
        import subprocess
        import sys
        import shutil
        import pwd
        if sys.platform != "linux" or not shutil.which("sudo"):
            self.skipTest("requires Linux with a noninteractive sudo test runner")
        if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode:
            self.skipTest("test runner has no noninteractive root access")
        account = pwd.getpwnam("nobody")
        # #11367 : un TMPDIR privé de runner (0700) empêche `nobody` de
        # traverser le dossier du worker ; on prend une base publique
        # (/tmp ou /var/tmp) quand elle existe, sinon le TMPDIR courant.
        bases = [d for d in ("/tmp", "/var/tmp")
                 if Path(d).is_dir() and Path(d).stat().st_mode & 0o001]
        base = bases[0] if bases else tempfile.gettempdir()
        with tempfile.TemporaryDirectory(dir=base) as folder:
            Path(folder).chmod(0o755)
            if any(parent.stat().st_mode & 0o001 == 0 for parent in Path(folder).parents):
                self.skipTest("worker cannot traverse this runner's temporary directory "
                              "(declared intended skip: no publicly traversable base)")
            artifact = Path(folder, "artifact.py")
            artifact.write_text("import os\nprint(os.geteuid(), os.environ.get('PGPASSWORD', 'absent'), os.access(__file__, os.W_OK))\n")
            artifact.chmod(0o644)
            code = """
import sys, os, json, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from ameesh.modules.it.execution import execute
os.environ['PGPASSWORD'] = 'service-secret'
with tempfile.TemporaryDirectory(dir='/var/lib') as root:
    os.chmod(root, 0o755)
    protected = Path(root, 'private.py')
    protected.write_text("print('private producer data')")
    protected.chmod(0o600)
    try:
        execute(protected, runner=sys.argv[3], execution_user='nobody', snapshot_root=root)
    except ValueError:
        pass
    else:
        raise AssertionError('helper copied a file unreadable by its artifact worker')
    print(json.dumps(execute(sys.argv[2], runner=sys.argv[3], execution_user='nobody', snapshot_root=root)))
"""
            result = subprocess.run(["sudo", "-n", sys.executable, "-I", "-c", code,
                                     str(Path(__file__).resolve().parents[1] / "src"), str(artifact),
                                     "/usr/bin/python3"],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            observed = json.loads(result.stdout)
            self.assertEqual(observed["output"], "%s absent False" % account.pw_uid)
            self.assertEqual(observed["exit_code"], 0)

    def test_helper_rejects_unprivileged_start_and_writable_configuration(self):
        with mock.patch("os.geteuid", return_value=1000):
            with self.assertRaisesRegex(ValueError, "requires root"):
                proof_service.main()
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder, "project.json")
            config.write_text("{}")
            with self.assertRaises(ValueError):
                proof_service.private_path(config)
