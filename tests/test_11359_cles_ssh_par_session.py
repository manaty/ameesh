# SPDX-License-Identifier: AGPL-3.0-only
"""#11359 (part préparable de #6883) : clés authorized_keys par session.

Le générateur émet une ligne `from="…"` par session, commentée par le nom de
la session, et le vérificateur compare un authorized_keys existant à la cible :
ajouts, clé partagée à retirer en dernier, retour arrière qui la restaure.
Ces témoins couvrent la configuration (aucune clé privée, aucune injection ni
valeur de mesh), les états et les refus de transition, sans sshd ni réseau ;
l'essai réel en conteneur est `deploy/bureau/authorized-keys-sessions-dry-run.sh`.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import ipaddress
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy/bureau/authorized-keys-sessions.py"
EXAMPLE = ROOT / "deploy/bureau/authorized-keys-sessions.example.json"

_spec = importlib.util.spec_from_file_location("authorized_keys_sessions", SCRIPT)
mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mod
_spec.loader.exec_module(mod)


def make_key(seed: str, comment: str = "") -> str:
    def field(value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + value

    blob = field(b"ssh-ed25519") + field(hashlib.sha256(seed.encode()).digest())
    line = "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")
    return line + (" " + comment if comment else "")


def fingerprint(seed: str) -> str:
    blob = make_key(seed).split()[1]
    digest = hashlib.sha256(base64.b64decode(blob)).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write_config(self, data, name="config.json"):
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def valid(self, **overrides):
        session = {
            "session": "session-bg",
            "public_key": make_key("bg", "bg@example.invalid"),
            "from": ["203.0.113.10"],
        }
        session.update(overrides)
        return {"sessions": [session]}

    def test_lignes_generees_from_et_commentaire_de_session(self):
        config = mod.load_config(self.write_config({
            "sessions": [
                {"session": "session-bg",
                 "public_key": make_key("bg", "bg@example.invalid"),
                 "from": ["203.0.113.10", "2001:db8::10"]},
                {"session": "session-pc",
                 "public_key": make_key("pc"),
                 "from": "198.51.100.0/24"},
            ],
            "shared_keys": [make_key("old", "ancienne@example.invalid")],
        }))
        lines = mod.session_lines(config).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith('from="203.0.113.10,2001:db8::10" ssh-ed25519 '))
        self.assertTrue(lines[0].endswith(" ameesh-session:session-bg"))
        self.assertTrue(lines[1].startswith('from="198.51.100.0/24" ssh-ed25519 '))
        self.assertTrue(lines[1].endswith(" ameesh-session:session-pc"))
        self.assertNotIn("bg@example.invalid", lines[0])
        self.assertEqual(config.sessions[0].key.fingerprint, fingerprint("bg"))

    def test_origines_dedupliquees_et_espaces_tolerees(self):
        config = mod.load_config(self.write_config(self.valid(
            **{"from": " 203.0.113.10 , 203.0.113.10,198.51.100.20 "})))
        self.assertEqual(config.sessions[0].origins,
                         ("203.0.113.10", "198.51.100.20"))

    def test_exemple_du_depot_est_valide_et_sans_valeur_reelle(self):
        config = mod.load_config(EXAMPLE)
        self.assertEqual(len(config.sessions), 2)
        self.assertEqual(len(config.shared_keys), 1)
        documentation = [ipaddress.ip_network(net) for net in (
            "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")]
        for session in config.sessions:
            for origin in session.origins:
                network = ipaddress.ip_network(origin, strict=False)
                self.assertTrue(
                    any(network.version == net.version and network.subnet_of(net)
                        for net in documentation), origin)
        for key in [s.key for s in config.sessions] + [s.key for s in config.shared_keys]:
            self.assertIn("@example.invalid", key.comment)
        lines = mod.session_lines(config)
        self.assertNotIn("PRIVATE KEY", lines + EXAMPLE.read_text(encoding="utf-8"))

    def test_cle_privee_refusee_sans_etre_recopiee(self):
        secret = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAsecret\n-----END OPENSSH PRIVATE KEY-----"
        with self.assertRaises(mod.ConfigError) as caught:
            mod.load_config(self.write_config(self.valid(public_key=secret)))
        self.assertIn("privée", str(caught.exception))
        self.assertNotIn("AAAAsecret", str(caught.exception))
        shared = self.write_config({"sessions": [self.valid()["sessions"][0]],
                                    "shared_keys": [secret]})
        with self.assertRaises(mod.ConfigError) as caught:
            mod.load_config(shared)
        self.assertNotIn("AAAAsecret", str(caught.exception))

    def test_public_key_refuse_options_type_blob_et_injection(self):
        invalid_keys = [
            'from="203.0.113.10" ' + make_key("bg"),
            make_key("bg").replace("ssh-ed25519", "ssh-dss", 1),
            "ssh-ed25519 pas-du-base64!!",
            "ssh-ed25519 " + base64.b64encode(b"not-a-wire-blob").decode(),
            make_key("bg") + "\n" + make_key("other"),
            make_key("bg").replace("ssh-ed25519 ", "ssh-ed25519 ", 1) + "\t",
            "",
        ]
        for value in invalid_keys:
            with self.subTest(value=value[:40]):
                with self.assertRaises(mod.ConfigError):
                    mod.load_config(self.write_config(self.valid(public_key=value)))

    def test_origines_invalides_refusees(self):
        for value in ([], "", "hote.example.invalid", "*", "203.0.113.10\"",
                      "203.0.113.10, ", ["203.0.113.10\n"], ["203.0.113.10,198.51.100.20"],
                      ["fe80::1%eth0"], [42], None):
            with self.subTest(value=value):
                with self.assertRaises(mod.ConfigError):
                    mod.load_config(self.write_config(self.valid(**{"from": value})))

    def test_sessions_et_cles_dupliquees_refusees(self):
        cases = [
            {"sessions": [
                self.valid()["sessions"][0],
                self.valid(public_key=make_key("other"))["sessions"][0],
            ]},
            {"sessions": [
                self.valid()["sessions"][0],
                self.valid(session="session-pc")["sessions"][0],
            ]},
            {"sessions": [self.valid()["sessions"][0]],
             "shared_keys": [make_key("bg"), make_key("bg")]},
            {"sessions": [self.valid()["sessions"][0]],
             "shared_keys": [make_key("bg")]},
            {"sessions": [self.valid()["sessions"][0]],
             "shared_keys": [make_key("old", "ameesh-session:autre")]},
        ]
        for index, data in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(mod.ConfigError):
                    mod.load_config(self.write_config(data, f"bad{index}.json"))

    def test_champs_inconnus_et_manifeste_invalide(self):
        cases = [
            {"sessions": [self.valid()["sessions"][0]], "hote": "x"},
            {"sessions": [self.valid()["sessions"][0] | {"private_key": "x"}]},
            {"sessions": []},
            {"sessions": [self.valid()["sessions"][0] | {"session": "a:b"}]},
            {"sessions": [self.valid()["sessions"][0] | {"session": "a b"}]},
        ]
        for index, data in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(mod.ConfigError):
                    mod.load_config(self.write_config(data, f"bad{index}.json"))
        broken = self.root / "broken.json"
        broken.write_text("{", encoding="utf-8")
        with self.assertRaises(mod.ConfigError):
            mod.load_config(broken)
        with self.assertRaises(mod.ConfigError):
            mod.load_config(self.root / "absent.json")


class StateMachineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "config.json"
        self.path.write_text(json.dumps({
            "sessions": [
                {"session": "session-bg",
                 "public_key": make_key("bg", "bg@example.invalid"),
                 "from": ["203.0.113.10"]},
                {"session": "session-pc",
                 "public_key": make_key("pc", "pc@example.invalid"),
                 "from": ["198.51.100.20"]},
            ],
            "shared_keys": [make_key("old", "ancienne@example.invalid")],
        }), encoding="utf-8")
        self.config = mod.load_config(self.path)
        self.bg = self.config.sessions[0].line
        self.pc = self.config.sessions[1].line
        self.old = make_key("old", "ancienne@example.invalid")
        self.etrangere = ('command="echo ameesh-session:pas-gere",from="192.0.2.0/24" '
                          + make_key("externe", "externe@example.invalid"))
        self.original = (
            "# commentaire conservé\n"
            f"{self.old}\n"
            f"{self.etrangere}\n"
        )

    def state(self, text):
        return mod.analyze(self.config, text).state

    def test_cycle_ajout_essai_final_retour(self):
        self.assertEqual(self.state(self.original), "original")
        added = mod.render(self.config, self.original, "add")
        self.assertEqual(self.state(added), "testing")
        self.assertIn(self.bg, added.splitlines())
        self.assertIn(self.pc, added.splitlines())
        self.assertIn(self.old, added.splitlines())
        self.assertIn(self.etrangere, added.splitlines())
        self.assertEqual(added.splitlines()[:3], [
            "# commentaire conservé", self.old, self.etrangere])
        self.assertEqual(mod.render(self.config, added, "add"), added)

        final = mod.render(self.config, added, "final")
        self.assertEqual(self.state(final), "final")
        self.assertNotIn(self.old, final.splitlines())
        self.assertIn(self.bg, final.splitlines())
        self.assertIn(self.pc, final.splitlines())
        self.assertIn(self.etrangere, final.splitlines())
        self.assertEqual(mod.render(self.config, final, "final"), final)

        rollback = mod.render(self.config, final, "rollback")
        self.assertEqual(self.state(rollback), "original")
        self.assertIn(self.old, rollback.splitlines())
        self.assertNotIn(self.bg, rollback.splitlines())
        self.assertNotIn(self.pc, rollback.splitlines())
        self.assertIn(self.etrangere, rollback.splitlines())
        self.assertEqual(mod.render(self.config, rollback, "rollback"), rollback)

    def test_final_refuse_avant_les_deux_cles_de_session(self):
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, self.original, "final")
        partial = self.original + self.bg + "\n"
        self.assertEqual(self.state(partial), "partial")
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, partial, "final")
        added = mod.render(self.config, partial, "add")
        self.assertEqual(self.state(added), "testing")
        self.assertEqual(added.count(self.bg), 1)
        self.assertEqual(added.count(self.pc), 1)

    def test_cle_partagee_retiree_trop_tot_est_un_ecart(self):
        too_early = "# commentaire conservé\n" + self.etrangere + "\n" + self.bg + "\n"
        scan = mod.analyze(self.config, too_early)
        self.assertEqual(scan.state, "drift")
        self.assertIn("shared-removed-before-sessions", scan.reasons)
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, too_early, "add")
        fixed = mod.render(self.config, too_early, "rollback")
        self.assertEqual(self.state(fixed), "original")
        self.assertIn(self.old, fixed.splitlines())

    def test_ligne_de_session_modifiee_ou_dupliquee(self):
        wrong = self.original + self.bg.replace('from="203.0.113.10"',
                                                'from="203.0.113.99"') + "\n" + self.pc + "\n"
        scan = mod.analyze(self.config, wrong)
        self.assertEqual(scan.state, "drift")
        self.assertTrue(any(r.startswith("session-line-mismatch:")
                            for r in scan.reasons))
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, wrong, "final")
        repaired = mod.render(self.config, wrong, "add")
        self.assertEqual(self.state(repaired), "testing")
        self.assertEqual(repaired.count(self.bg), 1)
        self.assertNotIn("203.0.113.99", repaired)

        duplicate = self.original + self.bg + "\n" + self.bg + "\n" + self.pc + "\n"
        scan = mod.analyze(self.config, duplicate)
        self.assertEqual(scan.state, "drift")
        self.assertIn("session-duplicate:session-bg", scan.reasons)
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, duplicate, "final")
        repaired = mod.render(self.config, duplicate, "add")
        self.assertEqual(self.state(repaired), "testing")
        self.assertEqual(repaired.count(self.bg), 1)

    def test_commentaire_gere_inconnu_ou_malforme_refuse(self):
        unknown = self.original + make_key("intrus") + " ameesh-session:intrus\n"
        scan = mod.analyze(self.config, unknown)
        self.assertEqual(scan.state, "drift")
        self.assertIn("unknown-session:intrus", scan.reasons)
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, unknown, "add")
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, unknown, "final")
        rolled = mod.render(self.config, unknown, "rollback")
        self.assertEqual(self.state(rolled), "original")
        self.assertNotIn("intrus", rolled)

        malformed = self.original + "from=\"203.0.113.10\" ssh-ed25519 !!! ameesh-session:x\n"
        scan = mod.analyze(self.config, malformed)
        self.assertEqual(scan.state, "drift")
        self.assertTrue(any(r.startswith("malformed-managed-line:")
                            for r in scan.reasons))
        with self.assertRaises(mod.ConfigError):
            mod.render(self.config, malformed, "add")

    def test_cle_partagee_partiellement_retiree(self):
        path = self.root / "deux.json"
        path.write_text(json.dumps({
            "sessions": [
                {"session": "session-bg", "public_key": make_key("bg"),
                 "from": ["203.0.113.10"]},
                {"session": "session-pc", "public_key": make_key("pc"),
                 "from": ["198.51.100.20"]},
            ],
            "shared_keys": [make_key("old1", "un"), make_key("old2", "deux")],
        }), encoding="utf-8")
        config = mod.load_config(path)
        lines = mod.session_lines(config).splitlines()
        original = make_key("old1", "un") + "\n" + make_key("old2", "deux") + "\n"
        self.assertEqual(mod.analyze(config, original).state, "original")
        testing = mod.render(config, original, "add")
        self.assertEqual(mod.analyze(config, testing).state, "testing")
        partial = testing.replace(make_key("old2", "deux") + "\n", "")
        scan = mod.analyze(config, partial)
        self.assertEqual(scan.state, "drift")
        self.assertIn("shared-partial", scan.reasons)
        with self.assertRaises(mod.ConfigError):
            mod.render(config, partial, "final")
        rolled = mod.render(config, partial, "rollback")
        self.assertIn(make_key("old2", "deux"), rolled.splitlines())
        self.assertEqual(mod.analyze(config, rolled).state, "original")
        self.assertEqual(len(lines), 2)

    def test_sans_cle_partagee_configuree(self):
        path = self.root / "sans.json"
        path.write_text(json.dumps({
            "sessions": [
                {"session": "session-bg", "public_key": make_key("bg"),
                 "from": ["203.0.113.10"]},
                {"session": "session-pc", "public_key": make_key("pc"),
                 "from": ["198.51.100.20"]},
            ],
        }), encoding="utf-8")
        config = mod.load_config(path)
        self.assertEqual(mod.analyze(config, "").state, "original")
        added = mod.render(config, "", "add")
        self.assertEqual(mod.analyze(config, added).state, "final")
        rolled = mod.render(config, added, "rollback")
        self.assertEqual(rolled, "")

    def test_cle_partagee_avec_options_restauree_telle_quelle(self):
        shared = 'restrict,from="192.0.2.0/24" ' + make_key("old", "ancienne")
        path = self.root / "options.json"
        path.write_text(json.dumps({
            "sessions": [{"session": "session-bg", "public_key": make_key("bg"),
                          "from": ["203.0.113.10"]}],
            "shared_keys": [shared],
        }), encoding="utf-8")
        config = mod.load_config(path)
        added = mod.render(config, f"{shared}\n", "add")
        final = mod.render(config, added, "final")
        self.assertNotIn(shared, final)
        rollback = mod.render(config, final, "rollback")
        self.assertIn(shared, rollback.splitlines())
        self.assertEqual(mod.analyze(config, rollback).state, "original")

    def test_lignes_hors_perimetre_et_inconnues_preservees(self):
        existing = (
            "\n# ligne de commentaire\n"
            f"{self.old}\n"
            "ssh-dss AAAAB3NzaC1kc3MAAABX ancienne-cle-dss\n"
            + self.etrangere + "\n"
            + "from=\"192.0.2.0/24\" " + make_key("autre") + "\n"
        )
        added = mod.render(self.config, existing, "add")
        for line in existing.splitlines():
            self.assertIn(line, added.splitlines())


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "sessions": [
                {"session": "session-bg",
                 "public_key": make_key("bg", "bg@example.invalid"),
                 "from": ["203.0.113.10"]},
                {"session": "session-pc",
                 "public_key": make_key("pc", "pc@example.invalid"),
                 "from": ["198.51.100.20"]},
            ],
            "shared_keys": [make_key("old", "ancienne@example.invalid")],
        }), encoding="utf-8")
        self.current = self.root / "authorized_keys"
        self.current.write_text(
            make_key("old", "ancienne@example.invalid") + "\n", encoding="utf-8")

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True, text=True, timeout=20, cwd=str(ROOT))

    def test_generate_lignes_et_refus_de_phase_sans_courant(self):
        proc = self.cli("generate", "--config", str(self.config))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 2)
        self.assertIn('from="203.0.113.10"', proc.stdout)
        self.assertIn("ameesh-session:session-pc", proc.stdout)
        proc = self.cli("generate", "--config", str(self.config),
                        "--phase", "final")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_verify_json_expect_et_codes_de_sortie(self):
        proc = self.cli("verify", "--config", str(self.config),
                        "--current", str(self.current), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["state"], "original")
        self.assertEqual(report["sessions"][0]["fingerprint"], fingerprint("bg"))
        self.assertEqual(report["shared_present"], 1)
        self.assertEqual(report["add"], ["session-bg", "session-pc"])
        self.assertEqual(report["replace"], [])
        proc = self.cli("verify", "--config", str(self.config),
                        "--current", str(self.current), "--expect", "testing")
        self.assertEqual(proc.returncode, 1)
        proc = self.cli("verify", "--config", str(self.config),
                        "--current", str(self.root / "absent"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("illisible", proc.stderr)

    def test_cycle_cli_ecrit_sur_stdout_seulement(self):
        before = self.current.read_text(encoding="utf-8")
        add = self.cli("generate", "--config", str(self.config),
                       "--current", str(self.current), "--phase", "add")
        self.assertEqual(add.returncode, 0, add.stderr)
        self.assertEqual(self.current.read_text(encoding="utf-8"), before)
        added = self.root / "added"
        added.write_text(add.stdout, encoding="utf-8")
        verified = self.cli("verify", "--config", str(self.config),
                            "--current", str(added), "--expect", "testing")
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        final = self.cli("generate", "--config", str(self.config),
                         "--current", str(added), "--phase", "final")
        self.assertEqual(final.returncode, 0, final.stderr)
        self.assertNotIn("ancienne@example.invalid", final.stdout)
        self.assertNotIn("ancienne@example.invalid", final.stderr)
        final_file = self.root / "final"
        final_file.write_text(final.stdout, encoding="utf-8")
        verified = self.cli("verify", "--config", str(self.config),
                            "--current", str(final_file), "--expect", "final")
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        rollback = self.cli("generate", "--config", str(self.config),
                            "--current", str(final_file), "--phase", "rollback")
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        rollback_file = self.root / "rollback"
        rollback_file.write_text(rollback.stdout, encoding="utf-8")
        verified = self.cli("verify", "--config", str(self.config),
                            "--current", str(rollback_file),
                            "--expect", "rollback")
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

    def test_refus_avant_les_deux_cles_et_sortie_vide(self):
        early = self.root / "early"
        early.write_text("", encoding="utf-8")
        proc = self.cli("generate", "--config", str(self.config),
                        "--current", str(early), "--phase", "final")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("clés de session", proc.stderr)

    def test_fingerprints_sans_materiau_de_cle(self):
        proc = self.cli("fingerprints", "--config", str(self.config))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(fingerprint("bg"), proc.stdout)
        self.assertIn(fingerprint("pc"), proc.stdout)
        self.assertIn("from=203.0.113.10", proc.stdout)
        self.assertNotIn(make_key("bg").split()[1], proc.stdout)
        self.assertNotIn(make_key("old").split()[1], proc.stdout)


if __name__ == "__main__":
    unittest.main()
