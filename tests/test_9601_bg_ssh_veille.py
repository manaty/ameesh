# SPDX-License-Identifier: AGPL-3.0-only
"""Vérifie le filtre BG avant toute activation du pair WireGuard."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy/serveur/ameesh-bg-peer.sh"


class BgSshVeilleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.flag = root / "ssh-veille"
        pub = root / "bureau-goal.pub"
        pub.write_text("A" * 43 + "=\n")
        self.script = root / "peer.sh"
        self.script.write_text(SCRIPT.read_text().replace(
            "/etc/ameesh-bg-peer/bureau-goal.pub", str(pub)).replace(
            "/etc/ameesh-bg-peer/ssh-veille", str(self.flag)))
        bin_dir = root / "bin"
        bin_dir.mkdir()
        self.log = root / "log"
        (bin_dir / "iptables").write_text('''#!/bin/bash
shift 2
case "$1" in
  -A) if [ "$2" = BG-IN ]; then
    shift 2
    if [ "$1" = -d ]; then printf '%s\\n' "-A BG-IN -d $2 -p tcp -m tcp --dport $6 -j ACCEPT" >> "$RULES"; else echo '-A BG-IN -j DROP' >> "$RULES"; fi
  fi ;;
  -F) : > "$RULES" ;;
  -S) if [ "${2:-}" = BG-IN ]; then echo '-N BG-IN'; cat "$RULES"; [ "${CORRUPT:-0}" = 0 ] || echo '-A BG-IN -j ACCEPT'; fi ;;
  -C) exit 0 ;;
esac
exit 0
''')
        (bin_dir / "wg").write_text('''#!/bin/bash
echo "$*" >> "$LOG"
if [ "$1" = show ] && [ -f "$ADDED" ]; then printf '%s 10.77.0.6/32\\n' "$(printf 'A%.0s' {1..43})="; fi
if [ "$1" = set ]; then touch "$ADDED"; fi
''')
        for p in bin_dir.iterdir():
            p.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "LOG": str(self.log),
                    "RULES": str(root / "rules"), "ADDED": str(root / "added")}

    def run_peer(self, action, **env):
        return subprocess.run(["bash", str(self.script), action], text=True,
                              capture_output=True, env={**self.env, **env}, timeout=10)

    def test_expected_rules_and_status_in_both_modes(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                if enabled:
                    self.flag.touch()
                result = self.run_peer("start")
                self.assertEqual(result.returncode, 0, result.stderr)
                rules = Path(self.env["RULES"]).read_text().splitlines()
                expected = ["-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 5432 -j ACCEPT"]
                if enabled:
                    expected.append("-A BG-IN -d 10.77.0.1/32 -p tcp -m tcp --dport 22 -j ACCEPT")
                self.assertEqual(rules, expected + ["-A BG-IN -j DROP"])
                status = self.run_peer("status")
                self.assertIn("ssh-veille : activé" if enabled else "ssh-veille : désactivé", status.stdout)
                Path(self.env["ADDED"]).unlink()

    def test_unexpected_chain_never_adds_peer_in_either_mode(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                if enabled:
                    self.flag.touch()
                result = self.run_peer("start", CORRUPT="1")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("STOP : BG-IN inattendue", result.stderr)
                self.assertFalse(Path(self.env["ADDED"]).exists())
