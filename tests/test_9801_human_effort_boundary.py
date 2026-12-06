# SPDX-License-Identifier: AGPL-3.0-only
"""#9801 — frontière SQL de l'effort humain (0644 + deploy/sql/role-human-effort.sql).

Sur Postgres réel, avec le vrai script du bureau : le rôle applicatif (celui
des agents) ne lit plus le détail ni ne touche l'interrupteur, mais collecte et
purge comme avant ; la personne lit son profil par SA connexion, le
responsable d'un projet ce projet seulement ; un tiers enrôlé, le rôle
applicatif et une session d'agent sont refusés ; l'audit du contrat refuse un
droit de trop.
"""
from __future__ import annotations

import dataclasses
import inspect
import os
import secrets
import subprocess
import unittest
import uuid
from unittest import mock

from ameesh import db as db_mod
from ameesh import human_effort as he, storage, work
from ameesh.storage.human_effort import RETENTION_MONTHS

from .role_acl import serialize_role_acl
from .support import REPO, TEST_DSN, PgTestCase
from .test_6881_bureau_role_limite import _dsn_for

SQL = os.path.join(REPO, "deploy", "sql")
ANNA, BOSS, BOB = "human:anna", "human:boss", "human:bob"
DENIED = he.INSUFFICIENT_PRIVILEGE
TABLES = ("human_effort", "human_effort_aggregates", "human_effort_state",
          "human_effort_settings", "human_effort_people", "human_effort_responsibles")
# #9881 : traces ancrées hier 12:00 UTC, jamais avant now() : entre 00:00 et
# 00:20Z, « now() - 20 min » et « now() - 10 min » tombaient sur deux jours
# UTC (2 lignes au lieu d'une, #9814). Hier reste dans la fenêtre de `days=1`.
AT = "((date_trunc('day', now() AT TIME ZONE 'UTC') - interval '12 hours') AT TIME ZONE 'UTC')"


def install_boundary(cls, *, logins=()):
    """Pose la frontière avec le vrai script du bureau, pour la classe `cls`
    (un PgTestCase) : rôle applicatif du banc (LOGIN, comme `ameesh` il lit et
    écrit toutes les tables du mesh), propriétaire et groupe des lecteurs, puis
    les humains de `logins`. Les rôles sont retirés au nettoyage de la classe."""
    serialize_role_acl(cls)
    tag = "t_he_%s" % uuid.uuid4().hex[:10]
    cls.runtime, cls.owner, cls.readers = tag + "_rt", tag + "_own", tag + "_rd"
    cls.logins = {person: "%s_%s" % (tag, person.split(":")[1]) for person in logins}
    cls.passwords = {person: secrets.token_hex(16) for person in logins}
    cls.addClassCleanup(drop_roles, cls)
    rt_password = secrets.token_hex(16)
    q = db_mod.quote_ident
    cls.db.execute("CREATE ROLE %s LOGIN PASSWORD '%s'" % (q(cls.runtime), rt_password))
    cls.db.execute("GRANT USAGE ON SCHEMA %s TO %s" % (q(cls.schema), q(cls.runtime)))
    cls.db.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %s TO %s"
                   % (q(cls.schema), q(cls.runtime)))
    cls.db.execute("GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %s TO %s"
                   % (q(cls.schema), q(cls.runtime)))
    cls.runtime_dsn = _dsn_for(cls.runtime, rt_password)
    _ok(run_script(cls))
    _ok(run_script(cls))  # idempotent
    for person, login in cls.logins.items():
        _ok(run_script(cls, login=login, person=person,
                       verifier=he.scram_verifier(cls.passwords[person])))


def drop_roles(cls):
    roles = [cls.runtime, cls.owner, cls.readers] + list(cls.logins.values())
    sql = "".join('DROP OWNED BY "%s" CASCADE; DROP ROLE IF EXISTS "%s";' % (r, r)
                  for r in roles)
    subprocess.run(["psql", "-X", "-w", TEST_DSN, "-q", "-c", sql],
                   capture_output=True, text=True, timeout=60)


def run_script(cls, name="role-human-effort.sql", stdin=None, **extra):
    variables = {"owner": cls.owner, "readers": cls.readers, "runtime": cls.runtime}
    variables.update(extra)
    args = ["psql", "-X", "-w", TEST_DSN, "-q", "-v", "ON_ERROR_STOP=1"]
    for key, value in variables.items():
        args += ["-v", "%s=%s" % (key, value)]
    args += ["-f", os.path.join(SQL, name)] if stdin is None else []
    return subprocess.run(args, input=stdin,
                          env=dict(os.environ, PGOPTIONS="-c search_path=" + cls.schema),
                          capture_output=True, text=True, timeout=120)


def _ok(proc):
    if proc.returncode:
        raise AssertionError(proc.stderr)


class NotInstalledTest(PgTestCase):
    """Sans le script du bureau : ni collecte, ni purge, ni lecture."""

    def test_nothing_is_collected_purged_or_read_without_the_boundary(self):
        self.db.execute("UPDATE human_effort_settings SET collection_enabled = true")
        acme = work.add(self.db, title="acme lot", type="evolution", app="acme")["id"]
        for ago in ("20 minutes", "10 minutes"):
            self.db.execute(
                "INSERT INTO work_item_events (work_item_id, state, note, actor, created_at)"
                " VALUES (%s, 'intake', 'note', %s, " + AT + " - %s::interval)", (acme, ANNA, ago))
        self.assertFalse(storage.of(self.db).human_effort.installed())
        self.assertFalse(he.collect(self.db, host_enabled=True)["enabled"])
        self.assertEqual(he.purge(self.db), {"deleted": 0, "cutoff": None, "installed": False})
        self.assertEqual(self.db.query("SELECT count(*) AS n FROM human_effort"), [{"n": 0}])
        cfg = dataclasses.replace(self.cfg, human_effort_dsn=TEST_DSN + "?application_name=x")
        with mock.patch("ameesh.decisions.agent_session_reason", return_value=None):
            with self.assertRaisesRegex(he.Refused, "not installed"):
                he.profile(cfg, self.db)


class HumanEffortBoundaryTest(PgTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        install_boundary(cls, logins=(ANNA, BOSS, BOB))
        cls.ok(cls.script(project="acme", responsible=BOSS))
        cls.ok(cls.script(project="beta", responsible="human:other", collection="on"))

    @classmethod
    def script(cls, name="role-human-effort.sql", stdin=None, **extra):
        return run_script(cls, name, stdin, **extra)

    @staticmethod
    def ok(proc):
        _ok(proc)

    def connect(self, dsn):
        db = db_mod.connect(dataclasses.replace(self.cfg, dsn=dsn), writer=False)
        self.addCleanup(db.close)
        return db

    def setUp(self):
        super().setUp()
        self.acme = work.add(self.db, title="acme lot", type="evolution", app="acme")["id"]
        self.beta = work.add(self.db, title="beta lot", type="evolution", app="beta")["id"]
        self.db.execute("INSERT INTO human_effort_settings (singleton, collection_enabled)"
                        " VALUES (true, true) ON CONFLICT (singleton) DO UPDATE"
                        " SET collection_enabled = true")
        self.rt = self.connect(self.runtime_dsn)

    def seed(self, person, lot, minutes, months=1):
        self.db.execute(
            "INSERT INTO human_effort (person, work_item_id, day, project, team, lot_type,"
            " minutes, traces) VALUES (%s, %s, (now() AT TIME ZONE 'UTC')::date"
            " - %s::interval, %s, 'acme', 'fix', %s, 1)",
            (person, lot, "%d months" % months, "beta" if lot == self.beta else "acme",
             minutes))

    def read(self, person=None, *, viewer=ANNA, project=None, agent=None, dsn=None):
        cfg = dataclasses.replace(
            self.cfg, human_effort_collection=True,
            human_effort_dsn=dsn if dsn is not None
            else _dsn_for(self.logins[viewer], self.passwords[viewer]))
        with mock.patch("ameesh.decisions.agent_session_reason", return_value=agent):
            return he.profile(cfg, self.rt, person=person, project=project)

    # -- le rôle applicatif ---------------------------------------------------
    def test_runtime_reads_and_writes_no_human_effort_table(self):
        self.seed(ANNA, self.acme, 30)
        for table in TABLES:
            with self.subTest(table=table):
                with self.assertRaises(db_mod.DbError) as caught:
                    self.rt.query("SELECT * FROM %s" % table)
                self.assertEqual(caught.exception.sqlstate, DENIED)
        for sql in ("UPDATE human_effort_settings SET collection_enabled = true",
                    "DELETE FROM human_effort",
                    "INSERT INTO human_effort_people (login, person)"
                    " VALUES (current_user, 'human:anna')",
                    "INSERT INTO human_effort_responsibles VALUES ('acme', 'human:x')"):
            with self.subTest(sql=sql):
                with self.assertRaises(db_mod.DbError) as caught:
                    self.rt.execute(sql)
                self.assertEqual(caught.exception.sqlstate, DENIED)

    def test_runtime_cannot_read_a_profile_through_the_function(self):
        self.seed(ANNA, self.acme, 30)
        with self.assertRaises(db_mod.DbError) as caught:
            storage.of(self.rt).human_effort.profile(person=ANNA)
        self.assertEqual(caught.exception.sqlstate, DENIED)
        with self.assertRaises(he.Refused):  # son DSN pris pour une identité
            self.read(ANNA, dsn=self.runtime_dsn)

    def test_collection_and_purge_are_unchanged_for_the_runtime(self):
        self.seed(ANNA, self.acme, 5, months=RETENTION_MONTHS + 1)
        for ago in ("20 minutes", "10 minutes"):
            self.db.execute(
                "INSERT INTO work_item_events (work_item_id, state, note, actor, created_at)"
                " VALUES (%s, 'intake', 'note', %s, " + AT + " - %s::interval)",
                (self.acme, ANNA, ago))
        store = storage.of(self.rt).human_effort
        self.assertTrue(store.collection_enabled())
        done = he.collect(self.rt, host_enabled=True, days=1)
        self.assertTrue(done["enabled"])
        self.assertEqual(done["written"], 1)
        self.assertEqual(he.purge(self.rt)["deleted"], 1)
        self.assertEqual([(a["team"], a["entries"]) for a in store.aggregates()],
                         [("acme", 1)])
        rows = self.db.query("SELECT person, minutes::float8 AS m FROM human_effort")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["person"], ANNA)
        self.assertAlmostEqual(rows[0]["m"], 20.0, places=0)
        # l'interrupteur de la base reste la garde : éteint, rien ne s'écrit
        self.db.execute("UPDATE human_effort_settings SET collection_enabled = false")
        today = self.db.query("SELECT (now() AT TIME ZONE 'UTC')::date::text AS d")[0]["d"]
        with self.assertRaises(db_mod.DbError) as caught:
            store.replace(since_day=today, rows=[{
                "person": ANNA, "lot": self.acme, "day": today, "minutes": 1, "traces": 1}])
        self.assertEqual(caught.exception.sqlstate, DENIED)

    def test_retention_is_the_same_in_sql_and_python(self):
        with open(os.path.join(SQL, "role-human-effort.sql"), encoding="utf-8") as stream:
            sql = stream.read()
        self.assertIn("interval ''%d months''" % RETENTION_MONTHS, sql)

    # -- la personne, le responsable, un tiers --------------------------------
    def test_caller_never_supplies_the_viewer_nor_the_responsible(self):
        self.assertEqual(set(inspect.signature(he.profile).parameters),
                         {"cfg", "db", "person", "project"})

    def test_person_reads_her_whole_profile_by_her_own_login(self):
        self.seed(ANNA, self.acme, 30)
        self.seed(ANNA, self.beta, 15)
        self.seed(BOB, self.acme, 60)
        out = self.read()
        self.assertEqual(out["person"], ANNA)
        self.assertEqual(out["total_minutes"], 45.0)
        self.assertEqual([lot["lot"] for lot in out["lots"]], [self.acme, self.beta])
        self.assertEqual(out["collection"], {"enabled": True})
        self.assertEqual(out["retention"]["months"], RETENTION_MONTHS)
        self.assertNotIn(BOB, repr(out))
        self.assertEqual(self.read(ANNA, project="beta")["total_minutes"], 15.0)

    def test_responsible_reads_his_project_only(self):
        self.seed(ANNA, self.acme, 30)
        self.seed(ANNA, self.beta, 15)
        out = self.read(ANNA, viewer=BOSS, project="acme")
        self.assertEqual(out["total_minutes"], 30.0)
        self.assertEqual([lot["lot"] for lot in out["lots"]], [self.acme])
        for project in ("beta", None, " "):
            with self.subTest(project=project):
                with self.assertRaises(he.Refused):
                    self.read(ANNA, viewer=BOSS, project=project)

    def test_third_party_and_agent_are_refused(self):
        self.seed(ANNA, self.acme, 30)
        for project in (None, "acme"):
            with self.subTest(project=project):
                with self.assertRaises(he.Refused):
                    self.read(ANNA, viewer=BOB, project=project)
        with self.assertRaises(he.Refused):  # une session d'agent, même pour soi
            self.read(viewer=ANNA, agent="process 1: agent dev1")
        with self.assertRaises(he.Refused):  # aucune connexion personnelle
            self.read(dsn="")
        with self.assertRaises(he.Refused):  # pas un human:<id>
            self.read("anna")
        # le refus vient de la base : même appel direct, sans le code Python
        bob = self.connect(_dsn_for(self.logins[BOB], self.passwords[BOB]))
        with self.assertRaises(db_mod.DbError) as caught:
            bob.query("SELECT ameesh_human_effort_profile('human:anna', 'acme')")
        self.assertEqual(caught.exception.sqlstate, DENIED)
        with self.assertRaises(db_mod.DbError) as caught:
            bob.query("SELECT * FROM human_effort")
        self.assertEqual(caught.exception.sqlstate, DENIED)
        with self.assertRaises(db_mod.DbError) as caught:  # pas la collecte
            bob.query("SELECT ameesh_human_effort_enabled()")
        self.assertEqual(caught.exception.sqlstate, DENIED)

    def test_login_without_its_secret_is_refused(self):
        # Une règle pg_hba trust/peer donne `session_user` = le login humain
        # sans preuve ; SET SESSION AUTHORIZATION fait de même sur ce banc
        # (system_user reste celui de la connexion réelle) : refus en base.
        self.seed(ANNA, self.acme, 30)
        result = self.script(stdin=(
            'SET SESSION AUTHORIZATION "%s";\n'
            "SELECT 'as:' || session_user;\n"
            "SELECT ameesh_human_effort_profile(NULL, NULL);\n") % self.logins[ANNA])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("as:" + self.logins[ANNA], result.stdout)
        self.assertIn("did not prove the login's secret", result.stderr)
        self.assertNotIn("rows", result.stdout)
        # la même personne, par sa connexion SCRAM, lit
        anna = self.connect(_dsn_for(self.logins[ANNA], self.passwords[ANNA]))
        self.assertEqual(anna.query("SELECT system_user AS s")[0]["s"],
                         "scram-sha-256:" + self.logins[ANNA])
        self.assertEqual(self.read()["total_minutes"], 30.0)

    # -- installation et audit ------------------------------------------------
    def audit_with(self, sql):
        """L'audit, après un geste de trop, dans une transaction annulée."""
        return self.script(stdin="BEGIN;\n%s;\n\\i '%s'\nROLLBACK;\n"
                           % (sql, os.path.join(SQL, "_contrat-human-effort.sql")))

    def test_contract_holds_and_refuses_one_right_too_many(self):
        audit = self.script("_contrat-human-effort.sql")
        self.ok(audit)
        # pg_hba du banc (trust local) : signalé, non refusé — la fonction exige la preuve
        loose = self.db.query(
            "SELECT count(*) AS n FROM pg_hba_file_rules WHERE 'all' = ANY (user_name)"
            " AND database <> ARRAY['replication']"
            " AND auth_method NOT IN ('scram-sha-256', 'reject')")[0]["n"]
        self.assertEqual("may admit an enrolled login without SCRAM" in audit.stderr,
                         loose > 0, audit.stderr)
        q = db_mod.quote_ident
        for sql in ("GRANT SELECT ON human_effort TO %s" % q(self.runtime),
                    "GRANT SELECT (person) ON human_effort TO %s" % q(self.runtime),
                    "GRANT SELECT ON human_effort_people TO PUBLIC",
                    "GRANT INSERT ON human_effort TO PUBLIC",
                    "GRANT UPDATE (collection_enabled) ON human_effort_settings TO PUBLIC",
                    "GRANT %s TO %s" % (q(self.owner), q(self.runtime)),
                    "GRANT %s TO %s" % (q(self.logins[ANNA]), q(self.runtime)),
                    "GRANT EXECUTE ON FUNCTION ameesh_human_effort_profile(text, text) TO %s"
                    % q(self.runtime),
                    "GRANT EXECUTE ON FUNCTION ameesh_human_effort_purge() TO %s"
                    % q(self.readers),
                    "ALTER FUNCTION ameesh_human_effort_profile(text, text)"
                    " SET search_path = public",
                    "ALTER TABLE human_effort DISABLE TRIGGER human_effort_switch",
                    "DELETE FROM human_effort_people WHERE login = '%s'"
                    % self.logins[BOB],
                    "GRANT SELECT ON human_effort TO %s" % q(self.readers),
                    # la preuve SCRAM retirée du profil
                    "DO $x$ BEGIN EXECUTE replace(pg_get_functiondef("
                    "'ameesh_human_effort_profile(text,text)'::regprocedure),"
                    " 'if system_user', 'if false and system_user'); END $x$",
                    # un login enrôlé sans vérificateur SCRAM
                    "ALTER ROLE %s PASSWORD 'md5%s'" % (q(self.logins[BOB]), "0" * 32)):
            with self.subTest(sql=sql):
                result = self.audit_with(sql)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("human_effort contract refused", result.stderr)

    def test_declared_backup_may_only_read(self):
        q = db_mod.quote_ident
        backup = self.owner + "_bk"  # créé et effacé dans la transaction annulée
        sql = "BEGIN;\nGRANT SELECT ON human_effort TO %s;\n\\i '%s'\nROLLBACK;\n" % (
            q(self.runtime), os.path.join(SQL, "_contrat-human-effort.sql"))
        result = self.script(stdin=sql, backup=self.runtime)
        self.assertNotEqual(result.returncode, 0)  # le rôle applicatif n'est jamais la sauvegarde
        sql = ("BEGIN;\nCREATE ROLE %s NOLOGIN;\nGRANT %s ON human_effort TO %s;\n"
               "\\i '%s'\nROLLBACK;\n")
        for right, refused in (("SELECT", False), ("INSERT", True)):
            with self.subTest(right=right):
                result = self.script(stdin=sql % (q(backup), right, q(backup), os.path.join(
                    SQL, "_contrat-human-effort.sql")), backup=backup)
                self.assertEqual(result.returncode != 0, refused, result.stderr)

    def test_enrollment_takes_a_verifier_never_a_password_nor_a_foreign_role(self):
        for extra in ({"login": "t_he_x", "person": "human:x", "verifier": "hunter2"},
                      {"login": "t_he_x", "person": "human:x",
                       "verifier": "md5" + "0" * 32},
                      {"login": self.runtime, "person": "human:x",
                       "verifier": he.scram_verifier("abc")},
                      {"login": self.logins[BOB], "person": ANNA,
                       "verifier": he.scram_verifier("abc")}):
            with self.subTest(extra=extra):
                result = self.script(**extra)
                self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.db.query(
            "SELECT person FROM human_effort_people WHERE login = %s",
            (self.logins[BOB],)), [{"person": BOB}])
        self.assertEqual(self.db.query(
            "SELECT count(*) AS n FROM pg_roles WHERE rolname = 't_he_x'"), [{"n": 0}])

    def test_unenroll_touches_only_an_enrolled_login(self):
        for login in (self.runtime, self.owner, "t_he_nobody"):
            with self.subTest(login=login):
                self.assertNotEqual(self.script(unenroll=login).returncode, 0)
        self.assertTrue(self.db.query("SELECT rolcanlogin FROM pg_roles WHERE rolname = %s",
                                      (self.runtime,))[0]["rolcanlogin"])

    def test_scram_verifier_is_what_postgres_stores(self):
        # Les connexions ci-dessus prouvent qu'il authentifie ; ici, sa forme.
        stored = self.db.query("SELECT rolpassword FROM pg_authid WHERE rolname = %s",
                               (self.logins[ANNA],))[0]["rolpassword"]
        self.assertRegex(stored, r"^SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:")
        self.assertNotIn(self.passwords[ANNA], stored)
        with self.assertRaises(ValueError):
            he.scram_verifier("é")


class EnrollTest(unittest.TestCase):

    def test_enroll_writes_the_secret_0600_and_returns_only_its_verifier(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            path = os.path.join(tmp, "sub", "he.pgpass")
            cfg = mock.Mock(dsn="host=db.example port=5433 dbname=mesh user=ameesh")
            with mock.patch("ameesh.decisions.agent_session_reason", return_value=None):
                out = he.enroll(cfg, None, login="anna_h", person=ANNA, passfile=path)
                with self.assertRaises(FileExistsError):  # jamais écrasé
                    he.enroll(cfg, None, login="anna_h", person=ANNA, passfile=path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path, encoding="utf-8") as stream:
                line = stream.read().strip()
            host, port, dbname, login, secret = line.split(":")
            self.assertEqual((host, port, dbname, login), ("db.example", "5433", "mesh", "anna_h"))
            self.assertNotIn(secret, repr(out))
            self.assertTrue(out["verifier"].startswith("SCRAM-SHA-256$4096:"))
            self.assertIn("user=anna_h", out["dsn"])
            self.assertIn("passfile=" + path, out["dsn"])
            with mock.patch("ameesh.decisions.agent_session_reason", return_value="agent"):
                with self.assertRaises(he.Refused):
                    he.enroll(cfg, None, login="x", person=ANNA,
                              passfile=os.path.join(tmp, "other"))


if __name__ == "__main__":
    unittest.main()
