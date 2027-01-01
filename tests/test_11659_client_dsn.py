# SPDX-License-Identifier: AGPL-3.0-only
"""#11659 — `ameesh db client-dsn` : contrôle et mise en conformité à blanc.

Un HOME jetable reproduit AG2 avant le geste du bureau du 31/12 (#8556) :
`runner-profiles/critiques.json` en DSN mono-hôte, `.pgpass` avec la seule
ligne du hub. Le contrôle le dit non conforme sans lire de mot de passe ;
`--apply` refait le geste (copie datée, écriture atomique, 0600) et le
contrôle suivant sort conforme. Aucune base, aucun service.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone

from ameesh import client_dsn, dsn as dsn_mod

HOSTS = ["10.78.0.10", "10.78.0.11", "10.78.0.12"]
ARG = ",".join(HOSTS)
SECRET = "s3cr:et\\x"   # un « : » échappé et une barre oblique dans le secret
MONO = "postgresql://ameesh@10.78.0.10:5432/ameesh?sslmode=require&sslnegotiation=direct"
SOCKET = ("user=ameesh dbname=ameesh host=/home/x/.local/state/pgbouncer/socket "
          "port=6432 sslmode=disable password=''")


def _run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = client_dsn.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class DsnHelpersTest(unittest.TestCase):
    def test_with_hosts_uri_keeps_everything_else(self):
        new = dsn_mod.with_hosts(MONO, HOSTS)
        self.assertEqual(new, "postgresql://ameesh@10.78.0.10:5432,10.78.0.11:5432,"
                              "10.78.0.12:5432/ameesh?sslmode=require&sslnegotiation=direct")
        self.assertEqual(dsn_mod.endpoints(new), [(h, "5432") for h in HOSTS])

    def test_with_hosts_keywords(self):
        new = dsn_mod.with_hosts("host=10.78.0.10 port=5432 dbname=ameesh user=ameesh", HOSTS)
        self.assertEqual(new, "host=%s port=5432 dbname=ameesh user=ameesh" % ARG)

    def test_with_hosts_refuses_what_it_cannot_rewrite(self):
        for dsn in ("service=grappe", "hostaddr=10.78.0.10 dbname=a",
                    "postgresql://u@a:5432,b:5433/db", "postgresql:///db?host=a",
                    "ameesh"):
            with self.subTest(dsn=dsn), self.assertRaises(dsn_mod.DsnError):
                dsn_mod.with_hosts(dsn, HOSTS)

    def test_connection_value_and_endpoints(self):
        self.assertEqual(dsn_mod.connection_value(MONO, "user"), "ameesh")
        self.assertEqual(dsn_mod.connection_value(MONO, "dbname"), "ameesh")
        self.assertIsNone(dsn_mod.connection_value(MONO, "target_session_attrs"))
        self.assertEqual(dsn_mod.endpoints("postgresql://u@[::1]:6000,h/db"),
                         [("::1", "6000"), ("h", "")])
        self.assertEqual(dsn_mod.endpoints("host=a,b port=1"), [("a", "1"), ("b", "1")])
        with self.assertRaises(dsn_mod.DsnError):
            dsn_mod.endpoints("host=a,b,c port=1,2")

    def test_pgpass_fields_never_reach_the_secret(self):
        self.assertEqual(client_dsn.pgpass_fields("h\\:6:5432:db:u:%s\n" % SECRET),
                         ["h:6", "5432", "db", "u"])
        self.assertIsNone(client_dsn.pgpass_fields("# comment"))
        self.assertIsNone(client_dsn.pgpass_fields("h:5432:db\n"))


class ClientDsnTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.profiles = os.path.join(self.home, ".config", "ameesh", "runner-profiles")
        os.makedirs(self.profiles)
        self.critiques = os.path.join(self.profiles, "critiques.json")
        self.config = os.path.join(self.home, ".config", "ameesh", "config.json")
        self.pgpass = os.path.join(self.home, ".pgpass")
        # l'état d'AG2 avant le geste du 31/12
        self._write(self.config, json.dumps({"dsn": SOCKET, "host": "ag2"}))
        self.critiques_text = ('{\n  "inherit": true,\n  "dsn": %s,\n  "train": {"mode": "active"}\n}\n'
                               % json.dumps(MONO))
        self._write(self.critiques, self.critiques_text)
        self.pgpass_text = ("127.0.0.1:55432:agent_mesh:agent_mesh:autre\n"
                            "10.78.0.10:5432:ameesh:ameesh:%s\n" % SECRET)
        self._write(self.pgpass, self.pgpass_text)

    def _write(self, path, text, mode=0o600):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, mode)

    def _read(self, path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_before_the_gesture_is_non_conforming_and_silent_on_secrets(self):
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 1)
        self.assertIn("NON-CONFORMING", out)
        self.assertIn("missing hosts: 10.78.0.11,10.78.0.12", out)
        self.assertIn("target_session_attrs=(unset)", out)
        self.assertIn("10.78.0.10 x1, 10.78.0.11 x0, 10.78.0.12 x0", out)
        self.assertIn("not-concerned", out)   # la socket du pool local
        self.assertNotIn("s3cr", out)
        code, out, _err = _run("--hosts", ARG, "--home", self.home, "--json")
        report = json.loads(out)
        self.assertEqual(report["schema"], client_dsn.SCHEMA)
        self.assertFalse(report["conforming"])
        self.assertNotIn("s3cr", out)
        self.assertEqual(report["pgpass"]["entries"], {HOSTS[0]: 1, HOSTS[1]: 0, HOSTS[2]: 0})
        # la lecture seule n'a rien écrit
        self.assertEqual(self._read(self.critiques), self.critiques_text)
        self.assertEqual(self._read(self.pgpass), self.pgpass_text)

    def test_apply_redoes_the_bureau_gesture(self):
        now = datetime(2026, 12, 31, 20, 9, 35, tzinfo=timezone.utc)
        report, state = client_dsn.check(self.home, HOSTS, self.pgpass)
        done = client_dsn.apply(report, state, HOSTS, "8556", now=now)
        self.assertEqual(len(done), 2)
        self.assertNotIn("s3cr", "\n".join(done))
        suffix = ".avant-8556-20261231T200935Z"
        self.assertEqual(self._read(self.critiques + suffix), self.critiques_text)
        self.assertEqual(self._read(self.pgpass + suffix), self.pgpass_text)
        for path in (self.critiques, self.pgpass, self.critiques + suffix, self.pgpass + suffix):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)
        # le reste du JSON, octet pour octet
        new_dsn = json.loads(self._read(self.critiques))["dsn"]
        self.assertEqual(self._read(self.critiques),
                         self.critiques_text.replace(json.dumps(MONO), json.dumps(new_dsn)))
        self.assertEqual(dsn_mod.hosts(new_dsn), HOSTS)
        self.assertEqual(dsn_mod.connection_value(new_dsn, "target_session_attrs"), "read-write")
        self.assertIn("sslnegotiation=direct", new_dsn)
        # .pgpass : les lignes ajoutées recopient le secret du hub, hôte changé
        self.assertEqual(self._read(self.pgpass), self.pgpass_text
                         + "10.78.0.11:5432:ameesh:ameesh:%s\n" % SECRET
                         + "10.78.0.12:5432:ameesh:ameesh:%s\n" % SECRET)
        # ni fichier temporaire laissé, ni autre fichier touché
        self.assertEqual(sorted(os.listdir(self.profiles)),
                         ["critiques.json", "critiques.json" + suffix])
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 0, out)
        self.assertIn(": conforming", out)
        # une seconde passe n'écrit rien
        code, out, _err = _run("--hosts", ARG, "--home", self.home, "--apply", "--lot", "8556")
        self.assertEqual(code, 0)
        self.assertNotIn("applied:", out)

    def test_apply_from_the_command_line(self):
        code, out, err = _run("--hosts", ARG, "--home", self.home, "--apply", "--lot", "8556")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.count("applied: "), 2)
        self.assertIn(": conforming", out)

    def test_apply_needs_a_lot(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            client_dsn.main(["--hosts", ARG, "--home", self.home, "--apply"])

    def test_host_without_profile_pgpass_only(self):
        # AG3 : pas de critiques.json, .pgpass seulement
        os.unlink(self.critiques)
        code, out, _err = _run("--hosts", ARG, "--home", self.home, "--apply", "--lot", "8556")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("applied: "), 1)
        self.assertIn("x1, 10.78.0.11 x1, 10.78.0.12 x1", out)

    def test_hub_not_first_is_reported(self):
        self._write(self.critiques, json.dumps({"dsn": dsn_mod.primary(
            dsn_mod.with_hosts(MONO, [HOSTS[1], HOSTS[0], HOSTS[2]]), {})}))
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 1)
        self.assertIn("hub 10.78.0.10 not first", out)

    def test_group_readable_pgpass_is_non_conforming(self):
        os.chmod(self.pgpass, 0o644)
        os.unlink(self.critiques)
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 1)
        self.assertIn("mode 0644", out)

    def _assert_refused_untouched(self):
        code, _out, err = _run("--hosts", ARG, "--home", self.home, "--apply", "--lot", "8556")
        self.assertEqual(code, 2)
        self.assertIn("nothing written", err)
        self.assertEqual(self._read(self.pgpass), self.pgpass_text)
        self.assertEqual(self._read(self.critiques), self.critiques_text)
        self.assertEqual(sorted(os.listdir(self.profiles)), ["critiques.json"])
        self.assertEqual(sorted(p for p in os.listdir(self.home) if p.startswith(".pgpass")),
                         [".pgpass"])

    def test_service_dsn_is_non_conforming_and_refused(self):
        self._write(self.config, json.dumps({"dsn": "service=grappe dbname=ameesh"}))
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 1)
        self.assertIn("service DSN", out)
        self._assert_refused_untouched()

    def test_non_conforming_amont_blocks_apply(self):
        amont = os.path.join(self.home, ".config", "pgbouncer", "amont.dsn")
        os.makedirs(os.path.dirname(amont))
        self._write(amont, "host=10.78.0.10 dbname=ameesh user=ameesh\n")
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 1)
        self.assertIn("amont.dsn: nonconforming", out)
        self._assert_refused_untouched()

    def test_nothing_written_when_a_line_has_no_model(self):
        # aucune ligne du hub pour ce port/base/utilisateur : rien à recopier
        self._write(self.pgpass, "127.0.0.1:55432:agent_mesh:agent_mesh:autre\n")
        code, _out, err = _run("--hosts", ARG, "--home", self.home, "--apply", "--lot", "8556")
        self.assertEqual(code, 2)
        self.assertIn("nothing written", err)
        self.assertEqual(self._read(self.critiques), self.critiques_text)
        self.assertEqual(sorted(os.listdir(self.profiles)), ["critiques.json"])

    def test_check_never_materializes_the_password(self):
        # la lecture elle-même : tout octet rendu comme objet (read) est noté ;
        # le reste de la ligne ne passe que par readinto dans un tampon réécrit
        self._write(self.pgpass, self.pgpass_text
                    + "# commentaire:a:b:c:%s\n\n10.78.0.11:5432:ameesh:ameesh:%s" % (SECRET, SECRET))
        seen = bytearray()
        real = client_dsn._open_pgpass

        class Spy:
            def __init__(self, fh):
                self.fh = fh
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                self.fh.close()
            def read(self, n):
                data = self.fh.read(n)
                seen.extend(data)
                return data
            def readinto(self, buf):
                return self.fh.readinto(buf)
            def seek(self, offset, whence):
                return self.fh.seek(offset, whence)

        client_dsn._open_pgpass = lambda path: Spy(real(path))
        self.addCleanup(setattr, client_dsn, "_open_pgpass", real)
        info, parsed = client_dsn._read_pgpass(self.pgpass)
        self.assertEqual(parsed, [(["127.0.0.1", "55432", "agent_mesh", "agent_mesh"], 0),
                                  (["10.78.0.10", "5432", "ameesh", "ameesh"], 1),
                                  (["10.78.0.11", "5432", "ameesh", "ameesh"], 4)])
        self.assertNotIn(b"s3cr", bytes(seen))
        self.assertNotIn(b"autre", bytes(seen))
        self.assertEqual(info["state"], "present")

    def test_check_keeps_no_raw_line(self):
        # le contrôle ne garde que les quatre champs et un numéro de ligne
        info, parsed = client_dsn._read_pgpass(self.pgpass)
        self.assertNotIn("s3cr", repr((info, parsed)))
        report, state = client_dsn.check(self.home, HOSTS, self.pgpass)
        self.assertNotIn("s3cr", repr((report, state)))
        self.assertEqual(state["additions"][0][0], 1)   # la ligne du hub

    def test_apply_refuses_a_pgpass_changed_since_the_check(self):
        report, state = client_dsn.check(self.home, HOSTS, self.pgpass)
        self._write(self.pgpass, "10.78.0.10:5432:ameesh:ameesh:%s\n" % SECRET)
        with self.assertRaises(client_dsn.Refused):
            client_dsn.apply(report, state, HOSTS, "8556")
        self.assertEqual(sorted(os.listdir(self.profiles)), ["critiques.json"])

    def test_empty_home_is_not_conforming(self):
        with tempfile.TemporaryDirectory() as empty:
            code, out, _err = _run("--hosts", ARG, "--home", empty, "--json")
            self.assertEqual(code, 1, out)
            report = json.loads(out)
            self.assertFalse(report["conforming"])
            self.assertEqual(report["pgpass"]["state"], "absent")
            code, _out, err = _run("--hosts", ARG, "--home", empty, "--apply", "--lot", "8556")
            self.assertEqual(code, 2)
            self.assertIn("nothing written", err)
            self.assertEqual(os.listdir(empty), [])

    def test_pgpass_without_cluster_entry_is_not_conforming(self):
        os.unlink(self.critiques)
        self._write(self.pgpass, "127.0.0.1:55432:agent_mesh:agent_mesh:autre\n")
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 1, out)
        self.assertIn("no entry for hub 10.78.0.10", out)

    def test_wildcard_entry_covers_every_host(self):
        self._write(self.pgpass, "*:5432:ameesh:ameesh:%s\n" % SECRET)
        self._write(self.critiques, json.dumps({"dsn": client_dsn.fixed_dsn(MONO, HOSTS)}))
        code, out, _err = _run("--hosts", ARG, "--home", self.home)
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
