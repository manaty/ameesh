# SPDX-License-Identifier: AGPL-3.0-only
"""#10793 — keepalives TCP côté serveur dans chaque session d'ameesh.

Le 18/12 sur le mesh d'un client, un poste a redémarré sans fermer ses sockets : le
serveur a gardé ses six sessions (défaut `tcp_keepalives_idle = 7200`), le
rôle de l'hôte (`rolconnlimit 12`) était plein et `ameesh attach`
refusait (`too many connections for role`). Ces témoins couvrent la pose des
réglages au démarrage de session (base distante seulement, jamais vers le pool
local) et la lecture du doctor. Le moissonnage réel d'un client coupé a été
vérifié à la main sur PostgreSQL 17 (session partie en ~2 min, témoin sans
réglage resté).
"""
from __future__ import annotations

import unittest

from ameesh import config as config_mod
from ameesh import db as db_mod
from ameesh import hostcheck

KEEPALIVES = ("-c tcp_keepalives_idle=60 -c tcp_keepalives_interval=10"
              " -c tcp_keepalives_count=6")


def cfg(dsn, **kw):
    return config_mod.Config(dsn=dsn, schema="public", statement_timeout_ms=0, **kw)


class StartupOptionsTest(unittest.TestCase):
    def test_remote_base_gets_the_server_keepalives_before_jit(self):
        options = db_mod.startup_options(
            cfg("host=db.example.net port=5432 dbname=postgres user=mesh_host_pc"))
        self.assertEqual(options, KEEPALIVES + " -c jit=off")

    def test_the_user_options_stay_first_and_jit_last(self):
        options = db_mod.startup_options(cfg("postgresql://u@db.example/x"),
                                         "-c work_mem=8MB")
        self.assertTrue(options.startswith("-c work_mem=8MB " + KEEPALIVES), options)
        self.assertTrue(options.endswith("-c jit=off"), options)

    def test_multi_host_dsn_is_remote_if_one_host_is(self):
        self.assertIn("tcp_keepalives_idle=60", db_mod.startup_options(
            cfg("host=127.0.0.1,10.78.0.11 dbname=ameesh")))

    def test_the_local_pool_and_loopback_get_nothing(self):
        # #3745 : le pool PgBouncer refuse un `-c` qu'il ne suit pas
        for dsn in ("host=/home/u/.local/state/pgbouncer/socket port=6432 dbname=ameesh",
                    "postgresql://u@127.0.0.1:6432/ameesh",
                    "postgresql://u@localhost/ameesh"):
            self.assertEqual(db_mod.startup_options(cfg(dsn)), "-c jit=off", dsn)

    def test_explicit_switch_wins_over_the_automatic_choice(self):
        self.assertEqual(db_mod.startup_options(
            cfg("postgresql://u@db.example/x", server_keepalives=False)), "-c jit=off")
        self.assertIn("tcp_keepalives_count=6", db_mod.startup_options(
            cfg("postgresql://u@127.0.0.1/x", server_keepalives=True)))

    def test_environment_switch(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"AMEESH_SERVER_KEEPALIVES": "0"}):
            loaded = config_mod.load()
        self.assertIs(loaded.server_keepalives, False)
        with mock.patch.dict(os.environ, {"AMEESH_SERVER_KEEPALIVES": "peut-être"}):
            with self.assertRaises(SystemExit):
                config_mod.load()


class RemoteDetectionTest(unittest.TestCase):
    """B des relecteurs (gel c379b3f4) : un service libpq et `hostaddr` /
    `PGHOSTADDR` sont lus comme libpq les lit, chaque paramètre venant de la
    DSN, sinon du service, sinon de l'environnement."""

    def setUp(self):
        import os
        import tempfile
        from unittest import mock
        self.dir = tempfile.mkdtemp(prefix="t10793-")
        self.service_file = os.path.join(self.dir, "pg_service.conf")
        with open(self.service_file, "w", encoding="utf-8") as handle:
            handle.write("# services\n[pool]\nhost=/run/pgbouncer\nport=6432\n\n"
                         "[mesh]\nhost=db.example.net\ndbname=ameesh\n\n"
                         "[byaddr]\nhostaddr=10.78.0.11\n")
        patcher = mock.patch.dict(os.environ, {"PGSERVICEFILE": self.service_file,
                                               "PGSYSCONFDIR": self.dir})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE"):
            os.environ.pop(name, None)
        self.addCleanup(__import__("shutil").rmtree, self.dir, True)

    def remote(self, dsn, **env):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, env):
            return db_mod.is_remote(cfg(dsn))

    def test_a_service_is_resolved_through_the_service_file(self):
        self.assertTrue(self.remote("service=mesh"))
        self.assertTrue(self.remote("postgresql:///ameesh?service=mesh"))
        self.assertFalse(self.remote("service=pool"))
        self.assertTrue(self.remote("service=byaddr"))
        self.assertTrue(self.remote("", PGSERVICE="mesh"))
        self.assertFalse(self.remote("", PGSERVICE="pool"))

    def test_the_dsn_wins_over_the_service(self):
        self.assertFalse(self.remote("service=mesh host=/run/pgbouncer"))
        self.assertTrue(self.remote("service=pool host=db.example.net"))

    def test_hostaddr_is_the_address_actually_joined(self):
        self.assertTrue(self.remote("dbname=ameesh", PGHOSTADDR="10.78.0.11"))
        self.assertTrue(self.remote("host=localhost dbname=ameesh",
                                    PGHOSTADDR="10.78.0.11"))
        self.assertFalse(self.remote("host=db.example.net hostaddr=127.0.0.1"))
        self.assertTrue(self.remote("postgresql://u@localhost/x?hostaddr=10.0.0.5"))

    def test_an_unknown_service_or_nothing_stays_local(self):
        self.assertFalse(self.remote("service=absent"))
        self.assertFalse(self.remote("dbname=ameesh"))

    def test_the_service_gets_the_keepalives_in_the_startup_packet(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"PGSERVICE": "mesh"}):
            self.assertEqual(db_mod.startup_options(cfg("")), KEEPALIVES + " -c jit=off")


class _Db:
    def __init__(self, session=(0, 0, 0), source="default", rolconfig=None,
                 local_socket=False, db_config=None, role_db_config=None,
                 host_role=None):
        names = ("tcp_keepalives_idle", "tcp_keepalives_interval",
                 "tcp_keepalives_count")
        self.sql = ""
        self.rows = [{"role": "mesh_host_pc", "local_socket": local_socket,
                      "rolconfig": rolconfig, "db_config": db_config,
                      "role_db_config": role_db_config, "host_role": host_role,
                      "name": name,
                      "setting": str(value), "source": source}
                     for name, value in zip(names, session)]

    def query(self, sql, params=()):
        self.sql = sql
        return self.rows


ROLE_OK = ["tcp_keepalives_idle=60", "tcp_keepalives_interval=10",
           "tcp_keepalives_count=6"]


class DoctorLinesTest(unittest.TestCase):
    def test_defaults_warn_with_the_self_service_gestures(self):
        lines = hostcheck.tcp_keepalive_lines(_Db())
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(lines[0].startswith("warning"), lines)
        self.assertIn("~7875s", lines[0])
        self.assertTrue(lines[1].startswith("warning"), lines)
        self.assertIn('role "mesh_host_pc"', lines[1])
        self.assertIn("admin gesture: deploy/sql/role-host-keepalives.sql", lines[1])
        for fix in ROLE_OK:
            name, _, value = fix.partition("=")
            self.assertIn("ALTER ROLE CURRENT_USER SET %s = %s" % (name, value),
                          lines[1])

    def test_role_defaults_are_read_at_every_pg_db_role_setting_level(self):
        # base, rôle, rôle dans la base : le plus précis gagne
        db = _Db((60, 10, 6), "user", rolconfig=["tcp_keepalives_idle=600"],
                 db_config=["tcp_keepalives_count=6", "tcp_keepalives_idle=7200"],
                 role_db_config=["tcp_keepalives_idle=60",
                                 "tcp_keepalives_interval=10"])
        self.assertEqual(hostcheck.tcp_keepalive_lines(db)[1],
                         "keepalive  : role default 120s")
        self.assertIn("pg_db_role_setting", db.sql)
        overridden = _Db((60, 10, 6), "user", rolconfig=ROLE_OK,
                         role_db_config=["tcp_keepalives_idle=7200"])
        self.assertTrue(hostcheck.tcp_keepalive_lines(overridden)[1]
                        .startswith("warning"))

    def test_ameesh_session_and_role_default_are_reported(self):
        self.assertEqual(
            hostcheck.tcp_keepalive_lines(_Db((60, 10, 6), "client", ROLE_OK)),
            ["keepalive  : session 120s (idle 60, 6 x 10s, source client)",
             "keepalive  : role default 120s"])

    def test_role_config_as_a_postgres_array_literal(self):
        lines = hostcheck.tcp_keepalive_lines(
            _Db((60, 10, 6), "user", "{tcp_keepalives_idle=60,"
                "tcp_keepalives_interval=10,tcp_keepalives_count=6,jit=off}"))
        self.assertEqual(lines[1], "keepalive  : role default 120s")

    def test_a_partial_or_long_role_default_still_warns(self):
        partial = hostcheck.tcp_keepalive_lines(
            _Db((60, 10, 6), "client", ["tcp_keepalives_idle=60"]))
        self.assertTrue(partial[1].startswith("warning"), partial)
        long = hostcheck.tcp_keepalive_lines(
            _Db((60, 10, 6), "client", ["tcp_keepalives_idle=600",
                                        "tcp_keepalives_interval=10",
                                        "tcp_keepalives_count=6"]))
        self.assertTrue(long[1].startswith("warning"), long)

    def test_a_unix_socket_has_nothing_to_check(self):
        self.assertEqual(hostcheck.tcp_keepalive_lines(_Db(local_socket=True)),
                         ["keepalive  : n/a (Unix socket session: no TCP keepalive)"])

    def test_psql_driver_booleans_are_text(self):
        self.assertEqual(len(hostcheck.tcp_keepalive_lines(_Db(local_socket="t"))), 1)


class SharedRoleAndPoolTest(unittest.TestCase):
    """#10805 : les hôtes du mesh se connectaient sous le rôle partagé
    « ameesh », hors d'`ameesh_executor`, et AG1 passait par son pool local
    (session « source default », conseil `AMEESH_SERVER_KEEPALIVES` faux :
    le pool refuse `-c`)."""

    def test_the_pool_session_points_to_the_role_default_not_the_switch(self):
        lines = hostcheck.tcp_keepalive_lines(_Db(), pooled=True)
        self.assertIn("goes through the local pool", lines[0])
        self.assertIn("~7875s", lines[0])
        self.assertNotIn("AMEESH_SERVER_KEEPALIVES", lines[0])
        self.assertTrue(lines[1].startswith("warning    : role"), lines)
        # direct, le conseil d'origine reste
        self.assertIn("AMEESH_SERVER_KEEPALIVES",
                      hostcheck.tcp_keepalive_lines(_Db())[0])

    def test_a_role_outside_the_host_group_is_named_with_the_script_option(self):
        lines = hostcheck.tcp_keepalive_lines(_Db(host_role="f"))
        self.assertEqual(len(lines), 3, lines)
        self.assertIn('role "mesh_host_pc" is not a direct member of '
                      'ameesh_executor', lines[2])
        self.assertIn("-v role=mesh_host_pc", lines[2])
        db = _Db(host_role=False)
        hostcheck.tcp_keepalive_lines(db)
        self.assertIn("g.rolname = 'ameesh_executor'", db.sql)

    def test_no_membership_line_once_the_role_default_is_set(self):
        self.assertEqual(len(hostcheck.tcp_keepalive_lines(
            _Db((60, 10, 6), "user", ROLE_OK, host_role=False))), 2)
        self.assertEqual(len(hostcheck.tcp_keepalive_lines(
            _Db(host_role=True))), 2)


class BureauGestureTest(unittest.TestCase):
    """Le geste du bureau (hors migrations, L56) : rôles hôtes par règle
    (membres LOGIN du groupe exécuteur), lecture seule sans `apply`, une seule
    transaction sinon. Joué sur PostgreSQL 17 (dry-run, apply, rejeu
    idempotent, rôle hors groupe intact, refus sans ADMIN = tout annulé)."""

    def setUp(self):
        import pathlib
        root = pathlib.Path(__file__).resolve().parents[1]
        self.sql = (root / "deploy/sql/role-host-keepalives.sql").read_text()
        self.doc = (root / "docs/EXPLOITATION.md").read_text()

    def test_roles_are_chosen_by_rule_never_by_name(self):
        self.assertIn("\\set group ameesh_executor", self.sql)
        self.assertIn("g.rolname = :'group'", self.sql)
        self.assertIn("r.rolcanlogin AND NOT r.rolsuper", self.sql)
        self.assertNotIn("_host_", self.sql.split("\\set ON_ERROR_STOP")[1])

    def test_read_only_unless_applied_and_in_one_transaction(self):
        body = self.sql.split("\\if :apply")[1]
        self.assertTrue(body.lstrip().startswith("BEGIN;"), body)
        self.assertIn("\\gexec\nCOMMIT;", body)
        for name, value in (("idle", 60), ("interval", 10), ("count", 6)):
            self.assertIn("('tcp_keepalives_%s', %d)" % (name, value), body)
        self.assertNotIn("ALTER ROLE", self.sql.split("\\if :apply")[0]
                         .split("\\set ON_ERROR_STOP")[1])

    def test_admission_recipe_and_gesture_are_documented(self):
        for text in ("deploy/sql/role-host-keepalives.sql",
                     "ALTER ROLE mesh_host_workstation SET tcp_keepalives_idle = 60"):
            self.assertTrue(text in self.doc, text)


def _pg_bin():
    import glob
    import os
    for path in sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True):
        if os.access(os.path.join(path, "initdb"), os.X_OK):
            return path
    return None


@unittest.skipUnless(_pg_bin() and __import__("shutil").which("psql"),
                     "PostgreSQL (initdb, psql) absent")
class BureauGestureOnPostgresTest(unittest.TestCase):
    """B de cx2 (gel 8dd038a9) : une surcharge `ALTER ROLE … IN DATABASE`
    l'emporterait sur le défaut du rôle ; la lecture la liste, `apply` la
    retire. Joué sur un cluster jetable."""

    @classmethod
    def setUpClass(cls):
        import os
        import pathlib
        import subprocess
        import tempfile
        cls.root = pathlib.Path(__file__).resolve().parents[1]
        cls.dir = tempfile.mkdtemp(prefix="pg10793-")
        cls.data = os.path.join(cls.dir, "data")
        binary = _pg_bin()
        subprocess.run([os.path.join(binary, "initdb"), "-D", cls.data, "-U", "admin",
                        "--auth=trust"], check=True, capture_output=True)
        cls.ctl = os.path.join(binary, "pg_ctl")
        import socket
        with socket.socket() as probe:   # un port libre, boucle locale seule
            probe.bind(("127.0.0.1", 0))
            cls.port = str(probe.getsockname()[1])
        subprocess.run([cls.ctl, "-D", cls.data, "-w", "-l",
                        os.path.join(cls.dir, "log"), "-o",
                        "-c unix_socket_directories='' -c listen_addresses=127.0.0.1"
                        " -p %s" % cls.port, "start"],
                       check=True, capture_output=True)
        cls.psql("admin", "-c", "CREATE ROLE ameesh_executor NOLOGIN;"
                 " CREATE ROLE mesh_host_a LOGIN IN ROLE ameesh_executor;"
                 " CREATE ROLE outsider LOGIN;"
                 " CREATE ROLE shared LOGIN;"
                 " CREATE ROLE prov LOGIN CREATEROLE;"
                 " GRANT mesh_host_a TO prov WITH ADMIN OPTION;"
                 " ALTER ROLE mesh_host_a IN DATABASE postgres"
                 "   SET tcp_keepalives_idle = 7200;"
                 " ALTER ROLE mesh_host_a IN DATABASE postgres SET jit = off;"
                 " ALTER ROLE outsider IN DATABASE postgres"
                 "   SET tcp_keepalives_idle = 7200;")

    @classmethod
    def tearDownClass(cls):
        import shutil
        import subprocess
        subprocess.run([cls.ctl, "-D", cls.data, "-m", "fast", "stop"],
                       capture_output=True)
        shutil.rmtree(cls.dir, True)

    @classmethod
    def psql(cls, user, *args):
        import subprocess
        return subprocess.run(["psql", "-X", "-q", "-h", "127.0.0.1", "-p", cls.port,
                               "-d", "postgres", "-U", user, "-At", *args],
                              check=True, capture_output=True, text=True).stdout

    def settings(self, role):
        return self.psql("admin", "-c",
                         "SELECT s.setdatabase <> 0, s.setconfig FROM pg_db_role_setting s"
                         " JOIN pg_roles r ON r.oid = s.setrole"
                         " WHERE r.rolname = '%s' ORDER BY 1" % role)

    def test_override_is_listed_then_reset_by_apply(self):
        script = str(self.root / "deploy/sql/role-host-keepalives.sql")
        listed = self.psql("prov", "-f", script)
        self.assertIn("mesh_host_a|postgres|tcp_keepalives_idle=7200", listed)
        self.assertNotIn("outsider", listed)
        self.assertIn("{tcp_keepalives_idle=7200,jit=off}", self.settings("mesh_host_a"))
        self.psql("prov", "-v", "apply=1", "-f", script)
        after = self.settings("mesh_host_a")
        self.assertIn("t|{jit=off}", after)
        self.assertIn("f|{tcp_keepalives_count=6,tcp_keepalives_idle=60,"
                      "tcp_keepalives_interval=10}", after)
        self.assertIn("tcp_keepalives_idle=7200", self.settings("outsider"))
        self.assertEqual(self.psql("mesh_host_a", "-c", "SHOW tcp_keepalives_idle")
                         .strip(), "60")

    def test_a_named_role_is_added_and_can_set_its_own_defaults(self):
        # #10805 : le rôle partagé, hors groupe, sous lui-même (sans ADMIN)
        script = str(self.root / "deploy/sql/role-host-keepalives.sql")
        self.assertNotIn("shared", self.psql("prov", "-f", script))
        listed = self.psql("shared", "-v", "role=shared", "-v", "group=",
                           "-f", script)
        self.assertEqual(listed.strip(), "shared|(défauts du serveur)")
        self.psql("shared", "-v", "role=shared", "-v", "group=", "-v", "apply=1",
                  "-f", script)
        self.assertIn("{tcp_keepalives_count=6,tcp_keepalives_idle=60,"
                      "tcp_keepalives_interval=10}", self.settings("shared"))
        self.assertEqual(self.psql("shared", "-c", "SHOW tcp_keepalives_idle")
                         .strip(), "60")


if __name__ == "__main__":
    unittest.main()
