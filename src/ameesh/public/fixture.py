# SPDX-License-Identifier: AGPL-3.0-only
"""Public fixture surface, contract v1.7 (tranche F2, #7701/#5902; states #8341).

An installed external module qualifies against a **consumer-owned** disposable
database: this module creates a fresh database on the consumer's PostgreSQL
server, applies the released schema through the documented ``ameesh migrate``
command, keeps every file in a private temporary root, and drops the database
again on exit.  It never touches another database, never writes a core table
through this module, and imports neither ``tests.support`` nor a private path.

The written boundary is ``docs/api/module-contract-v1.md``; the witness that a
consumer can copy is ``examples/fixtures/public-fixture-witness``.  A fixture
hands back:

* ``dsn`` — the disposable database, for the consumer's own SQL client;
* ``env(**extra)`` — an isolated process environment for the installed
  executables (``AMEESH_DSN``, an empty config, private state directories);
* ``cli()`` / ``mail()`` / ``run()`` — the installed executables as
  subprocesses, never imports of their dispatchers;
* ``connect()`` — an opaque core-owned connection for the public Python
  surfaces (:mod:`ameesh.public.mail`); do not query core tables with it;
* ``read_view()`` — the named SQL read views admitted by the contract, with
  explicit columns only;
* ``agent()`` / ``agent_state()`` (1.7, #8341) — a registered agent put into a
  named qualification state (lease, canon, placement, spend marker,
  reservation, cost) through the core's own code, so a module test never
  writes a core table itself;
* ``account_budget()`` (#10248) — the daily envelope of a billing account,
  set and read back without an agent, a reservation or a cost row;
* ``process_lot()`` (#10058) — a lot created and pinned by the documented
  public sequence (``work add``, ``module <name> adopt``), optionally placed at
  a non-initial stage of its card, so a module test reaches a Process stage
  without SQL on a core table or a replacement verifier;
* ``Fixture.attach()`` (#10234) — the same isolated process state on a
  database the consumer already restored and keeps owning, in a chosen
  schema: no ``CREATE DATABASE``, no ``ameesh migrate``, no ``DROP DATABASE``.

A created database name is always ``ameesh_fixture_<random>``.  Only the
instance that created a database drops it; ``close()`` is idempotent and
``keep=True`` leaves it for inspection.  An attached database is never created,
migrated nor dropped: ``close()`` removes only the private root.  The admin DSN
and the attached DSN are secrets: ``dsn`` and the child environment carry them
(or their password), and ``repr()`` never shows them.
"""
from __future__ import annotations

import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import zoneinfo
from typing import Mapping, Optional, Sequence

from .. import accounts as accounts_mod
from .. import config as config_mod
from .. import db as db_mod
from .. import dsn as dsn_mod
from . import _fixture_process as process_mod
from . import _fixture_states as states_mod

#: the qualification states :meth:`Fixture.agent_state` reaches (1.7, #8341)
AGENT_STATES = states_mod.AGENT_STATES

#: schema of the report :meth:`Fixture.process_lot` returns (#10058); its
#: presence is the feature probe of the helper
PROCESS_LOT_SCHEMA = process_mod.REPORT_SCHEMA

#: schema of the report :attr:`Fixture.attachment` carries (#10234); its
#: presence is the feature probe of :meth:`Fixture.attach`
ATTACH_SCHEMA = "ameesh-fixture-attach/1"

#: schema of the report :meth:`Fixture.account_budget` returns (#10248); its
#: presence is the feature probe of the helper
ACCOUNT_BUDGET_SCHEMA = states_mod.ACCOUNT_BUDGET_SCHEMA

#: revision of the written contract served by this module
CONTRACT_VERSION = "1.7"

#: every database this surface creates starts with this prefix
DATABASE_PREFIX = "ameesh_fixture_"

#: the named SQL read views admitted by the contract (never a base table)
ADMITTED_VIEWS = ("agent_mesh_overview", "mesh_keys", "mesh_approvals_status")

#: environment keys the fixture owns in the child environment
ENV_KEYS = ("AMEESH_DSN", "AMEESH_CONFIG", "AMEESH_STATE", "AGENT_MAIL_STATE",
            "AGENT_MAIL_CONFIG", "AMEESH_SCHEMA")

#: prefixes removed from the inherited environment: no host mesh state leaks in
_STRIPPED_PREFIXES = ("AMEESH_", "AGENT_MESH_", "AGENT_MAIL_")

#: identifiers accepted for a view or a column (never a SQL fragment)
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
#: PostgreSQL truncates an identifier at NAMEDATALEN-1 bytes
_MAX_DB_NAME = 63
#: the schema an attached fixture selects (a plain identifier, never quoted)
_SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
#: read-only probe of an attached schema: present, and carrying the inventory
_ATTACH_PROBE = (
    "SELECT current_database() AS database,"
    " EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s) AS present,"
    " EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE n.nspname = %s AND c.relname = 'schema_migrations'"
    " AND c.relkind IN ('r', 'p')) AS inventory")
#: bytes of randomness appended to the prefix (16 hex characters)
_NAME_TOKEN_BYTES = 8
#: database names the fixture is willing to create and drop
_DB_NAME = re.compile(r"^ameesh_fixture_[a-z0-9_]{4,64}$")

#: a Process stage or a lot type name (never a SQL fragment or an option)
_STAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

#: default timeout, in seconds, of one installed command
DEFAULT_TIMEOUT = 120


class FixtureError(RuntimeError):
    """The fixture could not create, migrate or query its disposable database."""

    code = "fixture"


class FixtureRefused(FixtureError):
    """The fixture refuses an unsafe target or an out-of-protocol call."""

    code = "refused"


class FixtureStateError(FixtureError):
    """An agent state helper could not reach, or could not prove, its state."""

    code = "state"


class Fixture:
    """A consumer-owned disposable database and its isolated process state.

    ``Fixture(admin_dsn)`` does not connect until :meth:`create` (or the
    context-manager form).  ``admin_dsn`` must name an existing database whose
    role may ``CREATE DATABASE``; the fixture derives the disposable database
    name itself and refuses to drop any name it did not create.
    """

    def __init__(self, admin_dsn: str, *, executable: Optional[Sequence[str]] = None,
                 mail_executable: Optional[Sequence[str]] = None,
                 root: Optional[str] = None, prefix: str = DATABASE_PREFIX,
                 keep: bool = False) -> None:
        if not isinstance(admin_dsn, str) or not admin_dsn.strip():
            raise FixtureRefused("admin_dsn is required: a DSN allowed to CREATE DATABASE")
        if not _IDENT.match(prefix) or not prefix.startswith("ameesh_fixture_"):
            raise FixtureRefused(
                "prefix must start with ameesh_fixture_ and be a plain identifier: %r"
                % (prefix,))
        if len(prefix) + 2 * _NAME_TOKEN_BYTES > _MAX_DB_NAME:
            raise FixtureRefused(
                "prefix %r leaves no room for the random name inside PostgreSQL's "
                "%d-byte identifier limit" % (prefix, _MAX_DB_NAME))
        self.admin_dsn = admin_dsn
        self.prefix = prefix
        self.keep = bool(keep)
        self.executable = _command(executable) if executable else (sys.executable, "-m", "ameesh")
        self.mail_executable = (_command(mail_executable) if mail_executable
                                else (sys.executable, "-m", "ameesh.entry"))
        self._root = root
        self._owns_root = root is None
        self._database = ""
        self._dsn = ""
        self._created = False
        self._attached = False
        self._schema = "public"
        self._attachment = None
        self._closed = False
        self._canon_root = ""
        self._canon_ref = ""
        self._canon_commit = ""
        self._connections = []
        self._db = None

    # -- lifecycle ---------------------------------------------------------
    def create(self) -> "Fixture":
        """Create the disposable database, apply the released schema, return self."""
        if self._attached:
            raise FixtureRefused("an attached fixture never creates a database")
        if self._created:
            raise FixtureRefused("fixture already created: %s" % self._database)
        if self._closed:
            raise FixtureRefused("fixture already closed")
        self._make_root()
        last = None
        for _attempt in range(3):
            name = self.prefix + secrets.token_hex(_NAME_TOKEN_BYTES)
            try:
                self._admin("CREATE DATABASE \"%s\"" % name)
            except FixtureError as exc:
                last = exc
                continue
            self._database = name
            self._dsn = dsn_mod.with_database(self.admin_dsn, name)
            self._created = True
            break
        if not self._created:
            raise FixtureError("CREATE DATABASE failed after three attempts: %s"
                               % (last,))
        try:
            self._migrate()
        except BaseException:
            self._drop()
            raise
        return self

    @classmethod
    def attach(cls, dsn: str, *, schema: str = "public",
               executable: Optional[Sequence[str]] = None,
               mail_executable: Optional[Sequence[str]] = None,
               root: Optional[str] = None) -> "Fixture":
        """Attach a database the consumer already restored and owns (#10234).

        ``dsn`` names that database; its role needs only to connect and to
        write what the consumer's smoke exercises, never ``CREATEDB``.
        ``schema`` is a plain identifier, refused before any connection,
        then set as ``AMEESH_SCHEMA`` for :meth:`env` and :meth:`connect`.
        The fixture checks, read-only, that the schema exists and carries
        the migration inventory; it does not judge compatibility: the write
        admission of the installed executables accepts or refuses the
        schema, exactly as on the consumer's mesh.  Nothing is created,
        migrated or dropped; :meth:`close` (and the ``with`` form) closes the
        connections and removes only the private root it made.  Rows the
        smoke writes (agents, mail, leases) stay in the consumer's database,
        which the consumer drops.  :attr:`attachment` reports the probe.
        """
        if not isinstance(dsn, str) or not dsn.strip():
            raise FixtureRefused("dsn is required: the consumer's restored database")
        if not isinstance(schema, str) or not _SCHEMA.match(schema):
            raise FixtureRefused("schema must be a plain lower-case identifier: %r"
                                 % (schema,))
        fixture = cls("attached", executable=executable,
                      mail_executable=mail_executable, root=root)
        fixture.admin_dsn = ""
        fixture._schema = schema
        fixture._dsn = dsn
        fixture._attached = True
        try:
            fixture._make_root()
            fixture._attachment = fixture._probe_attached()
            fixture._database = fixture._attachment["database"]
        except BaseException:
            fixture.close()
            raise
        return fixture

    def close(self) -> None:
        """Close the connections and drop the disposable database (idempotent).

        An attached fixture (:meth:`attach`) never drops: only its root goes.
        """
        if self._closed:
            return
        if self._db is not None:
            try:
                self._db.close()
            except Exception:  # noqa: BLE001 — teardown must not mask the reason
                pass
            self._db = None
        for connection in self._connections:
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
        self._connections = []
        try:
            if self._created and not self.keep:
                self._drop()
        finally:
            if self._owns_root and self._root:
                shutil.rmtree(self._root, ignore_errors=True)
            self._db = None
            self._closed = True

    def __enter__(self) -> "Fixture":
        if self._attached:
            if self._closed:
                raise FixtureRefused("fixture already closed")
            return self
        return self.create()

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def __repr__(self) -> str:
        if self._attached:
            return "<Fixture database=%r attached schema=%r>" % (self._database or None,
                                                                 self._schema)
        return "<Fixture database=%r created=%s>" % (self._database or None,
                                                     self._created)

    # -- published accessors ----------------------------------------------
    @property
    def database(self) -> str:
        """The disposable database name (empty before :meth:`create`)."""
        return self._database

    @property
    def attached(self) -> bool:
        """True for a fixture of :meth:`attach` (the consumer owns the database)."""
        return self._attached

    @property
    def schema(self) -> str:
        """The schema the child environment selects (``AMEESH_SCHEMA``)."""
        return self._schema

    @property
    def attachment(self) -> Optional[dict]:
        """The probe of an attached database (:data:`ATTACH_SCHEMA`), else None.

        It carries ``schema`` (:data:`ATTACH_SCHEMA`), ``database``,
        ``database_schema``, ``migrations`` (inventory rows) and ``latest``
        (the highest inventoried version, or None).
        """
        return dict(self._attachment) if self._attachment else None

    @property
    def dsn(self) -> str:
        """The disposable database DSN; it carries the consumer's credentials."""
        if not self._ready:
            raise FixtureRefused("fixture not created")
        return self._dsn

    @property
    def root(self) -> str:
        """The private temporary root (canon, config, state)."""
        if not self._root:
            raise FixtureRefused("fixture not created")
        return self._root

    @property
    def db(self):
        """An opaque core-owned connection for the public Python surfaces."""
        return self.connect()

    def connect(self):
        """Open another core-owned connection to the disposable database.

        Use it for concurrency witnesses (one connection per thread) and pass
        it to :mod:`ameesh.public.mail`.  It is not an SQL escape hatch: the
        core's tables are internal, and only the named views are admitted.
        """
        if not self._ready:
            raise FixtureRefused("fixture not created")
        cfg = config_mod.load(env=self.env())
        try:
            connection = db_mod.connect(cfg)
        except db_mod.Unavailable as exc:
            raise FixtureError("cannot connect to %s: %s" % (self._database, exc)) from exc
        self._connections.append(connection)
        return connection

    def env(self, **extra: str) -> dict:
        """The isolated child environment, with this fixture's database and paths.

        Every inherited ``AMEESH_*``/``AGENT_MESH_*``/``AGENT_MAIL_*`` variable is
        removed first, so a host canon, DSN or runner identity cannot leak into
        the witness.  ``extra`` is applied last and must be strings.
        """
        if not self._ready:
            raise FixtureRefused("fixture not created")
        base = {key: value for key, value in os.environ.items()
                if not key.startswith(_STRIPPED_PREFIXES)}
        base.update({
            "AMEESH_DSN": self._dsn,
            "AMEESH_CONFIG": os.path.join(self._root, "config.json"),
            "AMEESH_STATE": os.path.join(self._root, "state"),
            "AGENT_MAIL_STATE": os.path.join(self._root, "v0state"),
            "AGENT_MAIL_CONFIG": os.path.join(self._root, "conf"),
            "AMEESH_SCHEMA": self._schema,
        })
        if self._attached:
            # #10234 : le schéma choisi, public compris, est imposé au runner
            # et à ses enfants : ni options du DSN, ni PGOPTIONS hérité, ni
            # réglage du rôle ne le détournent
            base["AMEESH_PIN_SCHEMA"] = "1"
        if self._canon_root:
            base["AMEESH_CANON"] = self._canon_root
            base["AMEESH_CANON_REF"] = self._canon_ref or "main"
        if base.get("PYTHONPATH"):
            # The child runs in the fixture root: a relative source path of the
            # parent would otherwise resolve against another directory.
            base["PYTHONPATH"] = os.pathsep.join(
                os.path.abspath(part) for part in base["PYTHONPATH"].split(os.pathsep)
                if part)
        for key, value in extra.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise FixtureRefused("environment entries must be strings: %r" % ((key, value),))
            base[key] = value
        return base

    # -- installed executables --------------------------------------------
    def cli(self, *args: str, env: Optional[Mapping[str, str]] = None,
            stdin: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT):
        """Run the installed ``ameesh`` executable with the fixture environment."""
        return self.run(self.executable, *args, env=env, stdin=stdin, timeout=timeout)

    def mail(self, *args: str, env: Optional[Mapping[str, str]] = None,
             stdin: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT):
        """Run the installed ``agent-mail`` executable with the fixture environment."""
        return self.run(self.mail_executable, *args, env=env, stdin=stdin,
                        timeout=timeout)

    def run(self, command: Sequence[str], *args: str,
            env: Optional[Mapping[str, str]] = None, stdin: Optional[str] = None,
            timeout: float = DEFAULT_TIMEOUT):
        """Run one installed executable; ``command`` is a prefix, never an import."""
        if not self._ready:
            raise FixtureRefused("fixture not created")
        merged = self.env()
        if env:
            merged.update(env)
        try:
            return subprocess.run(list(command) + list(args), input=stdin,
                                  capture_output=True, text=True, timeout=timeout,
                                  env=merged, cwd=self._root)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FixtureError("command %s failed to run: %s"
                               % (" ".join(command), exc)) from exc

    # -- private files and a git canon ------------------------------------
    def path(self, relative: str) -> str:
        """A path under the private root; absolute paths and ``..`` are refused."""
        return os.path.join(self.root, _relative(relative))

    def write(self, relative: str, text: str) -> str:
        """Write a UTF-8 file under the private root; returns its path."""
        if not isinstance(text, str):
            raise FixtureRefused("text must be a string")
        path = self.path(relative)
        os.makedirs(os.path.dirname(path) or self.root, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def read(self, relative: str) -> str:
        """Read a UTF-8 file under the private root."""
        with open(self.path(relative), encoding="utf-8") as handle:
            return handle.read()

    def git(self, *args: str) -> str:
        """Run ``git`` in the canon repository; returns stripped stdout."""
        if not self._canon_root:
            raise FixtureRefused("no canon repository: call canon() first")
        return self._git(*args)

    def canon(self, files: Mapping[str, str], *, message: str = "fixture canon",
              ref: str = "main") -> str:
        """Write a fresh git canon and return its commit.

        The canon is a private repository under the fixture root.  ``ref`` is a
        local branch; a matching ``refs/remotes/origin/<ref>`` is set so the
        core's authenticator check sees the canonical branch without a network
        remote, exactly as a consumer's checkout would after a fetch.
        """
        if not isinstance(files, Mapping) or not files:
            raise FixtureRefused("canon files must be a non-empty mapping")
        if not _IDENT.match(ref):
            raise FixtureRefused("canon ref must be a plain branch name: %r" % (ref,))
        root = os.path.join(self.root, "canon")
        if os.path.isdir(root):
            shutil.rmtree(root)
        os.makedirs(root)
        for relative, text in files.items():
            if not isinstance(relative, str) or not isinstance(text, str):
                raise FixtureRefused("canon files must map strings to strings")
            destination = os.path.join(root, _relative(relative))
            os.makedirs(os.path.dirname(destination) or root, exist_ok=True)
            with open(destination, "w", encoding="utf-8") as handle:
                handle.write(text)
        self._canon_root, self._canon_ref = root, ref
        self._git("init", "-q", "-b", ref)
        self._git("add", "-A")
        self._git("-c", "user.name=fixture", "-c", "user.email=fixture@ameesh.invalid",
                  "commit", "-q", "-m", message)
        commit = self._git("rev-parse", "HEAD")
        self._git("update-ref", "refs/remotes/origin/%s" % ref, commit)
        self._canon_commit = commit
        return commit

    # -- named read views --------------------------------------------------
    def read_view(self, view: str, columns: Sequence[str]) -> list:
        """Rows of one admitted named view, with explicit columns (never ``*``)."""
        if view not in ADMITTED_VIEWS:
            raise FixtureRefused("view %r is not an admitted named view" % (view,))
        names = tuple(str(column) for column in columns)
        if not names or any(not _IDENT.match(name) for name in names):
            raise FixtureRefused("explicit plain column names are required: %r"
                                 % (list(columns),))
        query = "SELECT %s FROM %s" % (", ".join(names), view)
        try:
            return self.db.query(query)
        except FixtureRefused:
            raise
        except Exception as exc:  # noqa: BLE001 — one stable public error
            raise FixtureError("read_view(%s): %s" % (view, exc)) from exc

    # -- agent qualification states (1.7, #8341) --------------------------
    def agent(self, name: str, *, host: Optional[str] = None,
              harness: str = states_mod.DEFAULT_HARNESS,
              model: str = states_mod.DEFAULT_MODEL, team: str = states_mod.DEFAULT_TEAM,
              responsible: str = states_mod.DEFAULT_RESPONSIBLE,
              governed: bool = True) -> dict:
        """Register ``name`` in the fixture registry and return its state report.

        A governed agent (the default) pins the fixture canon commit (the
        one returned by :meth:`canon`, else a placeholder), has a fresh canon
        state on ``host`` and an admitted placement, and holds no lease: it
        is claimable.  ``host`` defaults to the agent's own
        ``fixture-host-<name>``, shortened with a digest of the name when the
        registry bound would be exceeded: the canon state belongs to a host,
        so agents given the same explicit host share their canon states.
        ``governed=False`` registers a row with no canon reference and no
        placement verdict.  Calling it again rewrites the declared profile; it
        refuses while the agent holds a live lease and releases an expired one.
        """
        name = _agent_name(name)
        host = states_mod.default_host(name) if host is None else host
        if not isinstance(host, str) or not config_mod.NAME_RE.match(host):
            raise FixtureRefused("host must be a plain host name: %r" % (host,))
        return self._state_call(lambda db: states_mod.register(
            self, db, name, host=host, harness=harness, model=model,
            team=team, responsible=responsible, governed=bool(governed)))

    def agent_state(self, name: str, state: str, **options) -> dict:
        """Put the registered agent ``name`` into ``state``; return the report.

        ``state`` is one of :data:`AGENT_STATES`.  The state is reached by the
        core's own code on this fixture's database only, then read back with
        the read-only agent observation; a state that is not observed raises
        :class:`FixtureStateError`.  The report carries ``agent``, ``state``,
        ``lease``, ``canon``, ``placement``, ``reasons`` (the observation's
        admission reasons) and ``spend``; the budget states add ``account``,
        ``spend_key``, ``reservation`` and ``budget``, and ``cost`` adds
        ``cost``.  Each state has its reverse (``lease_free``, ``canon_fresh``,
        ``placement_admitted``, ``spend_clear``).  A state touches only this
        agent's rows and the named billing account, except the canon states,
        which touch the canon state of the agent's host.  An option the state
        does not take is refused.
        """
        name = _agent_name(name)
        if state not in AGENT_STATES:
            raise FixtureRefused("unknown agent state %r: one of %s"
                                 % (state, ", ".join(AGENT_STATES)))
        allowed = states_mod.STATE_OPTIONS[state]
        for key, value in options.items():
            if key not in allowed:
                raise FixtureRefused("state %s takes no option %r (options: %s)"
                                     % (state, key, ", ".join(allowed) or "none"))
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                raise FixtureRefused("state option %s must be a string or a number"
                                     % key)
        return self._state_call(lambda db: states_mod.reach(
            self, db, name, state, options))

    # -- billing account envelope (#10248) --------------------------------
    def account_budget(self, account: str, usd_per_day: float, *,
                       tz: Optional[str] = None) -> dict:
        """Set the daily envelope of ``account`` and return its day usage.

        The envelope is the core's per-billing-account daily cap, written
        through the same ``account_put`` as ``ameesh budget set --account``,
        on this fixture's database only.  No agent, reservation or cost row is
        created or needed: this is the qualification path for a module test
        that only needs the cap in place.  ``account`` is a plain billing
        account name, ``usd_per_day`` a finite amount strictly above zero and
        ``tz`` an IANA zone (a new envelope defaults to ``Europe/Paris``; an
        existing one keeps its zone when ``tz`` is omitted).  An invalid call is
        refused with :class:`FixtureRefused` before any write.  Calling it
        again replaces the cap and, when given, the zone; the same values leave
        the envelope unchanged.

        The report carries ``schema`` (:data:`ACCOUNT_BUDGET_SCHEMA`),
        ``billing_account``, ``usd``, ``tz``, ``period``, ``reset_ts``,
        ``settled``, ``reserved``, ``kept`` and ``remaining``, read with the
        core's own usage at the write's instant.
        """
        account = _billing_account(account)
        amount = _positive_usd(usd_per_day, "usd_per_day")
        zone = _iana_zone(tz) if tz is not None else None
        return self._state_call(lambda db: states_mod.put_account_budget(
            db, account, amount, tz=zone))

    # -- Process lots (#10058) ------------------------------------------
    def process_lot(self, module: str, *, project: str, assignee: str, lot_type: str,
                    stage: Optional[str] = None,
                    title: str = "fixture process lot") -> dict:
        """Create a lot pinned on the Pipeline ``module`` and return its report.

        The lot is created and pinned by the documented public sequence, run
        as the installed executables: ``ameesh work add`` (``project``,
        ``assignee``, ``lot_type``, ``title``), then ``ameesh module <module>
        adopt`` signed by ``assignee`` — the first pin, at the card's
        ``initial`` stage, with no approval and no revision transfer.  The
        canon must already activate ``module`` for ``project`` (``canon()``
        then ``canon sync``), ``assignee`` must be registered, and
        ``lot_type`` must be one of the card's ``types``.

        With ``stage`` other than the initial one, the pinned lot is then moved
        to that stage and to the core it projects, on this fixture's database
        only, with one journal line that is not a receipt; the next command is
        the consumer's own, through ``ameesh module <module> advance``.  A
        stage whose core releases the lot (merged, promoted, delivered,
        closed) is refused: a real transition writes those.  No verifier is
        installed or replaced.  The report carries ``schema``
        (:data:`PROCESS_LOT_SCHEMA`), ``lot``, ``module``, ``project``,
        ``assignee``, ``type``, ``initial``, ``prepared`` and the registry
        state: ``work_item_id``, ``state``, ``workflow_ref``,
        ``workflow_stage``, ``workflow_version``, ``version`` (the journal's
        optimistic version) and ``receipts``.
        """
        module = _plain(module, "module", config_mod.NAME_RE)
        project = _plain(project, "project", config_mod.NAME_RE)
        assignee = _agent_name(assignee)
        lot_type = _plain(lot_type, "lot_type", _STAGE)
        if stage is not None:
            stage = _plain(stage, "stage", _STAGE)
        if (not isinstance(title, str) or not title.strip() or "\n" in title
                or title.startswith("-")):
            raise FixtureRefused("title must be a non-empty single line, not an option")
        return self._state_call(lambda db: process_mod.prepare(
            self, db, module, project=project, assignee=assignee,
            lot_type=lot_type, stage=stage, title=title))

    def _state_call(self, call):
        if not self._ready:
            raise FixtureRefused("fixture not created")
        if self._db is None:
            self._db = self.connect()
        try:
            return call(self._db)
        except FixtureError:
            raise
        except states_mod.StateNotReached as exc:
            raise FixtureStateError(self._redact(str(exc))) from None
        except Exception as exc:  # noqa: BLE001 — one stable public error
            raise FixtureStateError(self._redact("%s: %s" % (type(exc).__name__, exc))) \
                from None

    def _redact(self, text: str) -> str:
        """Remove the DSNs and their password from a message."""
        secrets_found = [self._dsn, self.admin_dsn]
        for dsn in filter(None, (self.admin_dsn, self._dsn)):
            try:
                password, _dsn = dsn_mod.split_password(dsn)
            except dsn_mod.DsnError:
                password = ""
            if password:
                secrets_found.append(password)
        for secret in sorted(filter(None, secrets_found), key=len, reverse=True):
            text = text.replace(secret, "<redacted>")
        return text

    # -- internals ---------------------------------------------------------
    @property
    def _ready(self) -> bool:
        return self._created or (self._attached and not self._closed)

    def _make_root(self) -> None:
        self._root = self._root or tempfile.mkdtemp(prefix="ameesh-fixture-")
        self._root = os.path.abspath(self._root)
        for relative in ("state", "v0state", "conf", "canon"):
            os.makedirs(os.path.join(self._root, relative), exist_ok=True)
        self._write_config()

    def _probe_attached(self) -> dict:
        """Read-only: the schema exists and carries the migration inventory.

        The connection is opened as a reader: admitting a writer is the
        installed executables' decision, never the fixture's.
        """
        cfg = config_mod.load(env=self.env())
        try:
            connection = db_mod.connect(cfg, writer=False)
        except db_mod.Unavailable as exc:
            raise FixtureError(self._redact("cannot connect to the attached database: %s"
                                            % exc)) from None
        try:
            row = connection.query(_ATTACH_PROBE, (self._schema, self._schema))[0]
            if not row.get("present"):
                raise FixtureRefused("schema %r does not exist in the attached database"
                                     % self._schema)
            if not row.get("inventory"):
                raise FixtureRefused("schema %r carries no migration inventory "
                                     "(schema_migrations)" % self._schema)
            inventory = connection.query(
                "SELECT count(*) AS migrations, max(version) AS latest"
                " FROM %s.schema_migrations" % db_mod.quote_ident(self._schema))[0]
        except FixtureError:
            raise
        except Exception as exc:  # noqa: BLE001 — one stable public error
            raise FixtureError(self._redact("attached schema probe failed: %s: %s"
                                            % (type(exc).__name__, exc))) from None
        finally:
            connection.close()
        latest = inventory.get("latest")
        return {"schema": ATTACH_SCHEMA, "database": str(row.get("database") or ""),
                "database_schema": self._schema,
                "migrations": int(inventory.get("migrations") or 0),
                "latest": int(latest) if latest is not None else None}

    @property
    def _config_path(self) -> str:
        return os.path.join(self._root, "config.json")

    def _write_config(self) -> None:
        with open(self._config_path, "w", encoding="utf-8") as handle:
            handle.write("{}\n")

    def _migrate(self) -> None:
        if self._attached:
            raise FixtureRefused("an attached fixture never migrates the consumer's database")
        done = self.run(self.executable, "migrate", timeout=600)
        if done.returncode != 0:
            raise FixtureError("ameesh migrate refused (exit %d): %s"
                               % (done.returncode, (done.stderr or "").strip()[-800:]))

    def _admin(self, statement: str) -> None:
        """Run one administrative statement on the consumer's server."""
        if self._attached:
            raise FixtureRefused("an attached fixture runs no administrative statement")
        try:
            import psycopg  # type: ignore
        except ImportError:
            self._admin_psql(statement)
            return
        try:
            with psycopg.connect(self.admin_dsn, autocommit=True) as connection:
                connection.execute(statement)
        except Exception as exc:  # noqa: BLE001 — one stable public error
            raise FixtureError("admin statement failed: %s" % exc) from exc

    def _admin_psql(self, statement: str) -> None:
        try:
            password, dsn = dsn_mod.split_password(self.admin_dsn)
        except dsn_mod.DsnError as exc:
            raise FixtureError("admin DSN cannot be passed to psql safely: %s"
                               % exc) from exc
        env = dict(os.environ)
        if password:
            # The DSN is a secret: psql reads the password from PGPASSWORD, so
            # it never appears in argv (ps, /proc/<pid>/cmdline).
            env["PGPASSWORD"] = password
        try:
            done = subprocess.run(
                ["psql", "-w", "-v", "ON_ERROR_STOP=1", "-d", dsn,
                 "-c", statement],
                capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FixtureError("psql admin statement failed to run: %s" % exc) from exc
        if done.returncode != 0:
            raise FixtureError("psql admin statement refused (exit %d): %s"
                               % (done.returncode, (done.stderr or "").strip()[-800:]))

    def _drop(self) -> None:
        if self._attached:
            raise FixtureRefused("an attached fixture never drops the consumer's database")
        name = (self._database or "").strip()
        if (len(name) > _MAX_DB_NAME or not _DB_NAME.match(name)
                or not name.startswith(self.prefix)):
            raise FixtureRefused("refusing to drop a database this fixture did not create: %r"
                                 % (name,))
        try:
            self._admin("DROP DATABASE IF EXISTS \"%s\" WITH (FORCE)" % name)
        finally:
            self._created = False

    def _git(self, *args: str) -> str:
        env = dict(os.environ)
        env.update({
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture@ameesh.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture@ameesh.invalid",
        })
        done = subprocess.run(["git", "-C", self._canon_root, *args],
                              capture_output=True, text=True, env=env, timeout=60)
        if done.returncode != 0:
            raise FixtureError("git %s failed: %s"
                               % (" ".join(args), (done.stderr or "").strip()[-500:]))
        return done.stdout.strip()


def _command(executable: Sequence[str]) -> tuple:
    """A string command is one executable; a sequence is kept as given."""
    if isinstance(executable, str):
        return (executable,)
    return tuple(executable)


def _agent_name(name: str) -> str:
    """An agent name for the state helpers (a plain registry name)."""
    if not isinstance(name, str) or not config_mod.NAME_RE.match(name):
        raise FixtureRefused("agent name must be a plain registry name: %r" % (name,))
    return name


def _billing_account(account: str) -> str:
    """A billing account name, with the core's own pattern (#10248)."""
    if not isinstance(account, str) or not accounts_mod.BILLING_RE.match(account):
        raise FixtureRefused("billing account must be a plain name: %r" % (account,))
    return account


def _positive_usd(value, what: str) -> float:
    """A finite amount strictly above zero, refused before any write (#10248)."""
    if isinstance(value, bool):
        raise FixtureRefused("%s must be a finite number > 0: %r" % (what, value))
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise FixtureRefused("%s must be a finite number > 0: %r"
                             % (what, value)) from None
    if not math.isfinite(number) or number <= 0:
        raise FixtureRefused("%s must be a finite number > 0: %r" % (what, value))
    return number


def _iana_zone(tz: str) -> str:
    """An IANA zone name, refused before any write (#10248)."""
    if not isinstance(tz, str):
        raise FixtureRefused("tz must be an IANA zone name: %r" % (tz,))
    try:
        zoneinfo.ZoneInfo(tz)
    except (ValueError, zoneinfo.ZoneInfoNotFoundError):
        raise FixtureRefused("tz must be an IANA zone name: %r" % (tz,)) from None
    return tz


def _plain(value, what: str, pattern) -> str:
    """A plain name for a Process lot option."""
    if not isinstance(value, str) or not pattern.match(value):
        raise FixtureRefused("%s must be a plain name: %r" % (what, value))
    return value


def _relative(relative: str) -> str:
    """A safe relative path under the fixture root."""
    if not isinstance(relative, str) or not relative:
        raise FixtureRefused("a relative path is required")
    if os.path.isabs(relative):
        raise FixtureRefused("absolute path refused: %r" % (relative,))
    normal = os.path.normpath(relative)
    if normal == ".." or normal.startswith(".." + os.sep):
        raise FixtureRefused("path leaves the fixture root: %r" % (relative,))
    return normal
