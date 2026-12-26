# SPDX-License-Identifier: AGPL-3.0-only
"""#11176 — gabarit de la veille GitHub utilisable par un compte sans home.

Le gabarit `deploy/systemd/ameesh-github-watch.service` se pose sous le compte
opérateur sans home `ameesh-vmadapter`, jamais un compte d'agent, avec
`ProtectHome=yes`. L'état et le cache du passage `notify --once --only
github-watch` restent dans `StateDirectory`/`CacheDirectory` ; aucun chemin
n'est sous le home d'un compte.
"""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ameesh import config, notify

from .support import REPO

SERVICE = Path(REPO) / "deploy/systemd/ameesh-github-watch.service"
README = Path(REPO) / "deploy/vm-adapter/README.md"
STATE = "/var/lib/ameesh-github-watch"
CACHE = "/var/cache/ameesh-github-watch"


def active_lines(text: str) -> list[str]:
    """Directives de l'unité, sans commentaires ni en-têtes de section."""
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith(("#", ";", "["))]


def section(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin:text.index(end, begin)]


class GabaritSansHomeTest(unittest.TestCase):
    def test_user_is_operator_placeholder_never_an_agent_account(self):
        unit = SERVICE.read_text(encoding="utf-8")
        users = re.findall(r"(?m)^User=(\S+)\s*$", unit)
        self.assertEqual(users, ["REPLACE_WITH_EXISTING_OPERATOR_ACCOUNT"])
        # La pose de la partie B met le compte opérateur sans home du worker.
        installed = unit.replace("REPLACE_WITH_EXISTING_OPERATOR_ACCOUNT",
                                 "ameesh-vmadapter")
        user = re.search(r"(?m)^User=(\S+)\s*$", installed).group(1)
        self.assertEqual(user, "ameesh-vmadapter")
        self.assertNotRegex(user, r"(?i)agent|root")
        for forbidden in ("agent", "root", "mty-", "runner-"):
            self.assertNotRegex(unit, r"(?m)^User=%s\S*\s*$" % re.escape(forbidden))

    def test_unit_declares_state_cache_home_and_protects_home(self):
        lines = active_lines(SERVICE.read_text(encoding="utf-8"))
        for expected in (
                "StateDirectory=ameesh-github-watch",
                "StateDirectoryMode=0700",
                "CacheDirectory=ameesh-github-watch",
                "CacheDirectoryMode=0700",
                "Environment=HOME=%s" % STATE,
                "Environment=XDG_CACHE_HOME=%s" % CACHE,
                "Environment=PYTHONDONTWRITEBYTECODE=1",
                "ProtectHome=yes",
                "PrivateTmp=yes"):
            self.assertIn(expected, lines)
        self.assertNotIn("ProtectHome=read-only", lines)
        self.assertNotIn("ProtectHome=no", lines)

    def test_no_path_under_a_home_in_the_template_or_watch_readme(self):
        unit = SERVICE.read_text(encoding="utf-8")
        self.assertNotRegex(unit, r"/home/|/root/|%h")
        readme = section(README.read_text(encoding="utf-8"),
                         "### Veille GitHub au repos", "## Commandes par VM")
        self.assertNotRegex(readme, r"/home/|/root/|%h")
        self.assertIn("ameesh-vmadapter", readme)
        self.assertIn("jamais", readme)
        self.assertIn("compte d'agent", readme)
        self.assertIn("StateDirectory=ameesh-github-watch", readme)
        self.assertIn("CacheDirectory=ameesh-github-watch", readme)
        self.assertIn("ProtectHome=yes", readme)

    def _unit_cfg(self, tmp: str):
        home = os.path.join(tmp, "home")
        os.makedirs(home)
        cfg_file = os.path.join(tmp, "config.json")
        Path(cfg_file).write_text("{}", encoding="utf-8")
        return home, cfg_file

    def test_state_and_thread_paths_fall_under_the_unit_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg_file = self._unit_cfg(tmp)
            with mock.patch.dict(os.environ,
                                 {"HOME": home, "AMEESH_CONFIG": cfg_file}):
                for key in ("AMEESH_STATE", "AGENT_MESH_STATE", "AMEESH_THREADS",
                            "AMEESH_CANON", "AMEESH_CANONS"):
                    os.environ.pop(key, None)
                cfg = config.load()
            prefix = os.path.join(home, ".local", "state", "ameesh")
            self.assertEqual(cfg.state_dir, prefix)
            self.assertEqual(cfg.threads_root, os.path.join(prefix, "fils"))
            self.assertTrue(notify.state_path(cfg).startswith(prefix + os.sep))
            self.assertTrue(notify.liveness_path(cfg).startswith(prefix + os.sep))

    def test_only_github_watch_writes_no_notify_state_or_lock(self):
        # Sans la passe `alerts`, `--once --only github-watch` ne pose ni
        # state.json, ni verrou, ni preuve de vie : seuls l'état (cache/fils)
        # et la base sont écrits pendant le passage réel.
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg_file = self._unit_cfg(tmp)
            with mock.patch.dict(os.environ,
                                 {"HOME": home, "AMEESH_CONFIG": cfg_file}):
                for key in ("AMEESH_STATE", "AGENT_MESH_STATE", "AMEESH_THREADS",
                            "AMEESH_CANON", "AMEESH_CANONS"):
                    os.environ.pop(key, None)
                cfg = config.load()
                args = notify.build_parser().parse_args(
                    ["--once", "--only", "github-watch"])
                fake = mock.Mock()
                fake.query.return_value = []
                fake.run_pass = mock.Mock(return_value=[])
                with mock.patch.object(notify, "Notifier", return_value=fake), \
                        mock.patch.object(notify.db_mod, "connect",
                                          return_value=fake), \
                        mock.patch.object(notify.db_mod, "require_schema"), \
                        mock.patch.object(notify.migrations,
                                          "require_compatible_writer"):
                    self.assertEqual(
                        notify.cmd_notify(cfg, notify.NotifyConfig(), args), 0)
            self.assertEqual(list(Path(home).rglob("*")), [],
                             "nothing may be written under the unit home "
                             "by the notify shell alone")


if __name__ == "__main__":
    unittest.main()
