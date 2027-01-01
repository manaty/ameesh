# SPDX-License-Identifier: AGPL-3.0-only
"""#11573: automatisation du rattrapage staging de bureau-goal.

La minuterie locale lit la release active attestée, vérifie son ancre contre
la forge, ne redescend jamais sous la version en place, rattrape
``runtime-controleur`` et ``vm-adapter``, revient à la version précédente sur
santé rouge, et ne laisse ouvrir un lot #10438 que si l'automatisme échoue
au-delà de sa borne.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ameesh import component_drift as cd
from ameesh import component_report as cr
from ameesh import deployed_components as dc
from ameesh import mechanics

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy/bureau/rattrapage-bureau-goal.py"
SPEC = importlib.util.spec_from_file_location(
    "rattrapage_bureau_goal", HELPER)
h = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = h
SPEC.loader.exec_module(h)
REAL = dc.load_registry(ROOT / "deploy" / "components.json")

A, B, C = "a" * 40, "b" * 40, "c" * 40
A12, B12, C12 = A[:12], B[:12], C[:12]
NOW = 2_000_000_000.0
BOUNDS = mechanics.DeployedBounds(staging_missed_releases=1,
                                  root_age_seconds=86400,
                                  poste_missed_releases=1)


def make_venv(base, sha12, version):
    target = Path(base) / ("venv-" + sha12)
    meta = (target / "lib/python3.12/site-packages"
            / ("ameesh-%s.dist-info" % version) / "METADATA")
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text("Metadata-Version: 2.1\nName: ameesh\nVersion: %s\n"
                    % version)
    return target


def point_link(base, target_name):
    link = Path(base) / "venv"
    link.unlink(missing_ok=True)
    os.symlink(target_name, link)


class ActiveReleaseTest(unittest.TestCase):
    def test_reads_the_newest_valid_attestation_and_its_tag(self):
        rows = [
            {"id": 1, "ts": 10, "data": {"sha": A, "vm_adapter": {"tag": "v2.60.4"}}},
            {"id": 2, "ts": 20, "data": {"sha": "not-a-sha"}},
            {"id": 3, "ts": 30, "data": {"sha": B, "vm_adapter": {"tag": "v2.60.5"}}},
        ]
        active = h.select_release(rows)
        self.assertEqual((active.event_id, active.sha, active.tag),
                         (3, B, "v2.60.5"))
        # JSON text from the SQL driver and an absent/invalid tag still work.
        active = h.select_release([
            {"id": 4, "ts": 40, "data": json.dumps({"sha": C})}])
        self.assertEqual((active.sha, active.tag), (C, ""))
        self.assertIsNone(h.select_release([{"id": 5, "data": {}}]))
        self.assertIsNone(h.select_release([]))

    def test_attestation_rows_are_normalized(self):
        self.assertEqual(h.parse_attestations([{"id": "2", "ts": "3.5",
                                                 "data": '{"sha":"%s"}' % A}]),
                         [{"id": 2, "ts": 3.5, "data": {"sha": A}}])

    def test_database_env_parser_reads_only_the_config_path(self):
        cfg = h.parse_database_env(
            "# comment\nexport AMEESH_CONFIG='/etc/ameesh/config.json'\n")
        self.assertEqual(cfg, Path('/etc/ameesh/config.json'))
        for text in ("", "OTHER=1\n", "AMEESH_CONFIG=relative\n",
                     "AMEESH_CONFIG=/a\nAMEESH_CONFIG=/b\n"):
            with self.subTest(text=text), self.assertRaises(h.Refused):
                h.parse_database_env(text)


    def test_adapter_owned_config_and_unprivileged_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "database.env"
            path.write_text("AMEESH_CONFIG=/etc/ameesh/config.json\n")
            path.chmod(0o600)
            account = mock.Mock(pw_uid=os.getuid())
            rows = json.dumps([{"id": 1, "ts": 2, "data": {"sha": A}}]).encode()
            with mock.patch.object(h.pwd, "getpwnam", return_value=account), \
                    mock.patch.object(h, "run_child", return_value=(0, rows, b"")) as child:
                self.assertEqual(h.read_active_release(env_file=path).sha, A)
            self.assertEqual(child.call_args.args[0][:4],
                             ["/usr/sbin/runuser", "-u", h.ADAPTER_USER, "--"])
            path.write_text("AMEESH_CONFIG=/etc/ameesh/config.json\nLD_PRELOAD=evil\n")
            with mock.patch.object(h.pwd, "getpwnam", return_value=account), \
                    self.assertRaisesRegex(h.Refused, "unexpected entry"):
                h.env_config_path(path)

    def test_refusal_reason_is_reported_without_file_contents(self):
        output = io.StringIO()
        with mock.patch.object(h, "recover_restart_intent", return_value=(None, None)), \
                mock.patch.object(h, "read_active_release", side_effect=h.Refused("database.env unexpected entry")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(h.run_locked(), 3)
        self.assertIn("database.env unexpected entry", output.getvalue())


class AnchorTest(unittest.TestCase):
    """L'ancre est vérifiée contre la forge comme adapter-catchup.py."""

    def git(self, repo, *args):
        return subprocess.check_output(
            ["/usr/bin/git", "-C", str(repo), "-c", "user.name=Test",
             "-c", "user.email=test@invalid", *args],
            stderr=subprocess.DEVNULL).decode().strip()

    def make_forge(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name) / "forge"
        repo.mkdir()
        (repo / "pyproject.toml").write_text(
            '[project]\nname = "ameesh"\nversion = "2.60.5"\n')
        notes = repo / "docs/versions/2.60.5.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("Release notes\n")
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm",
                 "release: 2.60.5\n\nameesh-release: 2.60.5")
        self.git(repo, "tag", "v2.60.5")
        return repo

    def test_release_tag_is_verified_against_main_marker_version_and_notes(self):
        forge = self.make_forge()
        sha = self.git(forge, "rev-parse", "HEAD")
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            with mock.patch.object(h, "ORIGIN", str(forge)):
                fetched = h.verify_target(sha, "v2.60.5", work)
            self.assertEqual((fetched.sha, fetched.version, fetched.tag),
                             (sha, "2.60.5", "v2.60.5"))
            # Tag moved to another commit: refused.
            other = Path(temp) / "other"
            other.mkdir()
            with mock.patch.object(h, "ORIGIN", str(forge)), \
                    self.assertRaisesRegex(h.Refused, "another commit"):
                h.verify_target("f" * 40, "v2.60.5", other)

    def test_untagged_green_head_is_accepted_only_on_main(self):
        forge = self.make_forge()
        (forge / "marker").write_text("green head\n")
        self.git(forge, "add", ".")
        self.git(forge, "commit", "-qm", "#9999: green head")
        head = self.git(forge, "rev-parse", "HEAD")
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            with mock.patch.object(h, "ORIGIN", str(forge)):
                fetched = h.verify_target(head, "", work)
            self.assertEqual((fetched.sha, fetched.version, fetched.tag),
                             (head, "2.60.5", None))
            # Commit outside main is refused, including its own bare tag.
            self.git(forge, "checkout", "-q", "-b", "outside")
            (forge / "marker").write_text("outside\n")
            self.git(forge, "add", ".")
            self.git(forge, "commit", "-qm", "outside main")
            outside = self.git(forge, "rev-parse", "HEAD")
            other = Path(temp) / "outside"
            other.mkdir()
            with mock.patch.object(h, "ORIGIN", str(forge)), \
                    self.assertRaises(h.Refused):
                h.verify_target(outside, "", other)


class NoDowngradeTest(unittest.TestCase):
    def test_never_downgrades_below_installed_version_or_commit(self):
        class Git:
            def resolve(self, prefix):
                hits = [sha for sha in (A, B, C) if sha.startswith(prefix)]
                return hits[0] if len(hits) == 1 else None

            def descends(self, ancestor, descendant):
                parents = {A: None, B: A, C: B}
                cursor = descendant
                while cursor:
                    if cursor == ancestor:
                        return True
                    cursor = parents.get(cursor)
                return False

        git = Git()
        installed_a = {"venv": "venv-" + A12, "prefix": A12,
                       "version": "2.60.4"}
        installed_b = {"venv": "venv-" + B12, "prefix": B12,
                       "version": "2.60.5"}
        decide = lambda sha, ver, inst: h.update_decision(
            sha, ver, inst, resolve=git.resolve, descends=git.descends)
        self.assertEqual(decide(B, "2.60.5", installed_a)[0], "install")
        self.assertEqual(decide(A, "2.60.4", installed_a)[0], "already")
        self.assertEqual(decide(B, "2.60.5", installed_b)[0], "already")
        # Installed ahead by version: no downgrade.
        self.assertEqual(decide(A, "2.60.4", installed_b)[0], "refuse")
        # Same version, older ancestor: conserved, never switched.
        self.assertEqual(decide(A, "2.60.5", installed_b)[0], "conserve")
        # Unknown installed commit without proven filiation: fail closed,
        # even when the target version number is higher.
        self.assertEqual(decide(C, "2.60.5", {"prefix": "ddd",
                                              "version": "2.60.5"})[0],
                         "refuse")
        self.assertEqual(decide(C, "2.60.6", {"prefix": "ddd",
                                              "version": "2.60.5"})[0],
                         "refuse")
        self.assertEqual(decide(C, "2.60.4", {"prefix": "ddd",
                                              "version": "2.60.5"})[0],
                         "refuse")

    def test_installed_commit_is_not_switched_when_target_is_older(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bureau = root / "bureau"
            adapter = root / "adapter"
            state = root / "state"
            for path in (bureau, adapter, state):
                path.mkdir()
            make_venv(bureau, B12, "2.60.5")
            point_link(bureau, "venv-" + B12)
            make_venv(adapter, B12, "2.60.5")
            point_link(adapter, "venv-" + B12)

            class Fetched:
                sha = A
                version = "2.60.4"
                tag = "v2.60.4"

                def resolve(self, prefix):
                    hits = [sha for sha in (A, B) if sha.startswith(prefix)]
                    return hits[0] if len(hits) == 1 else None

                def descends(self, ancestor, descendant):
                    return (ancestor, descendant) in ((A, A), (B, B),
                                                       (A, B))

            with mock.patch.object(h, "BASE", state), \
                    mock.patch.object(h, "verify_target",
                                      return_value=Fetched()), \
                    mock.patch.object(h, "run_installer") as installer, \
                    mock.patch.object(h, "adapter_catchup") as adapter_call:
                receipt, code = h.execute(
                    h.ActiveRelease(9, A, "v2.60.4"),
                    now=NOW, bureau_base_path=bureau,
                    adapter_base_path=adapter)
            self.assertEqual(code, 1)
            self.assertEqual(receipt["verdict"], "refus")
            self.assertEqual(receipt["runtime"]["state"], "refuse")
            self.assertEqual((bureau / "venv").resolve().name,
                             "venv-" + B12)
            self.assertEqual((adapter / "venv").resolve().name,
                             "venv-" + B12)
            installer.assert_not_called()
            adapter_call.assert_not_called()


class CatchupFlowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bureau = self.root / "bureau"
        self.adapter = self.root / "adapter"
        self.state = self.root / "state"
        for path in (self.bureau, self.adapter, self.state):
            path.mkdir()
        make_venv(self.bureau, A12, "2.60.4")
        point_link(self.bureau, "venv-" + A12)
        make_venv(self.adapter, A12, "2.60.4")
        point_link(self.adapter, "venv-" + A12)
        (self.adapter / "checks").mkdir()
        (self.adapter / "remote").mkdir()
        self.old_health = self.adapter / "checks/health.py"
        self.old_health.write_text("old health\n")
        self.old_process = self.adapter / "checks/venv-processus.py"
        self.old_process.write_text("old process\n")
        self.old_remote = self.adapter / "remote/vm-remote.py"
        self.old_remote.write_text("old remote\n")
        self.installer_calls = []
        self.adapter_calls = []
        self.runtime_red = False

    def tearDown(self):
        self._tmp.cleanup()

    def fake_fetched(self, sha=B, version="2.60.5", tag="v2.60.5"):
        parent = self.root

        class Fetched:
            pass

        fetched = Fetched()
        fetched.sha = sha
        fetched.version = version
        fetched.tag = tag or None
        fetched.git = ("git",)
        fetched.work = parent

        def resolve(prefix):
            hits = [sha for sha in (A, B) if sha.startswith(prefix)]
            return hits[0] if len(hits) == 1 else None

        def descends(ancestor, descendant):
            return (ancestor, descendant) in ((A, A), (B, B), (A, B))

        fetched.resolve = resolve
        fetched.descends = descends
        return fetched

    def fake_installer(self, script, step, arg=None, home=None,
                       budget=None, rollback=False):
        self.installer_calls.append((step, arg))
        if step == "installer":
            make_venv(self.bureau, B12, "2.60.5")
            previous = (self.bureau / "venv").resolve().name
            point = self.bureau / "venv.precedent"
            point.unlink(missing_ok=True)
            os.symlink(previous, point)
            point_link(self.bureau, "venv-" + B12)
            return 0
        if step == "retour":
            name = (self.bureau / "venv.precedent").resolve().name
            point_link(self.bureau, name)
            return 0
        if step == "relancer":
            return 0
        return 1

    def fake_health(self, base, expect, **kwargs):
        info = h.installed_venv(base)
        if info and (info["prefix"].startswith(expect)
                     or expect.startswith(info["prefix"])):
            if self.runtime_red and expect == B12:
                return {"verdict": "rouge", "reason": "unit crashed"}
            return {"verdict": "sain", "venv": info["venv"]}
        return {"verdict": "rouge", "reason": "old process"}

    def fake_adapter(self, verdict):
        def call(tag, sha, *, budget=None):
            self.adapter_calls.append((tag, sha))
            make_venv(self.adapter, B12, "2.60.5")
            point_link(self.adapter, "venv-" + B12)
            self.old_health.write_text("new health\n")
            return {"verdict": verdict, "health": {"verdict": "sans-objet"}}
        return call

    def run_execute(self, adapter_call, *, active=None, previous=None,
                    health=None, unit_active=True, start_runtime=None,
                    installer=None):
        active = active or h.ActiveRelease(10, B, "v2.60.5")
        health = health or self.fake_health
        installer = installer or self.fake_installer
        start_patch = (mock.patch.object(h, "start_runtime", side_effect=start_runtime)
                       if start_runtime is not None else
                       mock.patch.object(h, "start_runtime", return_value=True))
        def as_state(value):
            return {True: "active", False: "inactive"}.get(value, value)
        unit_patch = (
            mock.patch.object(h, "unit_state",
                              side_effect=lambda **kw: as_state(unit_active(**kw)))
            if callable(unit_active) else
            mock.patch.object(h, "unit_state",
                              return_value=as_state(unit_active)))
        with mock.patch.object(h, "BASE", self.state), \
                mock.patch.object(h, "verify_target",
                                  return_value=self.fake_fetched()), \
                mock.patch.object(h, "extract_installer",
                                  return_value=self.root / "installer.sh"), \
                mock.patch.object(h, "run_installer", side_effect=installer), \
                mock.patch.object(h, "runtime_health", side_effect=health), \
                mock.patch.object(h, "adapter_catchup", side_effect=adapter_call), \
                unit_patch, start_patch:
            return h.execute(active, now=NOW, bureau_base_path=self.bureau,
                             adapter_base_path=self.adapter,
                             previous=previous)

    def write_adapter_receipt(self, sha=B, venv=None, verdict="ok",
                              files=None):
        venv = venv or ("venv-" + sha[:12])
        if files is None:
            files = {}
            for relative in h.ADAPTER_RELATIVE:
                path = self.adapter / relative
                files[relative] = hashlib.sha256(
                    path.read_bytes()).hexdigest() if path.exists() else None
        data = {
            "schema": h.ADAPTER_SCHEMA, "sha": sha, "venv": venv,
            "verdict": verdict, "files": files,
            "health": {"verdict": "sans-objet"},
        }
        (self.adapter / "catchup.json").write_text(json.dumps(data))

    def test_success_updates_both_components_and_reports_ok(self):
        receipt, code = self.run_execute(
            self.fake_adapter("ok"))
        self.assertEqual((receipt["verdict"], code), ("ok", 0))
        self.assertEqual(receipt["sha"], B)
        self.assertEqual(receipt["anchor"], "release")
        self.assertEqual(receipt["runtime"]["state"], "installe")
        self.assertEqual(receipt["adapter"]["state"], "installe")
        self.assertEqual((self.bureau / "venv").resolve().name,
                         "venv-" + B12)
        self.assertEqual((self.adapter / "venv").resolve().name,
                         "venv-" + B12)
        self.assertEqual(self.old_health.read_text(), "new health\n")
        self.assertEqual(self.adapter_calls, [("v2.60.5", B)])
        self.assertFalse(receipt["rollback"])

    def test_red_runtime_health_rolls_back_and_stops_before_adapter(self):
        self.runtime_red = True
        receipt, code = self.run_execute(self.fake_adapter("ok"))
        self.assertEqual((receipt["verdict"], code), ("sante-ko", 1))
        self.assertTrue(receipt["rollback"])
        self.assertEqual(receipt["runtime"]["state"], "retour")
        self.assertEqual((self.bureau / "venv").resolve().name,
                         "venv-" + A12)
        self.assertEqual([step for step, _ in self.installer_calls],
                         ["installer", "relancer", "retour", "relancer"])
        self.assertEqual(receipt["adapter"]["state"], "non-tente")
        self.assertEqual(self.adapter_calls, [])
        self.assertEqual((self.adapter / "venv").resolve().name,
                         "venv-" + A12)

    def test_red_adapter_health_rolls_back_link_and_fixed_files(self):
        receipt, code = self.run_execute(self.fake_adapter("sante-ko"))
        self.assertEqual((receipt["verdict"], code), ("sante-ko", 1))
        self.assertTrue(receipt["rollback"])
        self.assertEqual(receipt["runtime"]["state"], "installe")
        self.assertEqual(receipt["adapter"]["state"], "retour")
        self.assertEqual((self.adapter / "venv").resolve().name,
                         "venv-" + A12)
        self.assertEqual(self.old_health.read_text(), "old health\n")
        self.assertEqual(self.old_process.read_text(), "old process\n")
        self.assertEqual(self.old_remote.read_text(), "old remote\n")

    def test_non_conclusive_adapter_health_does_not_rollback(self):
        receipt, code = self.run_execute(
            self.fake_adapter("sante-non-concluante"))
        self.assertEqual((receipt["verdict"], code),
                         ("sante-non-concluante", 3))
        self.assertFalse(receipt["rollback"])
        self.assertEqual(receipt["adapter"]["state"], "installe")
        self.assertEqual((self.adapter / "venv").resolve().name,
                         "venv-" + B12)

    def test_inactive_runner_keeps_target_link_and_never_rolls_back(self):
        def non_conclusive(base, expect, **kwargs):
            info = h.installed_venv(base)
            if info and expect == B12:
                return {"verdict": "non-concluant", "venv": info["venv"],
                        "reason": "unité inactive"}
            return self.fake_health(base, expect, **kwargs)
        receipt, code = self.run_execute(
            self.fake_adapter("ok"), health=non_conclusive,
            unit_active=False)
        self.assertEqual((receipt["verdict"], code),
                         ("sante-non-concluante", 3))
        self.assertFalse(receipt["rollback"])
        self.assertEqual(receipt["runtime"]["state"], "installe")
        self.assertEqual((self.bureau / "venv").resolve().name,
                         "venv-" + B12)
        self.assertEqual([step for step, _ in self.installer_calls],
                         ["installer"])
        self.assertEqual(receipt["adapter"]["state"], "installe")

    def test_already_installed_inactive_unit_keeps_link_without_retour(self):
        make_venv(self.bureau, B12, "2.60.5")
        point_link(self.bureau, "venv-" + B12)
        make_venv(self.adapter, B12, "2.60.5")
        point_link(self.adapter, "venv-" + B12)

        def non_conclusive(base, expect, **kwargs):
            return {"verdict": "non-concluant", "venv": "venv-" + B12,
                    "reason": "unité inactive"}
        receipt, code = self.run_execute(
            self.fake_adapter("ok"), health=non_conclusive)
        self.assertEqual((receipt["verdict"], code),
                         ("sante-non-concluante", 3))
        self.assertEqual(receipt["runtime"]["state"], "deja")
        self.assertFalse(receipt["rollback"])
        self.assertEqual(self.installer_calls, [])
        self.assertEqual((self.bureau / "venv").resolve().name,
                         "venv-" + B12)

    def test_runner_unit_is_restarted_at_most_once_per_commit(self):
        make_venv(self.bureau, B12, "2.60.5")
        point_link(self.bureau, "venv-" + B12)
        make_venv(self.adapter, B12, "2.60.5")
        point_link(self.adapter, "venv-" + B12)

        def always_red(base, expect, **kwargs):
            return {"verdict": "rouge", "venv": "venv-" + B12,
                    "reason": "mauvais processus"}
        first, code1 = self.run_execute(
            self.fake_adapter("ok"), health=always_red)
        self.assertEqual((first["verdict"], code1), ("sante-ko", 1))
        self.assertEqual([step for step, _ in self.installer_calls],
                         ["relancer"])
        self.assertEqual(first["restart"]["sha"], B)
        second, code2 = self.run_execute(
            self.fake_adapter("ok"), previous=first, health=always_red)
        self.assertEqual((second["verdict"], code2), ("sante-ko", 1))
        # No second relancer for the same commit.
        self.assertEqual([step for step, _ in self.installer_calls],
                         ["relancer"])
        self.assertEqual(second["restart"]["sha"], B)
        self.assertIn("déjà relancée", second["runtime"]["detail"])

    def test_fast_path_needs_same_release_links_and_healthy_runner(self):
        make_venv(self.bureau, B12, "2.60.5")
        point_link(self.bureau, "venv-" + B12)
        make_venv(self.adapter, B12, "2.60.5")
        point_link(self.adapter, "venv-" + B12)
        receipt = {
            "schema": h.SCHEMA, "verdict": "ok", "sha": B,
            "runtime": {"venv": "venv-" + B12},
            "adapter": {"venv": "venv-" + B12},
        }
        active = h.ActiveRelease(10, B, "v2.60.5")
        with mock.patch.object(h, "runtime_health",
                               return_value={"verdict": "sain"}):
            self.assertTrue(h.fast_path(
                receipt, active, bureau_base_path=self.bureau,
                adapter_base_path=self.adapter))
            receipt["sha"] = C
            self.assertFalse(h.fast_path(
                receipt, active, bureau_base_path=self.bureau,
                adapter_base_path=self.adapter))
            receipt["sha"] = B
            self.old_health.write_text("changed\n")
            point_link(self.adapter, "venv-" + A12)
            self.assertFalse(h.fast_path(
                receipt, active, bureau_base_path=self.bureau,
                adapter_base_path=self.adapter))


    def _previous_source(self):
        """Previous adapter pair kept by the helper for rollback."""
        source = self.adapter / ("src-" + A12)
        contents = {
            "checks/health.py": "old health\n",
            "checks/venv-processus.py": "old process\n",
            "remote/vm-remote.py": "old remote\n",
        }
        for relative, origin in h.ADAPTER_SOURCE.items():
            path = source / origin
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents[relative])
        link = self.adapter / "venv-previous"
        link.unlink(missing_ok=True)
        os.symlink("venv-" + A12, link)

    def _installed_at_b(self):
        make_venv(self.bureau, B12, "2.60.5")
        point_link(self.bureau, "venv-" + B12)
        make_venv(self.adapter, B12, "2.60.5")
        point_link(self.adapter, "venv-" + B12)

    def test_runner_stop_cut_is_restarted_explicitly(self):
        running = [True]
        starts = []

        def health(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and info["prefix"].startswith(expect):
                if not running[0]:
                    return {"verdict": "non-concluant", "state": "inactive",
                            "venv": info["venv"], "reason": "unité inactive"}
                return {"verdict": "sain", "venv": info["venv"]}
            return self.fake_health(base, expect, **kwargs)

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if (step == "relancer"
                    and (self.bureau / "venv").resolve().name == "venv-" + B12):
                running[0] = False
                return 124
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        def start(**kwargs):
            starts.append(kwargs)
            running[0] = True
            return True

        receipt, code = self.run_execute(
            self.fake_adapter("ok"), health=health, installer=installer,
            start_runtime=start, unit_active=True)
        self.assertEqual((receipt["verdict"], code), ("ok", 0))
        self.assertTrue(running[0])
        self.assertEqual(len(starts), 1)
        self.assertEqual(receipt["runtime"]["state"], "installe")
        self.assertEqual(receipt["runtime"]["relance"]["code"], 124)
        self.assertTrue(receipt["runtime"]["relance"]["start"])

    def test_transient_recovery_start_failure_is_retried_on_next_pass(self):
        running = [True]
        starts = []

        def health(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and info["prefix"].startswith(expect):
                if not running[0]:
                    return {"verdict": "non-concluant", "state": "inactive",
                            "venv": info["venv"], "reason": "unité inactive"}
                return {"verdict": "sain", "venv": info["venv"]}
            return self.fake_health(base, expect, **kwargs)

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if (step == "relancer"
                    and (self.bureau / "venv").resolve().name == "venv-" + B12):
                running[0] = False
                return 124
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        def start_fail(**kwargs):
            starts.append(False)
            return False

        first, code1 = self.run_execute(
            self.fake_adapter("ok"), health=health, installer=installer,
            start_runtime=start_fail, unit_active=True)
        self.assertEqual((first["verdict"], code1),
                         ("sante-non-concluante", 3))
        self.assertFalse(running[0])
        self.assertEqual(first["restart"]["was_active"], True)
        marker_path = self.state / h.RESTART_FILE
        self.assertTrue(marker_path.exists())
        saved = json.loads(marker_path.read_text())
        self.assertIs(saved["was_active"], True)
        self.assertIsInstance(saved.get("recovery_intent_at"), float)
        self.assertIsInstance(saved.get("recovery_failed_at"), float)
        self.assertEqual(saved.get("recovery_failures"), 1)
        self.assertIsNone(saved.get("recovered_at"))
        self.assertTrue(h.restart_marker_proof(saved))

        def start_ok(**kwargs):
            starts.append(True)
            running[0] = True
            return True

        second, code2 = self.run_execute(
            self.fake_adapter("ok"), health=health, previous=first,
            start_runtime=start_ok, unit_active=False)
        self.assertEqual((second["verdict"], code2), ("ok", 0))
        self.assertTrue(running[0])
        self.assertEqual(starts, [False, True])
        self.assertEqual(second["runtime"]["state"], "deja")
        self.assertTrue(second["runtime"]["relance"]["recovery"])
        self.assertFalse(marker_path.exists())

    def test_interrupted_process_after_stop_persists_marker_and_next_pass_recovers(self):
        """Témoin #60678 : tuer le processus après le stop, sans reçu final."""
        running = [True]
        starts = []
        seen = []

        def health(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and info["prefix"].startswith(expect):
                if not running[0]:
                    return {"verdict": "non-concluant", "state": "inactive",
                            "venv": info["venv"], "reason": "unité inactive"}
                return {"verdict": "sain", "venv": info["venv"]}
            return self.fake_health(base, expect, **kwargs)

        class Killed(SystemExit):
            pass

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if (step == "relancer"
                    and (self.bureau / "venv").resolve().name == "venv-" + B12):
                marker_path = self.state / h.RESTART_FILE
                seen.append((marker_path.exists(),
                             json.loads(marker_path.read_text())
                             if marker_path.exists() else None))
                running[0] = False
                raise Killed(137)
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        with self.assertRaises(Killed):
            self.run_execute(self.fake_adapter("ok"), health=health,
                             installer=installer, unit_active=True)

        marker_path = self.state / h.RESTART_FILE
        # L'intention et l'état actif sont déjà sur disque AVANT le stop,
        # et le processus tué ne peut pas les effacer.
        self.assertEqual(seen, [(True, {
            "schema": h.RESTART_SCHEMA, "sha": B, "at": NOW,
            "step": "relancer", "was_active": True})])
        self.assertTrue(marker_path.exists())
        saved = json.loads(marker_path.read_text())
        self.assertEqual(saved["sha"], B)
        self.assertEqual(saved["was_active"], True)
        self.assertFalse(running[0])
        self.assertEqual((self.bureau / "venv").resolve().name, "venv-" + B12)
        self.assertFalse((self.state / "catchup.json").exists())

        def start(**kwargs):
            starts.append(kwargs)
            running[0] = True
            return True

        # Passage suivant sans aucun reçu précédent : la preuve persistée
        # suffit à redémarrer le bureau.
        receipt, code = self.run_execute(
            self.fake_adapter("ok"), health=health,
            start_runtime=start, unit_active=False)
        self.assertEqual((receipt["verdict"], code), ("ok", 0))
        self.assertTrue(running[0])
        self.assertEqual(len(starts), 1)
        self.assertEqual(receipt["runtime"]["state"], "deja")
        self.assertTrue(receipt["runtime"]["relance"]["recovery"])
        self.assertEqual(receipt["restart"]["was_active"], True)
        self.assertFalse(marker_path.exists())

    def test_restart_marker_survives_an_error_and_next_pass_recovers(self):
        running = [True]
        starts = []
        abort_health = [True]

        def health(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and info["prefix"].startswith(expect):
                if not running[0]:
                    if abort_health[0]:
                        abort_health[0] = False
                        raise h.Refused("lecture santé interrompue")
                    return {"verdict": "non-concluant", "state": "inactive",
                            "venv": info["venv"], "reason": "unité inactive"}
                return {"verdict": "sain", "venv": info["venv"]}
            return self.fake_health(base, expect, **kwargs)

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if (step == "relancer"
                    and (self.bureau / "venv").resolve().name == "venv-" + B12):
                running[0] = False
                return 124
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        # Erreur avant toute tentative de reprise : la preuve reste en attente.
        with self.assertRaises(h.Refused):
            self.run_execute(self.fake_adapter("ok"), health=health,
                             installer=installer, unit_active=True)
        marker_path = self.state / h.RESTART_FILE
        self.assertTrue(marker_path.exists())
        saved = json.loads(marker_path.read_text())
        self.assertIs(saved["was_active"], True)
        self.assertIsNone(saved.get("recovered_at"))
        self.assertTrue(h.restart_marker_proof(saved))
        self.assertFalse(running[0])

        def start_ok(**kwargs):
            starts.append(True)
            running[0] = True
            return True

        receipt, code = self.run_execute(
            self.fake_adapter("ok"), health=health, previous=None,
            start_runtime=start_ok, unit_active=False)
        self.assertEqual((receipt["verdict"], code), ("ok", 0))
        self.assertTrue(running[0])
        self.assertEqual(starts, [True])
        self.assertEqual(receipt["runtime"]["state"], "deja")
        self.assertTrue(receipt["runtime"]["relance"]["recovery"])
        self.assertFalse(marker_path.exists())

    def test_restart_marker_precedes_all_relancers_and_survives_red(self):
        self.runtime_red = True
        seen = []

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if step == "relancer":
                path = self.state / h.RESTART_FILE
                seen.append((path.exists(),
                             json.loads(path.read_text())
                             if path.exists() else None))
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        receipt, code = self.run_execute(
            self.fake_adapter("ok"), installer=installer, unit_active=True)
        self.assertEqual((receipt["verdict"], code), ("sante-ko", 1))
        self.assertEqual([item[0] for item in seen], [True, True])
        for _exists, marker in seen:
            self.assertEqual(marker["schema"], h.RESTART_SCHEMA)
            self.assertEqual(marker["sha"], B)
            self.assertEqual(marker["was_active"], True)
        marker_path = self.state / h.RESTART_FILE
        self.assertTrue(marker_path.exists())
        saved = json.loads(marker_path.read_text())
        self.assertEqual(saved["was_active"], True)
        self.assertEqual(saved["sha"], B)

    def test_new_commit_recovers_durable_marker_before_install(self):
        """Témoin B #60683 : preuve persistée honorée sur un nouveau SHA."""
        running = [False]
        starts = []
        seen = []

        def health(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and info["prefix"].startswith(expect):
                if not running[0]:
                    return {"verdict": "non-concluant", "state": "inactive",
                            "venv": info["venv"], "reason": "unité inactive"}
                return {"verdict": "sain", "venv": info["venv"]}
            return self.fake_health(base, expect, **kwargs)

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if step == "relancer":
                path = self.state / h.RESTART_FILE
                seen.append(json.loads(path.read_text())
                            if path.exists() else None)
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        def unit_state(**kwargs):
            return running[0]

        def start(**kwargs):
            starts.append(kwargs)
            running[0] = True
            return True

        # Interruption après stop lors d'une relance du SHA A : la preuve
        # reste sur disque, l'unité est arrêtée, puis la release B est
        # attestée avant le passage suivant.
        h.persist_restart_marker(A, NOW - 30, "relancer", True,
                                 base=self.state)
        receipt, code = self.run_execute(
            self.fake_adapter("ok"),
            active=h.ActiveRelease(11, B, "v2.60.5"),
            health=health, installer=installer, start_runtime=start,
            unit_active=unit_state)
        self.assertEqual((receipt["verdict"], code), ("ok", 0))
        self.assertTrue(running[0])
        self.assertEqual(len(starts), 1)
        self.assertEqual(receipt["runtime"]["state"], "installe")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["sha"], B)
        self.assertIs(seen[0]["was_active"], True)
        self.assertFalse((self.state / h.RESTART_FILE).exists())

    def test_pending_proof_survives_failed_attempt_and_new_commit(self):
        """B #60683/#274112 : une preuve non consommée reste en attente."""
        self._installed_at_b()
        starts = []
        seen = []

        def rouge(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and expect == B12:
                return {"verdict": "rouge", "venv": info["venv"],
                        "reason": "mauvais processus"}
            return self.fake_health(base, expect, **kwargs)

        def installer(script, step, arg=None, home=None, budget=None,
                      rollback=False):
            if step == "relancer":
                path = self.state / h.RESTART_FILE
                seen.append(json.loads(path.read_text())
                            if path.exists() else None)
            return self.fake_installer(script, step, arg=arg, home=home,
                                       budget=budget, rollback=rollback)

        def start_fail(**kwargs):
            starts.append(False)
            return False

        h.persist_restart_marker(A, NOW - 30, "relancer", True,
                                 base=self.state)
        receipt, code = self.run_execute(
            self.fake_adapter("ok"),
            active=h.ActiveRelease(11, B, "v2.60.5"),
            health=rouge, installer=installer, start_runtime=start_fail,
            unit_active=False)
        self.assertEqual((receipt["verdict"], code), ("sante-ko", 1))
        self.assertEqual(starts, [False])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["sha"], B)
        self.assertIs(seen[0]["was_active"], True)
        saved = json.loads((self.state / h.RESTART_FILE).read_text())
        self.assertEqual(saved["sha"], B)
        self.assertIs(saved["was_active"], True)
        self.assertTrue(h.restart_marker_proof(saved))

    def test_marker_persist_preserves_earlier_was_active_proof(self):
        h.persist_restart_marker(A, NOW - 30, "relancer", True,
                                 base=self.state)
        marker = h.persist_restart_marker(
            B, NOW, "relancer", False, base=self.state)
        self.assertEqual(marker["sha"], B)
        self.assertIs(marker["was_active"], True)
        saved = h.read_restart_marker(self.state / h.RESTART_FILE)
        self.assertEqual(saved["sha"], B)
        self.assertIs(saved["was_active"], True)
        self.assertTrue(h.restart_marker_proof(saved))

    def test_voluntary_stop_after_relaunch_with_non_conclusive_adapter_is_not_restarted(self):
        starts = []

        def start_spy(**kwargs):
            starts.append(kwargs)
            return True

        receipt, code = self.run_execute(
            self.fake_adapter("sante-non-concluante"),
            start_runtime=start_spy, unit_active=True)
        self.assertEqual((receipt["verdict"], code),
                         ("sante-non-concluante", 3))
        marker_path = self.state / h.RESTART_FILE
        self.assertTrue(marker_path.exists())
        saved = json.loads(marker_path.read_text())
        self.assertIs(saved["was_active"], True)
        self.assertIsInstance(saved.get("consumed_at"), float)
        self.assertFalse(h.restart_marker_proof(saved))
        self.assertEqual(starts, [])

        # Arrêt volontaire après la relance réussie (adaptateur non
        # concluant) : l'unité est inactive, aucun start ne l'annule.
        def stopped_health(base, expect, **kwargs):
            info = h.installed_venv(base)
            if base == self.bureau and info and info["prefix"].startswith(expect):
                return {"verdict": "non-concluant", "state": "inactive",
                        "venv": info["venv"], "reason": "unité inactive"}
            return self.fake_health(base, expect, **kwargs)

        second, code2 = self.run_execute(
            self.fake_adapter("ok"), previous=receipt,
            health=stopped_health, start_runtime=start_spy,
            unit_active=False)
        self.assertEqual((second["verdict"], code2),
                         ("sante-non-concluante", 3))
        self.assertEqual(starts, [])
        saved2 = json.loads(marker_path.read_text())
        self.assertIs(saved2["was_active"], True)
        self.assertFalse(h.restart_marker_proof(saved2))

    def test_active_unit_consumes_pending_proof_without_start(self):
        state = self.root / "active-state"
        state.mkdir()
        receipt = state / "catchup.json"
        h.persist_restart_marker(B, NOW, "relancer", True, base=state)
        starts = []
        out = io.StringIO()
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "unit_state", return_value="active"), \
                mock.patch.object(
                    h, "start_runtime",
                    side_effect=lambda **kw: starts.append(kw) or True), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            code = h.run_locked()
        self.assertEqual(code, 3)
        self.assertEqual(starts, [])
        saved = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIs(saved["was_active"], True)
        self.assertIsInstance(saved.get("consumed_at"), float)
        self.assertFalse(h.restart_marker_proof(saved))

    def test_failed_and_deactivating_units_are_never_restarted(self):
        for state_name in ("failed", "deactivating"):
            with self.subTest(state=state_name):
                state_dir = self.root / ("proof-" + state_name)
                state_dir.mkdir()
                receipt_path = state_dir / "catchup.json"
                h.persist_restart_marker(B, NOW, "relancer", True,
                                         base=state_dir)
                starts = []
                out = io.StringIO()
                with mock.patch.object(h, "BASE", state_dir), \
                        mock.patch.object(h, "RECEIPT", receipt_path), \
                        mock.patch.object(h, "unit_state",
                                          return_value=state_name), \
                        mock.patch.object(
                            h, "start_runtime",
                            side_effect=lambda **kw: starts.append(kw) or True), \
                        mock.patch.object(h, "read_active_release",
                                          side_effect=h.Refused("unreadable")), \
                        contextlib.redirect_stdout(out):
                    code1 = h.run_locked()
                    code2 = h.run_locked()
                self.assertEqual((code1, code2), (3, 3))
                self.assertEqual(starts, [])
                marker = json.loads(
                    (state_dir / h.RESTART_FILE).read_text())
                self.assertIs(marker["was_active"], True)
                self.assertIsNone(marker.get("recovered_at"))
                self.assertTrue(h.restart_marker_proof(marker))

    def test_interrupted_adapter_after_switch_restores_then_next_pass_installs(self):
        def interrupted(tag, sha, *, budget=None):
            self.adapter_calls.append((tag, sha))
            make_venv(self.adapter, B12, "2.60.5")
            point_link(self.adapter, "venv-" + B12)
            self.old_health.write_text("new health\n")
            return {"verdict": "interrompu",
                    "detail": "helper adapter interrompu (délai)"}

        first, code1 = self.run_execute(interrupted)
        self.assertEqual((first["verdict"], code1),
                         ("sante-non-concluante", 3))
        self.assertEqual(first["adapter"]["state"], "interrompu")
        self.assertTrue(first["adapter"]["restauration"]["ok"])
        self.assertEqual(first["adapter"]["venv"], "venv-" + A12)
        self.assertEqual((self.adapter / "venv").resolve().name, "venv-" + A12)
        self.assertEqual(self.old_health.read_text(), "old health\n")
        self.assertTrue(first["rollback"])
        self.assertEqual(self.adapter_calls, [("v2.60.5", B)])

        second, code2 = self.run_execute(
            self.fake_adapter("ok"), previous=first)
        self.assertEqual((second["verdict"], code2), ("ok", 0))
        self.assertEqual(len(self.adapter_calls), 2)
        self.assertEqual((self.adapter / "venv").resolve().name, "venv-" + B12)
        self.assertEqual(second["adapter"]["state"], "installe")

    def test_proven_adapter_receipt_avoids_reconcile(self):
        self._installed_at_b()
        self.write_adapter_receipt(verdict="ok")

        def unexpected(*args, **kwargs):
            raise AssertionError("adapter helper must not run when proven")

        receipt, code = self.run_execute(unexpected)
        self.assertEqual((receipt["verdict"], code), ("ok", 0))
        self.assertEqual(receipt["adapter"]["state"], "deja")
        self.assertEqual(self.adapter_calls, [])

    def test_already_link_without_matching_receipt_reconciles(self):
        for corrupt in ("absent", "old-sha", "bad-file-hash"):
            with self.subTest(corrupt=corrupt):
                self.adapter_calls.clear()
                make_venv(self.bureau, B12, "2.60.5")
                point_link(self.bureau, "venv-" + B12)
                make_venv(self.adapter, B12, "2.60.5")
                point_link(self.adapter, "venv-" + B12)
                receipt_path = self.adapter / "catchup.json"
                receipt_path.unlink(missing_ok=True)
                if corrupt == "old-sha":
                    self.write_adapter_receipt(sha=A, venv="venv-" + B12)
                elif corrupt == "bad-file-hash":
                    files = {relative: "0" * 64
                             for relative in h.ADAPTER_RELATIVE}
                    self.write_adapter_receipt(files=files)
                receipt, code = self.run_execute(self.fake_adapter("ok"))
                self.assertEqual((receipt["verdict"], code), ("ok", 0))
                self.assertEqual(self.adapter_calls, [("v2.60.5", B)])
                self.assertEqual(receipt["adapter"]["state"], "reconcilie")

    def test_adapter_non_conclusive_receipt_stays_non_conclusive(self):
        self._installed_at_b()
        self.write_adapter_receipt(verdict="sante-non-concluante")

        def unexpected(*args, **kwargs):
            raise AssertionError("proven non-conclusive receipt: no rerun")

        receipt, code = self.run_execute(unexpected)
        self.assertEqual((receipt["verdict"], code),
                         ("sante-non-concluante", 3))
        self.assertEqual(receipt["adapter"]["state"], "deja")

    def test_reconcile_red_restores_previous_source_snapshot(self):
        self._installed_at_b()
        self.old_health.write_text("new health\n")
        self.old_process.write_text("new process\n")
        self._previous_source()

        receipt, code = self.run_execute(
            lambda tag, sha, *, budget=None: {
                "verdict": "sante-ko", "health": {"verdict": "red"}})
        self.assertEqual((receipt["verdict"], code), ("sante-ko", 1))
        self.assertEqual(receipt["adapter"]["state"], "retour")
        self.assertEqual((self.adapter / "venv").resolve().name, "venv-" + A12)
        self.assertEqual(self.old_health.read_text(), "old health\n")
        self.assertEqual(self.old_process.read_text(), "old process\n")
        self.assertEqual(self.old_remote.read_text(), "old remote\n")


class AdapterReportTest(unittest.TestCase):
    def test_adapter_report_classifies_interruption_refusal_and_incoherence(self):
        cases = [
            ((124, b"", b""), "interrompu"),
            ((1, b"", b""), "interrompu"),
            ((0, b"not json\n", b""), "interrompu"),
            ((1, b'{"verdict":"ok"}\n', b""), "interrompu"),
            ((3, b'{"verdict":"ok"}\n', b""), "interrompu"),
            ((1, b'{"verdict":"refus","detail":"x"}\n', b""), "refus"),
            ((3, b'{"verdict":"sante-non-concluante"}\n', b""),
             "sante-non-concluante"),
            ((0, b'{"verdict":"ok"}\n', b""), "ok"),
        ]
        for result, expected in cases:
            with self.subTest(result=result), \
                    mock.patch.object(h, "run_child", return_value=result):
                data = h.adapter_catchup("v2.60.5", B, budget=h.Budget())
            self.assertEqual(data["verdict"], expected)

    def test_installer_runs_with_relance_zero_and_restart_bound(self):
        seen = []

        def child(argv, **kwargs):
            seen.append((argv, kwargs))
            return 0, b"", b""

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(h, "bureau_account", return_value=(1000, Path(temp))), \
                mock.patch.object(h, "run_child", side_effect=child):
            h.run_installer(Path("/usr/local/bin/installer.sh"), "relancer",
                            budget=h.Budget())
            h.run_installer(Path("/usr/local/bin/installer.sh"), "installer",
                            "v2.60.5", budget=h.Budget())
        relancer, installer = seen
        self.assertIn("RELANCE=0", relancer[0])
        self.assertIn("RELANCE=0", installer[0])
        self.assertEqual(relancer[1]["timeout"], h.RESTART_TIMEOUT)
        self.assertGreater(relancer[1]["timeout"], h.RUNNER_STOP_TIMEOUT_S)
        self.assertEqual(installer[1]["timeout"], h.INSTALL_TIMEOUT)


class HealthAndRetryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base = self.root / "bureau"
        self.base.mkdir()
        make_venv(self.base, B12, "2.60.5")
        point_link(self.base, "venv-" + B12)

    def tearDown(self):
        self._tmp.cleanup()

    def test_inactive_unit_is_non_conclusive_not_red(self):
        def child(argv, **kwargs):
            if "MainPID" in argv:
                return 0, b"0\n", b""
            return 0, b"inactive\n", b""
        with mock.patch.object(h, "bureau_account", return_value=(1000, self.root)), \
                mock.patch.object(h, "run_child", side_effect=child):
            health = h.runtime_health(self.base, B12)
        self.assertEqual(health["verdict"], "non-concluant")
        self.assertIn("inactive", health["reason"])

    def test_failed_unit_is_red(self):
        def child(argv, **kwargs):
            if "MainPID" in argv:
                return 0, b"0\n", b""
            return 0, b"failed\n", b""
        with mock.patch.object(h, "bureau_account", return_value=(1000, self.root)), \
                mock.patch.object(h, "run_child", side_effect=child):
            health = h.runtime_health(self.base, B12)
        self.assertEqual(health["verdict"], "rouge")

    def test_retry_delays_red_health_long_and_others_short(self):
        def prev(verdict, at, sha=B, **extra):
            value = {"schema": h.SCHEMA, "verdict": verdict, "at": at,
                     "sha": sha}
            value.update(extra)
            return value
        self.assertIsNotNone(h.retry_wait(
            prev("sante-ko", NOW - 1000), B, now=NOW))
        self.assertIsNotNone(h.retry_wait(
            prev("sante-ko", NOW - h.LONG_RETRY_S + 1), B, now=NOW))
        self.assertIsNone(h.retry_wait(
            prev("sante-ko", NOW - h.LONG_RETRY_S), B, now=NOW))
        self.assertIsNone(h.retry_wait(
            prev("sante-ko", NOW - 1000, sha=C), B, now=NOW))
        self.assertIsNotNone(h.retry_wait(
            prev("refus", NOW - 60), B, now=NOW))
        self.assertIsNotNone(h.retry_wait(
            prev("sante-non-concluante", NOW - 60), B, now=NOW))
        self.assertIsNone(h.retry_wait(
            prev("sante-non-concluante", NOW - h.RETRY_S), B, now=NOW))
        self.assertIsNone(h.retry_wait(
            prev("sante-ko", NOW - 1), B, now=NOW, force=True))
        # A transient refusal after a red attempt keeps the long delay.
        self.assertIsNotNone(h.retry_wait(
            prev("refus", NOW - 60, red=True), B, now=NOW))

    def test_restart_proof_recovers_unit_when_staging_read_fails(self):
        state = self.root / "state"
        state.mkdir()
        receipt = state / "catchup.json"
        old = {"schema": h.SCHEMA, "verdict": "sante-ko", "at": NOW - 60,
               "sha": B, "red": True}
        receipt.write_text(json.dumps(old))
        h.persist_restart_marker(B, NOW, "relancer", True, base=state)
        starts = []
        out = io.StringIO()
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "unit_state", return_value="inactive"), \
                mock.patch.object(
                    h, "start_runtime",
                    side_effect=lambda **kw: starts.append(kw) or True), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            code = h.run_locked()
        self.assertEqual(code, 3)
        self.assertEqual(len(starts), 1)
        self.assertEqual(json.loads(receipt.read_text()), old)
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIs(marker["was_active"], True)
        self.assertIsInstance(marker.get("recovered_at"), float)
        self.assertIsInstance(marker.get("consumed_at"), float)
        self.assertFalse(h.restart_marker_proof(marker))
        self.assertIn("sante-non-concluante", out.getvalue())

    def test_restart_proof_recovers_unit_before_retry_filter(self):
        state = self.root / "state"
        state.mkdir()
        receipt = state / "catchup.json"
        old = {"schema": h.SCHEMA, "verdict": "sante-ko",
               "at": h.time.time() - 60, "sha": B, "red": True}
        receipt.write_text(json.dumps(old))
        h.persist_restart_marker(B, NOW, "relancer", True, base=state)
        starts = []
        out = io.StringIO()
        active = h.ActiveRelease(10, B, "v2.60.5")
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "bureau_base", return_value=self.base), \
                mock.patch.object(h, "unit_state", return_value="inactive"), \
                mock.patch.object(
                    h, "start_runtime",
                    side_effect=lambda **kw: starts.append(kw) or True), \
                mock.patch.object(h, "read_active_release",
                                  return_value=active), \
                contextlib.redirect_stdout(out):
            code = h.run_locked()
        self.assertEqual(code, 0)
        self.assertEqual(len(starts), 1)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["verdict"], "reporte")
        self.assertTrue(payload["relance"]["recovery"])
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIs(marker["was_active"], True)
        self.assertIsInstance(marker.get("consumed_at"), float)
        self.assertFalse(h.restart_marker_proof(marker))

    def test_recovery_interrupted_before_start_emission_retries_next_pass(self):
        state = self.root / "interrupt-before-start"
        state.mkdir()
        receipt = state / "catchup.json"
        h.persist_restart_marker(B, NOW, "relancer", True, base=state)

        class Killed(SystemExit):
            pass

        def start_killed(**kwargs):
            raise Killed(137)

        out = io.StringIO()
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "unit_state", return_value="inactive"), \
                mock.patch.object(h, "start_runtime", side_effect=start_killed), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            with self.assertRaises(Killed):
                h.run_locked()
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIs(marker["was_active"], True)
        self.assertIsInstance(marker.get("recovery_intent_at"), float)
        self.assertIsNone(marker.get("recovered_at"))
        self.assertIsNone(marker.get("recovery_failures"))
        self.assertTrue(h.restart_marker_proof(marker))

        starts = []
        out = io.StringIO()
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "unit_state", return_value="inactive"), \
                mock.patch.object(
                    h, "start_runtime",
                    side_effect=lambda **kw: starts.append(kw) or True), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            code = h.run_locked()
        self.assertEqual(code, 3)
        self.assertEqual(len(starts), 1)
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIsInstance(marker.get("recovered_at"), float)
        self.assertIsInstance(marker.get("consumed_at"), float)
        self.assertFalse(h.restart_marker_proof(marker))

    def test_transient_recovery_start_failure_retries_next_pass(self):
        state = self.root / "transient-start"
        state.mkdir()
        receipt = state / "catchup.json"
        h.persist_restart_marker(B, NOW, "relancer", True, base=state)
        starts = []
        out = io.StringIO()
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "unit_state", return_value="inactive"), \
                mock.patch.object(
                    h, "start_runtime",
                    side_effect=lambda **kw: starts.append(False) or False), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            code1 = h.run_locked()
        self.assertEqual(code1, 3)
        self.assertEqual(starts, [False])
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIs(marker["was_active"], True)
        self.assertIsInstance(marker.get("recovery_intent_at"), float)
        self.assertIsInstance(marker.get("recovery_failed_at"), float)
        self.assertEqual(marker.get("recovery_failures"), 1)
        self.assertIsNone(marker.get("recovered_at"))
        self.assertTrue(h.restart_marker_proof(marker))

        out = io.StringIO()
        with mock.patch.object(h, "BASE", state), \
                mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "unit_state", return_value="inactive"), \
                mock.patch.object(
                    h, "start_runtime",
                    side_effect=lambda **kw: starts.append(True) or True), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            code2 = h.run_locked()
        self.assertEqual(code2, 3)
        self.assertEqual(starts, [False, True])
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertIsInstance(marker.get("recovered_at"), float)
        self.assertIsInstance(marker.get("consumed_at"), float)
        self.assertFalse(h.restart_marker_proof(marker))

    def test_recovery_start_failures_are_bounded(self):
        state = self.root / "bounded-start"
        state.mkdir()
        receipt = state / "catchup.json"
        h.persist_restart_marker(B, NOW, "relancer", True, base=state)
        starts = []
        for _ in range(h.RECOVERY_MAX_FAILURES + 1):
            out = io.StringIO()
            with mock.patch.object(h, "BASE", state), \
                    mock.patch.object(h, "RECEIPT", receipt), \
                    mock.patch.object(h, "unit_state",
                                      return_value="inactive"), \
                    mock.patch.object(
                        h, "start_runtime",
                        side_effect=lambda **kw: starts.append(False) or False), \
                    mock.patch.object(h, "read_active_release",
                                      side_effect=h.Refused("unreadable")), \
                    contextlib.redirect_stdout(out):
                code = h.run_locked()
            self.assertEqual(code, 3)
        self.assertEqual(len(starts), h.RECOVERY_MAX_FAILURES)
        marker = json.loads((state / h.RESTART_FILE).read_text())
        self.assertEqual(marker.get("recovery_failures"),
                         h.RECOVERY_MAX_FAILURES)
        self.assertIsNone(marker.get("recovered_at"))
        self.assertFalse(h.restart_marker_proof(marker))

    def test_transient_db_failure_does_not_overwrite_receipt(self):
        state = self.root / "state"
        state.mkdir()
        receipt = state / "catchup.json"
        old = {"schema": h.SCHEMA, "verdict": "sante-ko", "at": NOW - 60,
               "sha": B, "red": True}
        receipt.write_text(json.dumps(old))
        out = io.StringIO()
        with mock.patch.object(h, "RECEIPT", receipt), \
                mock.patch.object(h, "read_active_release",
                                  side_effect=h.Refused("unreadable")), \
                contextlib.redirect_stdout(out):
            code = h.run_locked()
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(receipt.read_text()), old)
        self.assertIn("sante-non-concluante", out.getvalue())

    def test_budget_reserves_rollback_time_and_service_covers_it(self):
        self.assertLessEqual(h.PASS_BUDGET_S + h.ROLLBACK_RESERVE_S,
                             h.SERVICE_TIMEOUT_S)
        total = h.PASS_BUDGET_S + h.ROLLBACK_RESERVE_S
        with mock.patch.object(h.time, "monotonic", return_value=10.0):
            budget = h.Budget()
            self.assertEqual(budget.timeout(10_000), h.PASS_BUDGET_S)
            self.assertEqual(budget.timeout(10_000, rollback=True), total)
            self.assertEqual(budget.timeout(10), 10)
            self.assertEqual(budget.timeout(10, rollback=True), 10)
        with mock.patch.object(
                h.time, "monotonic",
                return_value=10.0 + h.PASS_BUDGET_S + 100.0):
            self.assertEqual(budget.timeout(10_000), 0.0)
            self.assertEqual(budget.timeout(10_000, rollback=True),
                             float(h.ROLLBACK_RESERVE_S - 100))
        with mock.patch.object(
                h.time, "monotonic", return_value=10.0 + total + 1.0):
            self.assertEqual(budget.timeout(10, rollback=True), 0.0)

    def test_run_child_timeout_kills_process_group(self):
        class FakeProc:
            pid = 4321

            def __init__(self):
                self.calls = 0

            def communicate(self, input=None, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired("x", timeout)
                return b"", b""

        fake = FakeProc()
        with mock.patch.object(h.subprocess, "Popen",
                               return_value=fake) as popen, \
                mock.patch.object(h.os, "killpg") as killpg:
            code, out, err = h.run_child(["/bin/true"], timeout=5)
        self.assertEqual((code, out, err), (124, b"", b""))
        popen.assert_called_once()
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(4321, h.signal.SIGKILL)


class NoDriftLotTest(unittest.TestCase):
    """Aucun lot #10438 quand l'automatisme réussit ; ouverture au-delà."""

    class History(cr.History):
        parents = {B: A, C: B}

        def resolve(self, prefix):
            hits = [sha for sha in (A, B, C) if sha.startswith(prefix)]
            return hits[0] if len(hits) == 1 else None

        def descends(self, ancestor, descendant):
            cursor = descendant
            while cursor:
                if cursor == ancestor:
                    return True
                cursor = self.parents.get(cursor)
            return False

        def blob_fingerprint(self, sha, path):
            return "f" * 64

    def report(self, *, release, previous, observations):
        hosts = [cr.HostEntry("ctrl", "controleur", "controleur", None)]
        return cr.build(REAL, hosts, observations, release, self.History(),
                        now=NOW, releases=previous)

    def plans(self, report):
        return cd.assess(report, BOUNDS, open_lots={}, pilot="pilote",
                         agents={"bureau": "execute"})

    def test_controller_runtime_and_adapter_up_to_date_open_no_lot(self):
        release = cr.Release(B, NOW - 3600, 10, "2.60.5")
        previous = (cr.Release(A, NOW - 7200, 9, "2.60.4"),)
        observations = {
            ("ctrl", "runtime-controleur"): cr.Observation(
                B12, "runner-tick", NOW, version="2.60.5"),
            ("ctrl", "vm-adapter"): cr.Observation(
                B12, "probe", NOW, version="2.60.5"),
        }
        plans = self.plans(self.report(
            release=release, previous=previous,
            observations=observations))
        self.assertFalse([p for p in plans if p.host == "ctrl"
                          and p.action == "create"])
        for component in ("runtime-controleur", "vm-adapter"):
            pair = next(p for p in self.report(
                release=release, previous=previous,
                observations=observations).pairs
                if p.host == "ctrl" and p.component == component)
            self.assertEqual(pair.state, dc.UP_TO_DATE, component)

    def test_failure_beyond_the_bound_opens_the_drift_lot(self):
        release = cr.Release(C, NOW - 3600, 11, "2.60.6")
        previous = (cr.Release(B, NOW - 2 * 86400, 10, "2.60.5"),
                    cr.Release(A, NOW - 3 * 86400, 9, "2.60.4"))
        observations = {
            ("ctrl", "runtime-controleur"): cr.Observation(
                A12, "runner-tick", NOW, version="2.60.4"),
            ("ctrl", "vm-adapter"): cr.Observation(
                A12, "probe", NOW, version="2.60.4"),
        }
        plans = self.plans(self.report(
            release=release, previous=previous,
            observations=observations))
        created = {(p.host, p.component) for p in plans if p.action == "create"}
        self.assertIn(("ctrl", "runtime-controleur"), created)
        self.assertIn(("ctrl", "vm-adapter"), created)


class InstallationFilesTest(unittest.TestCase):
    def test_units_install_once_and_run_the_helper(self):
        service = (ROOT / "deploy/systemd/ameesh-bureau-goal-catchup.service"
                   ).read_text()
        timer = (ROOT / "deploy/systemd/ameesh-bureau-goal-catchup.timer"
                 ).read_text()
        self.assertIn("ExecStart=/usr/local/sbin/ameesh-bureau-goal-catchup",
                      service)
        self.assertIn("EnvironmentFile=/etc/ameesh-vm-adapter/database.env",
                      service)
        self.assertIn("OnUnitInactiveSec=60s", timer)
        self.assertIn("Unit=ameesh-bureau-goal-catchup.service", timer)
        self.assertIn("TimeoutStartSec=160min", service)
        self.assertLessEqual(h.PASS_BUDGET_S + h.ROLLBACK_RESERVE_S,
                             h.SERVICE_TIMEOUT_S)
        self.assertGreater(h.RESTART_TIMEOUT, h.RUNNER_STOP_TIMEOUT_S)
        self.assertGreaterEqual(h.ROLLBACK_RESERVE_S,
                                h.RESTART_TIMEOUT + h.RETOUR_TIMEOUT)
        self.assertGreaterEqual(
            h.PASS_BUDGET_S,
            h.INSTALL_TIMEOUT + h.RESTART_TIMEOUT + h.ADAPTER_TIMEOUT
            + h.GIT_TIMEOUT + 300)
        self.assertEqual(
            h.SELF, Path("/usr/local/sbin/ameesh-bureau-goal-catchup"))


if __name__ == "__main__":
    unittest.main()
