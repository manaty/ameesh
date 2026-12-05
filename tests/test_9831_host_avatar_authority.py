# SPDX-License-Identifier: AGPL-3.0-only
"""#9831 : l'avatar d'un humain exécute les gestes d'un cycle d'hôte.

Le bureau est l'avatar de `human:smichea` (bloc `avatar` de sa fiche) et le
canon §10 lui confie les opérations autorisées. Il pouvait préparer un cycle
VM mais `hosts --hold` et `host drain` le refusaient, alors que mesh-design
avait dû poser les deux à sa place (#9721).

L'autorité reste générique : aucun nom d'avatar n'entre dans le cœur, seule
la fiche du canon décide. Elle n'est ouverte qu'aux gestes d'exploitation
d'hôte qui la demandent (`avatar=True`) ; un agent ordinaire reste refusé et
les autres corrections ne changent pas.
"""
from __future__ import annotations

import dataclasses
import os
import shutil
import tempfile
from unittest import mock

from ameesh import identity, registry, work

from .support import PgTestCase, REPO


def _avatar_canon(root: str) -> None:
    """Le canon d'exemple, avec une fiche Agent porteuse d'un bloc avatar."""
    shutil.copytree(os.path.join(REPO, "examples", "canon"), root,
                    dirs_exist_ok=True)
    path = os.path.join(root, "agents", "ouvrier.md")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    text = text.replace(
        "credential_mode: api-key\n",
        "credential_mode: api-key\nreleve: preference\n"
        "avatar:\n  conversation: portable\n")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class HostAvatarAuthorityTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.execute("TRUNCATE host_lifecycle, host_holds, host_hold_events CASCADE")
        root = tempfile.mkdtemp(prefix="test-9831-canon-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        _avatar_canon(root)
        self.cfg = dataclasses.replace(self.cfg, canon=root, canon_ref="",
                                       canon_untrusted=True)
        self.cli_env = self.env(AGENT_MAIL_NAME="ouvrier",
                                AMEESH_CANON=root, AMEESH_CANON_UNTRUSTED="1")
        registry.upsert(self.db, "ouvrier", harness="deepseek", host="source",
                        mode="externe")
        registry.upsert(self.db, "pc1", harness="deepseek", host="source",
                        mode="execute")

    def test_the_avatar_is_accepted_only_by_the_gestures_that_ask_for_it(self) -> None:
        binding = identity.Binding(name="ouvrier", source="session", ok=True)
        with mock.patch.object(identity, "resolve_binding", return_value=binding):
            with self.assertRaises(work.WorkError):
                work.corrector(self.cfg, self.db)
            self.assertEqual(work.corrector(self.cfg, self.db, avatar=True),
                             "ouvrier")

    def test_an_ordinary_agent_is_still_refused(self) -> None:
        binding = identity.Binding(name="pc1", source="session", ok=True)
        with mock.patch.object(identity, "resolve_binding", return_value=binding):
            with self.assertRaises(work.WorkError):
                work.corrector(self.cfg, self.db, avatar=True)

    def test_the_avatar_runs_the_whole_host_cycle(self) -> None:
        proc = self.mesh("hosts", "source", "--hold", "--until", "2h",
                         "--reason", "cycle", env=self.cli_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("host source on hold", proc.stdout)

        proc = self.mesh("host", "drain", "source", "--for", "2h",
                         env=self.cli_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        control = self.db.query(
            "SELECT mode, actor FROM host_lifecycle WHERE host='source'")[0]
        self.assertEqual((control["mode"], control["actor"]), ("draining",
                                                                "ouvrier"))

        proc = self.mesh("host", "undrain", "source", env=self.cli_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        proc = self.mesh("hosts", "source", "--release", env=self.cli_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("hold lifted", proc.stdout)

    def test_an_ordinary_agent_cannot_drain(self) -> None:
        env = self.env(AGENT_MAIL_NAME="pc1", AMEESH_CANON=self.cli_env["AMEESH_CANON"],
                       AMEESH_CANON_UNTRUSTED="1")
        proc = self.mesh("host", "drain", "source", env=env)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("pc1 is neither", proc.stdout)
        self.assertFalse(self.db.query(
            "SELECT 1 FROM host_lifecycle WHERE host='source'"))
