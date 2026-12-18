# SPDX-License-Identifier: AGPL-3.0-only
"""Accès Postgres pour agent-mesh.

Deux pilotes, une seule interface :

* **psycopg** (v3) s'il est importable : le chemin nominal, LISTEN/NOTIFY natif ;
* **psql** sinon : le binaire libpq, présent partout où Postgres est utilisé.
  Les requêtes sont alors exécutées par un sous-processus `psql`, les SELECT
  encapsulés en `json_agg` et les notifications lues sur un `psql` persistant
  qui écoute (`LISTEN` + `SELECT pg_sleep(...)`) — vérifié sur le conteneur.

Règles communes :

* les requêtes sont écrites avec des marqueurs `%s` (style psycopg) ; le pilote
  psql les remplace par des littéraux SQL échappés (`'` doublé, jamais de
  concaténation de chaîne non contrôlée) ;
* `query()` renvoie une liste de dicts, `execute()` un nombre de lignes (0 avec
  psql : utiliser `query()` avec `RETURNING` quand le compte importe) ;
* `script()` applique un script multi-instructions dans une transaction ;
* `transaction()` ouvre une transaction explicite (BEGIN … COMMIT, ROLLBACK
  sur exception) dont l'objet rendu a la même interface `query()` /
  `execute()` : lectures, contrôles et écritures entre les deux voient le
  même état, et les verrous pris (`pg_advisory_xact_lock`, `FOR UPDATE`)
  tiennent jusqu'au COMMIT. psycopg : `Connection.transaction()` ; psql :
  une session `psql` persistante sur des tubes (`_PsqlTransaction`).
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import json
import os
import pty
import queue
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from decimal import Decimal
from typing import Any, Iterable, Sequence, Union


from . import admission_lock
from . import dsn as dsn_mod
from .config import Config, mask_dsn

#: sonde de connexion ET de schéma (L61) : une seule requête pour les deux
_SCHEMA_PROBE = "SELECT to_regclass('agent_registry') IS NOT NULL AS ok"
_SQL_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
#: modes de transaction acceptés par `transaction(isolation=…, read_only=…)`.
#: Liste fermée : aucune valeur d'appelant n'entre dans le SQL de `BEGIN`.
_ISOLATION_LEVELS = frozenset((
    "SERIALIZABLE", "REPEATABLE READ", "READ COMMITTED", "READ UNCOMMITTED"))


def transaction_modes(*, isolation: str | None = None,
                      read_only: bool = False) -> str:
    """Les modes d'une transaction (`BEGIN ISOLATION LEVEL … READ ONLY`).

    `isolation` est validé contre une liste fermée ; une valeur inconnue lève
    `ValueError`. Rend '' quand aucun mode n'est demandé."""
    modes = []
    if isolation is not None:
        level = str(isolation).strip().upper()
        if level not in _ISOLATION_LEVELS:
            raise ValueError("unknown transaction isolation level: %r" % (isolation,))
        modes.append("ISOLATION LEVEL " + level)
    if read_only:
        modes.append("READ ONLY")
    return ", ".join(modes)
_NOTIFY_RE = re.compile(
    r'^Asynchronous notification "([^"]+)" with payload "(.*)" received from server process'
)
_LISTEN_SLEEP = 31536000  # un an : le processus meurt avec l'exécuteur
_CONNECT_HINTS = (
    "could not connect",
    "connection refused",
    "connection to server",
    "no such file or directory",
    "timeout expired",
    "server closed the connection",
    # coupure en cours de requête ou de session (L72) : réseau, VPN, serveur
    # redémarré — même famille que l'échec de connexion
    "could not receive data",
    "could not send data",
    "connection timed out",
    "no route to host",
    "network is unreachable",
    "ssl syscall",
    "ssl connection has been closed",
    "terminating connection",
    "the database system is starting up",
    "the database system is shutting down",
    "connection is lost",
    "connection is closed",
    "connection already closed",
    "consuming input failed",
    "password authentication failed",
    "database \"",
    "role \"",
    "n'a pas pu",
)


#: code SQLSTATE de PostgreSQL pour une violation d'unicité
UNIQUE_VIOLATION = "23505"
#: code SQLSTATE de PostgreSQL pour un interblocage détecté (#1496)
DEADLOCK_DETECTED = "40P01"
#: code SQLSTATE d'une requête annulée — dont `statement_timeout` (#3631)
QUERY_CANCELED = "57014"
#: une ligne de sévérité psql en verbosité `verbose` : « ERROR:  23505: … ».
#: Le libellé de sévérité est traduit par le client (`ERREUR` en français) :
#: on ne le reconnaît pas à son nom, mais à la forme « <mot>: <code>: » — le
#: code, lui, ne dépend pas de la locale.
_ERROR_LINE_RE = re.compile(r"^\w+:\s+([0-9A-Z]{5}):", re.MULTILINE)
#: classes SQLSTATE qui ne sont pas des erreurs : succès (00), avertissement
#: (01), absence de données (02). psql peut imprimer un NOTICE 00000 avant
#: l'erreur qui fait échouer le script : ce n'est pas lui qui classe l'échec
#: (codex #478 r3).
_NON_ERROR_CLASSES = frozenset(("00", "01", "02"))
#: le champ structuré « CONSTRAINT NAME: x » (psql, client en locale C) ; il
#: porte le nom de l'index même quand celui-ci n'est pas une contrainte.
_CONSTRAINT_LINE_RE = re.compile(r"^CONSTRAINT NAME:[ \t]+(\S.*?)[ \t]*$", re.MULTILINE)


def _error_state(stderr: str) -> tuple[str, int] | None:
    """(code SQLSTATE, position) de la PREMIÈRE ligne de sévérité du rapport
    dont la classe n'est ni 00 (succès), ni 01 (avertissement), ni 02
    (absence de données) ; `None` si le rapport n'en porte aucune.

    La sévérité peut être traduite (`ERREUR` en français) : seule la forme de
    la ligne tranche, jamais son libellé (codex #478 r3)."""
    for match in _ERROR_LINE_RE.finditer(stderr):
        if match.group(1)[:2] not in _NON_ERROR_CLASSES:
            return match.group(1), match.start()
    return None


def _constraint_name(stderr: str, start: int) -> str | None:
    """Le nom de contrainte du rapport d'erreur, ou `None` : le DERNIER champ
    « CONSTRAINT NAME: » placé après la ligne de sévérité qui commence en
    `start` (codex #478 r3).

    psql écrit ses champs structurés après le message, DETAIL, HINT et
    CONTEXT : un message multiligne qui recopie ce libellé reste avant le
    vrai champ, seul retenu."""
    name = None
    for match in _CONSTRAINT_LINE_RE.finditer(stderr, start):
        name = match.group(1)
    return name


class DbError(RuntimeError):
    """Erreur SQL ou de protocole. `sqlstate` et `constraint` : le code du
    serveur et le nom de la contrainte violée, quand le pilote les donne
    (psycopg par ses diagnostics, psql par ses champs `verbose`) ; None
    sinon. Le texte du message ne sert jamais à classifier : il dépend de
    `lc_messages` du serveur (codex #478 r2).

    #3631 : `sql` et `elapsed_ms` nomment l'instruction qui a échoué et sa
    durée, quand le pilote les a mesurées — un `statement_timeout` ne dit pas
    quelle requête a expiré, et c'est ce que la passe de redésignation perdait
    sans le dire. Le message reste inchangé (aucune classification par son
    texte)."""

    def __init__(self, message, *, sqlstate: str | None = None,
                 constraint: str | None = None,
                 sql: str | None = None,
                 elapsed_ms: float | None = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.constraint = constraint
        self.sql = sql
        self.elapsed_ms = elapsed_ms


def is_unique_violation(exc: BaseException, constraint: str | None = None) -> bool:
    """`exc` est-elle la violation d'unicité de `constraint` (ou d'une
    contrainte quelconque quand il est None) ?

    Seuls le code SQLSTATE 23505 et le nom EXACT de la contrainte tranchent
    (codex #478 r2) : le texte du message est traduit par le serveur
    (`lc_messages`), et une sous-chaîne confondrait
    `work_items_migration_repo_idx` avec
    `work_items_migration_repo_idx_other` — une violation de cette autre
    contrainte ne doit pas être retentée en contention."""
    if not isinstance(exc, DbError) or exc.sqlstate != UNIQUE_VIOLATION:
        return False
    if constraint is None:
        return True
    return exc.constraint == constraint


def is_deadlock(exc: BaseException) -> bool:
    """`exc` est-elle l'interblocage détecté par le serveur (#1496) ? La
    transaction victime est annulée en entier ; seul le code SQLSTATE
    tranche, jamais le texte (traduit selon `lc_messages`)."""
    return isinstance(exc, DbError) and exc.sqlstate == DEADLOCK_DETECTED


class Unavailable(DbError):
    """La base n'est pas joignable (ou le pilote n'existe pas).

    Panne passagère pour l'exécuteur (L72) : il réessaie avec une attente
    croissante au lieu de s'arrêter."""


class ClientTimeout(Unavailable):
    """Le délai client a expiré avant la réponse du serveur (L72).

    Distinct d'`Unavailable` pour qu'un appelant puisse nommer un audit non
    concluant (délai) au lieu d'un refus de droit (#10345) ; tout `except
    Unavailable` existant continue de l'attraper."""


class SchemaMissing(DbError):
    """La base répond mais les tables agent-mesh ne sont pas migrées."""


# --------------------------------------------------------------------------
# compteur d'allers-retours (L61)
# --------------------------------------------------------------------------

class Trace:
    """Compte les connexions et les allers-retours d'un processus.

    Un aller-retour, c'est un échange client → serveur → client : une requête,
    une instruction, un lot en pipeline (`query_batch`), un sous-processus
    `psql`. Les connexions sont comptées à part (TCP + TLS + authentification :
    plusieurs allers-retours réseau à elles seules).

    `AMEESH_DB_TRACE=FICHIER` (ou `stderr`) : à la sortie du processus, une
    ligne JSON `{"connects", "round_trips", "statements"}` y est ajoutée — c'est
    ce que lisent les tests qui bornent le nombre de requêtes d'une commande.
    Les compteurs couvrent toute la vie du processus ; seules les 1024
    dernières instructions sont conservées, y compris dans un runner qui
    reste vivant plusieurs jours (#4801).
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.connects = 0
        self.round_trips = 0
        self.statements: deque[str] = deque(maxlen=1024)

    def connect(self) -> None:
        self.connects += 1

    def trip(self, sql: str = "") -> None:
        self.round_trips += 1
        self.statements.append(" ".join(str(sql).split())[:160])

    def snapshot(self) -> dict:
        return {"connects": self.connects, "round_trips": self.round_trips,
                "statements": list(self.statements)}


TRACE = Trace()


def _trace_dump() -> None:
    target = os.environ.get("AMEESH_DB_TRACE", "")
    if not target:
        return
    line = json.dumps(dict(TRACE.snapshot(), argv=sys.argv[1:]),
                      ensure_ascii=False)
    try:
        if target in ("1", "stderr"):
            sys.stderr.write(line + "\n")
        else:
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        pass


if os.environ.get("AMEESH_DB_TRACE"):
    import atexit
    atexit.register(_trace_dump)


# #5976 : nom d'application de chaque session, pour attribuer les sessions
# dans `pg_stat_activity` (`ameesh/<famille>/<agent ou rôle>@<hôte>`). Posé en
# `fallback_application_name` (psycopg) ou en PGAPPNAME (psql, seulement s'il
# est absent) : un `application_name` du DSN ou de l'environnement reste
# maître. La famille et l'agent viennent de l'appelant, jamais du DSN : aucun
# secret dans le nom.
_APP_DEFAULT = {"family": None, "who": None}
_APP_SCOPE: contextvars.ContextVar = contextvars.ContextVar(
    "ameesh_db_application", default=None)
#: NAMEDATALEN - 1 : le serveur tronque au-delà
APPLICATION_NAME_MAX = 63
_APP_UNSAFE = re.compile(r"[^A-Za-z0-9._:+-]")


def set_application(family: str, who: str | None = None) -> None:
    """Famille (et agent ou rôle) par défaut des sessions de ce processus."""
    _APP_DEFAULT["family"] = family or None
    if who is not None:
        _APP_DEFAULT["who"] = who or None


@contextlib.contextmanager
def application(family: str | None = None, who: str | None = None):
    """Famille (et agent) des sessions ouvertes dans ce bloc, pour ce fil ou
    cette tâche seulement ; le reste vient du défaut du processus."""
    previous = _APP_SCOPE.get()
    merged = dict(previous or {})
    if family:
        merged["family"] = family
    if who:
        merged["who"] = who
    token = _APP_SCOPE.set(merged)
    try:
        yield
    finally:
        _APP_SCOPE.reset(token)


def set_command_application(command: str) -> None:
    """Famille d'une commande en ligne : `cli.<commande>`, ou `timer.<rôle>`
    sous une minuterie de rôle (`ameesh role run` pose AMEESH_ROLE)."""
    role = (os.environ.get("AMEESH_ROLE") or "").strip()
    set_application("timer.%s" % role if role else "cli.%s" % command)


def _app_part(value: str | None, fallback: str) -> str:
    text = _APP_UNSAFE.sub("_", str(value or "").strip())
    return text or fallback


def application_name() -> str:
    """`ameesh/<famille>/<agent ou rôle>@<hôte>`, ASCII, au plus 63 octets."""
    scope = _APP_SCOPE.get() or {}
    family = scope.get("family") or _APP_DEFAULT["family"]
    who = (scope.get("who") or _APP_DEFAULT["who"]
           or os.environ.get("AMEESH_ROLE") or os.environ.get("AGENT_MAIL_NAME"))
    try:
        host = socket.gethostname().split(".", 1)[0]
    except OSError:
        host = ""
    head = "ameesh/%s/" % _app_part(family, "cli")
    tail = "@%s" % _app_part(host, "-")
    who = _app_part(who, "-")
    # trop long : l'agent est raccourci d'abord, l'hôte reste lisible
    room = max(1, APPLICATION_NAME_MAX - len(head) - len(tail))
    return (head + who[:room] + tail)[:APPLICATION_NAME_MAX]


def startup_options(cfg: Config, existing: str = "") -> str:
    """Les réglages de session passés DANS le paquet de démarrage (`options`
    libpq) plutôt qu'en `SET` après connexion : zéro aller-retour de plus.

    `existing` : les options déjà voulues par l'utilisateur (paramètre
    `options` du DSN ou PGOPTIONS), conservées devant les nôtres.
    """
    parts = [existing.strip()] if existing and existing.strip() else []
    if cfg.schema != "public" or getattr(cfg, "pin_schema", False):
        # Schéma autoportant : pas de repli sur public, sinon un
        # `CREATE TABLE IF NOT EXISTS` verrait la table de public et ne
        # créerait rien (isolation des tests et des chantiers). #10234 :
        # `pin_schema` l'impose aussi pour public, après les options
        # existantes (le dernier `-c` l'emporte).
        parts.append("-c search_path=%s" % quote_ident(cfg.schema))
    if cfg.statement_timeout_ms and cfg.statement_timeout_ms > 0:
        # Sans lui, une requête qui pend (réseau, verrou) bloquerait le
        # battement de bail et laisserait un harnais tourner sans bail.
        parts.append("-c statement_timeout=%d" % int(cfg.statement_timeout_ms))
    if getattr(cfg, "read_only", False):
        # L304 : toute écriture est refusée par le serveur lui-même
        parts.append("-c default_transaction_read_only=on")
    # #3503 : le JIT de Postgres. Sur de très petites tables, un plan dont le
    # coût estimé dépasse `jit_above_cost` (100 000) est compilé au lieu d'être
    # exécuté : `_unreachable_lots` (coût estimé 1,26 M, 22 lots et 51 agents)
    # passait de 0,2 s à 42 s, et toutes les passes de réassignation des
    # relecteurs expiraient. Le JIT ne rapporte rien à ces volumes : il est
    # coupé dans CHAQUE session d'ameesh, après les réglages de l'utilisateur
    # (un `-c jit=on` du DSN ou de PGOPTIONS ne peut pas le rallumer).
    # #10793 : keepalives TCP du serveur vers une base distante (avant jit,
    # qui reste le dernier réglage)
    parts.extend("-c %s=%d" % item for item in server_keepalive_settings(cfg))
    parts.append("-c jit=off")
    return " ".join(parts)


#: #10793 : keepalives TCP côté serveur. Un poste qui redémarre ou se met en
#: veille ne ferme pas ses sockets ; avec les défauts du noyau (7200 s, puis
#: 9 sondes de 75 s), le serveur garde ses sessions ~2 h 10 et les compte dans
#: `rolconnlimit` : le 18/12 sur le mesh d'un client, le rôle d'un hôte était à
#: 12/12 et `ameesh attach` refusait (`too many connections for role`). Avec
#: 60 + 6 × 10 s, une session morte part en ~2 min. Les keepalives de la DSN
#: (`keepalives_idle=…`) sont ceux du client : ils ne servent à rien quand le
#: client est mort. Ces réglages sont USERSET : la session les pose elle-même,
#: sans droit sur le rôle (aucun `ALTER ROLE`).
SERVER_KEEPALIVES = (("tcp_keepalives_idle", 60),
                     ("tcp_keepalives_interval", 10),
                     ("tcp_keepalives_count", 6))


def server_keepalive_settings(cfg: Config) -> tuple:
    """Les keepalives serveur à poser dans la session, ou `()`.

    Automatique (`server_keepalives` absent) : seulement vers une base
    distante. Une socket Unix n'a pas de keepalive, et le pool PgBouncer local
    (socket ou boucle locale) refuse un `-c` qu'il ne suit pas (#3745) : sa
    session serveur est celle du pool, vivant, pas celle du poste."""
    wanted = getattr(cfg, "server_keepalives", None)
    if wanted is None:
        wanted = is_remote(cfg)
    return SERVER_KEEPALIVES if wanted else ()


def execute_without_statement_timeout(db, sql: str) -> None:
    """Exécute une instruction avec `statement_timeout = 0` explicite (#4822).

    `statement_timeout_ms = 0` à la connexion veut dire « l'application n'en
    pose pas » : il ne neutralise pas un délai hérité du rôle, de la base, de
    `PGOPTIONS` ou du paramètre `options=` du DSN. Un geste qui ne doit pas
    être annulé (le checkpoint d'un DROP DATABASE) pose donc le zéro dans la
    session elle-même :

    * psycopg garde la session : `SET statement_timeout = 0`, puis
      l'instruction ;
    * le pilote psql ouvre un processus par `execute` : un `SET` séparé serait
      perdu. Les deux instructions partent dans un même `psql -f -`, qui
      autocommit chacune (aucun bloc de transaction autour de DROP DATABASE).

    Le délai client du pilote psql, borné par la configuration, est retiré
    pour la même raison. ``sql`` est une instruction unique.
    """
    if getattr(db, "name", "") == "psql":
        # le client doit attendre aussi longtemps que le serveur : le
        # checkpoint d'un DROP peut durer plusieurs minutes.
        db._client_timeout = None
        proc = db._run(["-f", "-"],
                       stdin="SET statement_timeout = 0;\n%s;\n" % sql)
        if proc.returncode != 0:
            raise db._fail(proc)
        return
    db.execute("SET statement_timeout = 0")
    db.execute(sql)


def dsn_has_options(dsn: str) -> bool:
    """Le DSN fixe-t-il déjà `options` (il primerait sur PGOPTIONS) ?"""
    if "://" in dsn:
        return bool(re.search(r"[?&]options=", dsn))
    return bool(re.search(r"(?:^|\s)options\s*=", dsn))


def _remote_host(host: str) -> bool:
    host = (host or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or host.startswith("/") or host.startswith("@"):
        return False
    return host not in ("localhost", "127.0.0.1", "::1") and not host.startswith("127.")


def _service_entry(name: str, env) -> dict:
    """Les paramètres du service `name` (#10793), lus comme libpq : le fichier
    de `PGSERVICEFILE` ou `~/.pg_service.conf`, puis `pg_service.conf` de
    `PGSYSCONFDIR` (ou des emplacements usuels du système) ; le premier
    fichier qui nomme le service décide. `{}` si aucun ne le nomme."""
    files = [env.get("PGSERVICEFILE") or os.path.expanduser("~/.pg_service.conf")]
    if env.get("PGSYSCONFDIR"):
        files.append(os.path.join(env["PGSYSCONFDIR"], "pg_service.conf"))
    else:
        files += ["/etc/postgresql-common/pg_service.conf", "/etc/pg_service.conf",
                  "/etc/sysconfig/pgsql/pg_service.conf"]
    for path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            continue
        found, entry = False, {}
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                if found:
                    break
                found = line[1:-1].strip() == name
            elif found and "=" in line:
                key, _, value = line.partition("=")
                entry[key.strip()] = value.strip()
        if found:
            return entry
    return {}


def _destinations(cfg: Config, env=None) -> list[str]:
    """Les adresses que libpq joindrait (#10793) : chaque paramètre vient de
    la DSN, sinon du service (`service=` ou `PGSERVICE`), sinon de
    l'environnement (`PGHOST`, `PGHOSTADDR`) ; `hostaddr`, quand il est posé,
    est l'adresse réellement jointe."""
    env = os.environ if env is None else env
    dsn = cfg.dsn or ""
    try:
        hosts = dsn_mod.hosts(dsn)
        hostaddr = dsn_mod.parameter(dsn, "hostaddr")
        service = dsn_mod.parameter(dsn, "service")
    except dsn_mod.DsnError:
        hosts, hostaddr, service = [], None, None
    entry = _service_entry(service or env.get("PGSERVICE", ""), env) \
        if (service or env.get("PGSERVICE")) else {}
    hostaddr = hostaddr or entry.get("hostaddr") or env.get("PGHOSTADDR")
    if hostaddr:
        return hostaddr.split(",")
    if not hosts:
        hosts = (entry.get("host") or env.get("PGHOST", "")).split(",")
    return hosts


def is_remote(cfg: Config) -> bool:
    """La base est-elle hors de cette machine (ni socket Unix, ni boucle locale) ?

    #6869 : un DSN multi-hôtes est distant dès qu'UN de ses hôtes l'est ; le
    premier hôte ne décide plus pour les autres. #10793 : un service libpq
    (`service=`, `PGSERVICE`) et `hostaddr`/`PGHOSTADDR` sont lus comme libpq
    les lit."""
    return any(_remote_host(host) for host in _destinations(cfg))


# --------------------------------------------------------------------------
# échappement
# --------------------------------------------------------------------------

def quote_ident(name: str) -> str:
    """Identifiant SQL sûr (noms de schéma, de canal) : refus sinon."""
    if not _SQL_IDENT.match(name or ""):
        raise DbError("invalid SQL identifier: %r" % (name,))
    return '"%s"' % name


def _array_literal(values) -> str:
    """Tableau PostgreSQL (`'{…}'`) pour un paramètre `ANY(%s::T[])` (#5585).

    Les éléments sont cités : `'{1,2}'` et `'{"1","2"}'` se lisent pareil pour
    `bigint[]` comme pour `text[]`, et un texte contenant virgule, guillemet
    ou barre oblique inverse reste un seul élément.

    L'apostrophe est doublée dans le littéral final : sans cela, un élément
    texte la refermerait et ajouterait une instruction (B/P1 de la revue de
    #5585 : `db.bind("SELECT %s::text[]", [["x'}'; …"]])`). Le parseur SQL la
    rend une fois, puis le parseur de tableau la garde telle quelle.
    """
    parts = []
    for item in values:
        if item is None:
            parts.append("NULL")
        elif isinstance(item, bool):
            parts.append("TRUE" if item else "FALSE")
        elif isinstance(item, int):
            parts.append(str(item))
        elif isinstance(item, float):
            parts.append(repr(item))
        elif isinstance(item, str):
            if "\x00" in item:
                raise DbError("NUL character not allowed in an SQL parameter")
            text = item.replace("\\", "\\\\").replace('"', '\\"')
            parts.append('"%s"' % text)
        else:
            raise DbError("unsupported array element: %r" % (item,))
    return "'{%s}'" % ",".join(parts).replace("'", "''")


def sql_literal(value: Any) -> str:
    """Littéral SQL échappé. Utilisé uniquement par le pilote psql.

    #5585 : une liste ou un couple devient un tableau PostgreSQL, pour que
    `work_item_id = ANY(%s::bigint[])` se lie de la même façon sous psql et
    sous psycopg (aucun SQL à 4 500 marqueurs).
    """
    if value is None:
        return "NULL"
    if value is True:
        return "TRUE"
    if value is False:
        return "FALSE"
    if isinstance(value, (list, tuple)):
        return _array_literal(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (bytes, bytearray)):
        return "'\\x%s'::bytea" % bytes(value).hex()
    text = value if isinstance(value, str) else str(value)
    if "\x00" in text:
        raise DbError("NUL character not allowed in an SQL parameter")
    return "'" + text.replace("'", "''") + "'"


def bind(sql: str, params: Sequence[Any]) -> str:
    """Remplace les `%s` par des littéraux échappés (pilote psql).

    Le SQL de ce paquet ne contient jamais `%s` dans une chaîne littérale :
    c'est une contrainte volontaire, vérifiée par les tests.
    """
    chunks = sql.split("%s")
    if len(chunks) - 1 != len(params):
        raise DbError("SQL: %d placeholders for %d parameters" % (len(chunks) - 1, len(params)))
    out: list[str] = []
    for chunk, param in zip(chunks, params):
        out.append(chunk)
        out.append(sql_literal(param))
    out.append(chunks[-1])
    return "".join(out)


_DML_RE = re.compile(r"\b(insert|update|delete)\b", re.I)


def _json_query(sql: str) -> str:
    """Encapsule un SELECT (ou un DML avec RETURNING) en un seul texte JSON.

    Un DML est reconnu soit directement (`UPDATE … RETURNING`), soit derrière un
    `WITH` : dans les deux cas il est imbriqué dans un CTE, parce qu'un DML ne
    peut pas être mis en sous-requête du FROM.
    """
    direct = re.match(r"\s*(insert|update|delete)\b", sql, re.I)
    modifying = bool(direct) or (
        re.match(r"\s*with\b", sql, re.I) and bool(_DML_RE.search(sql))
    )
    if modifying:
        if not re.search(r"\breturning\b", sql, re.I):
            raise DbError("query() on a DML statement without RETURNING: %.60s" % sql)
        return (
            "WITH __dml AS (\n%s\n)\n"
            "SELECT coalesce(json_agg(row_to_json(__dml)), '[]'::json)::text FROM __dml" % sql
        )
    return (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text\n"
        "FROM (\n%s\n) t" % sql
    )


def _normalize(value: Any) -> Any:
    import datetime
    import uuid

    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, memoryview):
        return bytes(value).hex()
    return value


def _normalize_row(row: dict) -> dict:
    return {key: _normalize(value) for key, value in row.items()}


def _parse_json_rows(text: str) -> list[dict]:
    """Le texte JSON d'un `_json_query` (pilote psql) → liste de dicts."""
    if not text:
        return []
    try:
        rows = json.loads(text)
    except ValueError as exc:
        raise DbError("unreadable JSON response from psql: %.120s" % text) from exc
    if isinstance(rows, dict):
        rows = [rows]
    return [_normalize_row(row) for row in rows]


def _batch_item(item) -> tuple[str, Sequence[Any]]:
    """`query_batch` accepte `sql` seul ou `(sql, params)`."""
    if isinstance(item, str):
        return item, ()
    sql, params = item
    return sql, tuple(params or ())


# --------------------------------------------------------------------------
# DSN
# --------------------------------------------------------------------------

# #518: libpq's own parsing, in ameesh.dsn (also run by deploy/mise-a-jour/poste.sh)
split_password = dsn_mod.split_password

#: Connection options libpq knows only from the major given: a client older
#: than that refuses the whole DSN ("invalid URI query parameter" /
#: "invalid connection option"). The DSN is shared with psycopg, which may be
#: newer, so the psql driver drops those options for the client it has
#: (#5652: on a host without psycopg, the fallback never served).
_PSQL_OPTION_SINCE = {"sslnegotiation": 17}


def _psql_client_major(binary: str) -> int | None:
    """The major of `binary` (`psql --version`), read as its libpq's, or None.

    psql does not print the libpq it is linked to; its own major is a lower
    bound (a psql 16 against a newer libpq only loses an option it could have
    kept, never keeps one its library refuses). An unreadable answer is never
    guessed (the DSN is then left as written, as before)."""
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    match = re.search(r"\(PostgreSQL\) (\d+)", proc.stdout or "")
    return int(match.group(1)) if match else None


def _psql_compatible_dsn(base: str, binary: str) -> str:
    """`base` without the options this psql's libpq cannot parse (#5652).

    The keys are compared as libpq reads them (a percent-encoded URI key
    too); `psql --version` is probed only when the DSN carries one."""
    if all(dsn_mod.without_parameter(base, option) == base
           for option in _PSQL_OPTION_SINCE):
        return base
    major = _psql_client_major(binary)
    if major is None:
        return base
    for option, since in _PSQL_OPTION_SINCE.items():
        if major < since:
            base = dsn_mod.without_parameter(base, option)
    return base


# --------------------------------------------------------------------------
# pilote psql
# --------------------------------------------------------------------------

class PsqlDriver:
    """Pilote par sous-processus `psql` (aucune dépendance Python)."""

    name = "psql"
    #: ce pilote sait écouter ; un échec d'abonnement est donc passager
    supports_listen = True

    def __init__(self, cfg: Config):
        binary = shutil.which("psql")
        if not binary:
            raise Unavailable("psql not found in PATH")
        self.binary = binary
        self.cfg = cfg
        #: #6869 : le DSN réellement remis à libpq ; un DSN multi-hôtes vise
        #: le primaire. Direct `Config(...)` constructions get it too.
        self.dsn = dsn_mod.primary(cfg.dsn)
        #: délai client : si le serveur ne répond plus (réseau coupé, requête
        #: qui pend), on ne bloque pas le battement de bail indéfiniment.
        self._client_timeout: float | None = (
            cfg.statement_timeout_ms / 1000.0 + 5.0
            if cfg.statement_timeout_ms and cfg.statement_timeout_ms > 0 else None
        )
        try:
            self.password, base = split_password(self.dsn)
        except dsn_mod.DsnError as exc:   # #518: libpq would refuse it too
            raise Unavailable("psql: invalid DSN: %s" % exc) from None
        # #5652 : un DSN partagé peut porter une option que ce libpq-ci ne
        # connaît pas encore (sslnegotiation pour un psycopg ≥ 17) ; il
        # refuserait la chaîne entière et le repli ne servirait jamais.
        base = _psql_compatible_dsn(base, self.binary)
        self.env = os.environ.copy()
        self.env["PGCONNECT_TIMEOUT"] = str(max(1, int(cfg.connect_timeout)))
        #: psql traduit les libellés des champs de son rapport d'erreur
        #: (`CONSTRAINT NAME`) selon la locale du *client* : la classification
        #: les lit, donc le client est forcé en C. Le message du serveur, lui,
        #: reste traduit par `lc_messages` — et n'est jamais analysé
        #: (codex #478 r2).
        self.env["LC_ALL"] = "C"
        # #5976 : psql pose son propre fallback (« psql ») ; PGAPPNAME le
        # remplace, un application_name du DSN prime encore sur PGAPPNAME.
        if not self.env.get("PGAPPNAME"):
            self.env["PGAPPNAME"] = application_name()
        if self.password:
            self.env["PGPASSWORD"] = self.password
        # `VERBOSITY=verbose` : psql imprime alors le code SQLSTATE sur la
        # ligne d'erreur et les champs structurés (CONSTRAINT NAME) — la
        # seule source du nom exact, indépendante de `lc_messages`.
        base_args = [
            binary, "-X", "-q", "-A", "-t", "-P", "pager=off",
            "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-d", base,
        ]
        self._args = list(base_args)
        # Un `psql -c` ne lit jamais stdin : l'écouteur interactif a donc sa
        # propre ligne de commande, et reçoit le search_path par son amorce.
        self._interactive_args = list(base_args)
        self._bootstrap = ""
        if not dsn_has_options(base):
            # L61 : search_path et statement_timeout dans le paquet de
            # démarrage (PGOPTIONS) — aucun `SET` à envoyer avant la requête.
            options = startup_options(cfg, self.env.get("PGOPTIONS", ""))
            if options:
                self.env["PGOPTIONS"] = options
        else:
            # le DSN fixe `options` (il primerait sur PGOPTIONS) : réglages en SET
            if cfg.schema != "public" or getattr(cfg, "pin_schema", False):
                schema = "SET search_path TO %s;" % quote_ident(cfg.schema)
                self._args += ["-c", schema[:-1]]
                self._bootstrap = schema + "\n"
            if cfg.statement_timeout_ms and cfg.statement_timeout_ms > 0:
                timeout = "SET statement_timeout = %d;" % int(cfg.statement_timeout_ms)
                self._args += ["-c", timeout[:-1]]
                self._bootstrap = timeout + "\n" + self._bootstrap
            if getattr(cfg, "read_only", False):
                ro = "SET default_transaction_read_only = on;"
                self._args += ["-c", ro[:-1]]
                self._bootstrap = ro + "\n" + self._bootstrap
            # #3503 : le DSN fixe `options`, donc PGOPTIONS est ignoré : le
            # `-c jit=off` de `startup_options` ne partirait pas. Même réglage
            # en SET (et dans l'amorce de la session persistante : transaction
            # et LISTEN/NOTIFY).
            jit = "SET jit = off;"
            self._args += ["-c", jit[:-1]]
            self._bootstrap = jit + "\n" + self._bootstrap
            # #10793 : idem pour les keepalives serveur (base distante)
            for name, value in server_keepalive_settings(cfg):
                keep = "SET %s = %d;" % (name, value)
                self._args += ["-c", keep[:-1]]
                self._bootstrap = keep + "\n" + self._bootstrap
        #: résultat de la vérification de schéma, faite avec la sonde de
        #: connexion (L61 : un seul sous-processus pour les deux)
        self._schema_ok: bool | None = None
        self._check()

    # -- interne -----------------------------------------------------------
    def _run(self, extra: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        # un sous-processus = une connexion et un échange
        TRACE.connect()
        TRACE.trip(" ".join(extra[1:]) if extra[:1] == ["-c"] else " ".join(extra))
        try:
            return subprocess.run(
                self._args + extra, input=stdin, capture_output=True, text=True,
                env=self.env, timeout=self._client_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            # Le serveur annule lui-même une requête trop longue
            # (statement_timeout, 5 s plus tôt) : un délai CLIENT dépassé dit
            # donc que le serveur ne répond plus — réseau ou base (L72).
            raise ClientTimeout(
                "psql: client timeout exceeded (%ss), query aborted"
                % self._client_timeout) from exc
        except OSError as exc:
            raise Unavailable("psql could not start: %s" % exc) from exc

    def _check(self) -> None:
        # La sonde de connexion dit aussi si le schéma est migré : la
        # vérification de `require_schema` ne coûte pas un psql de plus.
        proc = self._run(["-c", _SCHEMA_PROBE])
        if proc.returncode == 0:
            self._schema_ok = proc.stdout.strip() in ("t", "true")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            message = detail[-1] if detail else "code %d" % proc.returncode
            low = (proc.stderr or "").lower()
            if proc.returncode == 2 or any(hint in low for hint in _CONNECT_HINTS):
                raise Unavailable("psql: %s" % message)
            raise DbError("psql: %s" % message)

    def _fail(self, proc: subprocess.CompletedProcess, *,
              sql: str | None = None,
              elapsed_ms: float | None = None) -> DbError:
        stderr = proc.stderr or ""
        lines = [l for l in stderr.strip().splitlines() if l.strip()]
        message = lines[-1] if lines else "code %d" % proc.returncode
        for line in reversed(lines):
            if "ERROR" in line or "ERREUR" in line:
                message = line.strip()
                break
        low = stderr.lower()
        if proc.returncode == 2 or any(hint in low for hint in _CONNECT_HINTS):
            return Unavailable("psql: %s" % message)
        # `VERBOSITY=verbose` : le code SQLSTATE est sur la ligne de sévérité
        # et le nom exact de la contrainte dans son champ structuré — ni l'un
        # ni l'autre ne dépend de `lc_messages` (codex #478 r2). La première
        # sévérité qui n'est ni une notice ni un avertissement classe l'échec,
        # et seul le dernier champ CONSTRAINT NAME après elle compte : un
        # message multiligne peut recopier ce libellé (codex #478 r3).
        state = _error_state(stderr)
        name = _constraint_name(stderr, state[1]) if state else None
        return DbError("psql: %s" % message,
                       sqlstate=state[0] if state else None,
                       constraint=name, sql=sql, elapsed_ms=elapsed_ms)

    # -- interface ---------------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        started = time.monotonic()
        proc = self._run(["-c", _json_query(bind(sql, params))])
        if proc.returncode != 0:
            raise self._fail(proc, sql=sql,
                             elapsed_ms=(time.monotonic() - started) * 1000.0)
        return _parse_json_rows(proc.stdout.strip())

    def query_batch(self, items: Sequence[tuple]) -> list[list[dict]]:
        """Plusieurs SELECT indépendants en UN sous-processus psql et UNE
        instruction : chaque requête devient une sous-requête agrégée en JSON,
        réunies par `json_build_array` (psql n'enverrait sinon ses `-c` qu'un
        par un, un aller-retour chacun). Même contrat que
        `PsycopgDriver.query_batch` : des lectures, pas de DML."""
        items = [_batch_item(item) for item in items]
        if not items:
            return []
        if len(items) == 1:
            return [self.query(*items[0])]
        if any(not pure_read(sql) or not single_statement(sql) for sql, _ in items):
            return [self.query(sql, params) for sql, params in items]
        out: list[list[dict]] = []
        for start in range(0, len(items), 90):  # json_build_array : 100 arguments au plus
            chunk = items[start:start + 90]
            parts = ["(SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (\n%s\n) t)"
                     % bind(sql.strip().rstrip(";"), params) for sql, params in chunk]
            proc = self._run(["-c", "SELECT json_build_array(%s)::text" % ",\n".join(parts)])
            if proc.returncode != 0:
                raise self._fail(proc)
            text = proc.stdout.strip()
            try:
                results = json.loads(text)
            except ValueError as exc:
                raise DbError("unreadable JSON response from psql: %.120s" % text) from exc
            if not isinstance(results, list) or len(results) != len(chunk):
                raise DbError("psql: unexpected batch response")
            out += [[_normalize_row(row) for row in (rows or [])] for rows in results]
        return out

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        started = time.monotonic()
        proc = self._run(["-c", bind(sql, params)])
        if proc.returncode != 0:
            raise self._fail(proc, sql=sql,
                             elapsed_ms=(time.monotonic() - started) * 1000.0)
        return 0

    def script(self, sql: str) -> None:
        proc = self._run(["-1", "-f", "-"], stdin=sql)
        if proc.returncode != 0:
            raise self._fail(proc)

    def transaction(self, *, isolation: str | None = None,
                    read_only: bool = False) -> "_PsqlTransaction":
        """Transaction explicite sur une session psql persistante (voir
        `_PsqlTransaction`) ; à utiliser en `with db.transaction() as tx:`.

        `isolation`/`read_only` posent les modes dans le `BEGIN` lui-même :
        le pilote psql ajoute un `SELECT` témoin après chaque instruction, donc
        un `SET TRANSACTION` séparé arriverait après une première requête et
        serait refusé par Postgres."""
        return _PsqlTransaction(self, isolation=isolation, read_only=read_only)

    def listen(self, channels: Iterable[str]) -> "Listener":
        return _PsqlListener(self, list(channels))

    def close(self) -> None:
        pass

    def ping(self) -> None:
        self._check()


class _PsqlTransaction:
    """Transaction explicite avec le pilote psql (aucune dépendance Python).

    Un `psql` persistant lit ses instructions sur un tube : `BEGIN` à l'entrée
    du bloc `with`, `COMMIT` à sa sortie normale ; sur exception, la session
    est abandonnée (ROLLBACK, puis fin du processus : la connexion fermée
    annule de toute façon la transaction). Chaque instruction est suivie d'un
    `SELECT` témoin propre à la session : psql vide sa sortie après chaque
    résultat de requête (pas après `\\echo`, vérifié sur le conteneur), la
    réponse d'une instruction est donc tout ce qui précède son témoin.
    `ON_ERROR_STOP` : la première erreur termine psql (code 3) ; elle est lue
    sur stderr (fichier temporaire : un NOTICE ne bloque jamais le tube) et
    levée en DbError, la transaction étant annulée par la fermeture.

    Même interface que le pilote (`query`, `execute`, `cfg`, `name`) :
    le code qui reçoit `db` s'exécute tel quel dans la transaction. Un
    `transaction()` imbriqué rend la même session (pas de sous-transaction).
    """

    name = "psql"
    #: une transaction n'ouvre pas d'écouteur : le runner sonde alors
    supports_listen = False

    def __init__(self, driver: PsqlDriver, *, isolation: str | None = None,
                 read_only: bool = False):
        self.driver = driver
        #: modes du `BEGIN` (validés une fois, avant toute instruction)
        self._modes = transaction_modes(isolation=isolation, read_only=read_only)
        self.cfg = driver.cfg
        self.proc: subprocess.Popen | None = None
        self._err = None
        self._buf = b""
        self._depth = 0
        self._seq = 0
        self._token = "__ameesh_tx_%s" % os.urandom(8).hex()

    # -- cycle de vie ------------------------------------------------------
    def __enter__(self) -> "_PsqlTransaction":
        if self.proc is not None:
            self._depth += 1
            return self
        self._err = tempfile.TemporaryFile()
        TRACE.connect()
        try:
            self.proc = subprocess.Popen(
                self.driver._interactive_args, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=self._err, env=self.driver.env)
        except OSError as exc:
            self._err.close()
            raise Unavailable("psql could not start: %s" % exc) from exc
        try:
            for line in self.driver._bootstrap.splitlines():
                if line.strip():
                    self._run(line)
            self._run("BEGIN" + (" " + self._modes if self._modes else ""))
        except BaseException:
            self._close(abort=True)
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._depth:
            self._depth -= 1
            return False
        try:
            if exc_type is None:
                self._run("COMMIT")
        except BaseException:
            self._close(abort=True)
            raise
        self._close(abort=exc_type is not None)
        return False

    def transaction(self, *, isolation: str | None = None,
                    read_only: bool = False) -> "_PsqlTransaction":
        if isolation is not None or read_only:
            raise DbError("transaction modes require the outer transaction")
        return self

    def _close(self, abort: bool) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    if abort:
                        proc.stdin.write(b"ROLLBACK;\n")
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2 if abort else 10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
        finally:
            # ON_ERROR_STOP can exit before _close() observes the process;
            # its already-dead child's input pipe still needs closing.
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if self._err is not None:
                self._err.close()
                self._err = None

    # -- échanges ----------------------------------------------------------
    def _failure(self) -> DbError:
        proc = self.proc
        code = proc.wait() if proc is not None else -1
        text = ""
        if self._err is not None:
            self._err.seek(0)
            text = self._err.read().decode("utf-8", "replace")
        self._close(abort=True)
        return self.driver._fail(subprocess.CompletedProcess([], code or 3, "", text))

    def _run(self, sql: str) -> str:
        """Envoie une instruction, rend sa sortie (tout ce qui précède le témoin)."""
        if self.proc is None:
            raise DbError("psql: transaction closed")
        self._seq += 1
        TRACE.trip(sql)
        marker = ("%s_%d__" % (self._token, self._seq)).encode()
        payload = sql.rstrip().rstrip(";") + ";\nSELECT '%s';\n" % marker.decode()
        try:
            self.proc.stdin.write(payload.encode("utf-8"))
            self.proc.stdin.flush()
        except OSError:
            raise self._failure() from None
        timeout = self.driver._client_timeout
        deadline = None if timeout is None else time.monotonic() + timeout
        fd = self.proc.stdout.fileno()
        while True:
            head, sep, rest = self._buf.partition(marker + b"\n")
            if sep:
                self._buf = rest
                return head.decode("utf-8", "replace").rstrip("\n")
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([fd], [], [], wait)
            if not ready:
                self._close(abort=True)
                raise ClientTimeout("psql: client timeout exceeded (%ss), transaction rolled back"
                                    % timeout)
            chunk = os.read(fd, 65536)
            if not chunk:
                raise self._failure()
            self._buf += chunk

    # -- interface ---------------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        return _parse_json_rows(self._run(_json_query(bind(sql, params))).strip())

    def query_batch(self, items: Sequence[tuple]) -> list[list[dict]]:
        """Dans une transaction ouverte : séquentiel, sur la même session."""
        return [self.query(sql, params) for sql, params in map(_batch_item, items)]

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self._run(bind(sql, params))
        return 0

    def script(self, sql: str) -> None:
        """Run raw multi-statement SQL on this transaction's backend.

        Unlike execute(), scripts contain literal %s (SQL format strings),
        and must not pass through parameter binding or open another session.
        """
        self._run(sql)


class _PsqlListener:
    """Écoute LISTEN/NOTIFY avec `psql` (sans psycopg).

    Trois contraintes de psql, vérifiées sur le conteneur :

    * il ne vide son stdout (bloqué en `pg_sleep`) qu'à la fin de la requête ;
    * il n'imprime les notifications qu'en mode interactif, au tour de boucle
      suivant ;
    * il lit ses instructions de façon asynchrone : `LISTEN` n'est effectif
      qu'une fois la ligne exécutée par le processus, pas quand on l'a écrite.

    D'où ce montage : `psql` tourne sur un pty (stdin+stdout), on lui envoie un
    battement `SELECT 1` deux fois par seconde, et on filtre la sortie sur la
    ligne « Asynchronous notification … ». La latence de réveil est donc de
    ~0,5 s, contre 5 s pour le sondage de repli. `subscribe` attend en outre la
    sonde `pg_listening_channels()` (lot #681) : sans elle, un `NOTIFY` émis
    juste après l'abonnement pouvait précéder le `LISTEN` et être perdu.
    """

    HEARTBEAT = 0.5
    #: en-tête de la sonde d'activation (voir `_await_ready`) ; le séparateur
    #: des canaux est le caractère d'unité (31), absent des identifiants
    READY_PREFIX = "__ameesh_listener_ready__"
    READY_SEP = chr(31)
    READY_TIMEOUT = 10.0

    def __init__(self, driver: PsqlDriver, channels: list[str]):
        self.channels = channels
        self._queue: queue.Queue = queue.Queue()
        self._lines: list[str] = []
        self._down = threading.Event()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._ready_channels: list[str] = []
        self._buf = ""
        self.master, slave = pty.openpty()
        try:
            self.proc = subprocess.Popen(
                driver._interactive_args, stdin=slave, stdout=slave, stderr=slave,
                close_fds=True, env=driver.env,
            )
        except OSError as exc:
            os.close(self.master)
            os.close(slave)
            raise Unavailable("psql could not start: %s" % exc) from exc
        os.close(slave)
        threading.Thread(target=self._read_pty, daemon=True).start()
        threading.Thread(target=self._heartbeat, daemon=True).start()
        self._write(
            "\\set PROMPT1 ''\n\\set PROMPT2 ''\n"
            + driver._bootstrap
            + "".join("LISTEN %s;\n" % quote_ident(c) for c in channels)
            + ("SELECT '%s' || coalesce(string_agg(c, chr(31)), '') "
               "FROM pg_listening_channels() c;\n" % self.READY_PREFIX)
        )
        if not self._await_ready():
            detail = self.error
            self.close()
            raise Unavailable("psql listener not ready after %gs%s"
                              % (self.READY_TIMEOUT, ": " + detail if detail else ""))

    def _await_ready(self) -> bool:
        """Attend que psql ait exécuté les `LISTEN` (sonde) ; False si la
        session est tombée ou si le délai est dépassé."""
        deadline = time.monotonic() + self.READY_TIMEOUT
        while not self._ready.is_set():
            if self._down.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._ready.wait(min(0.05, remaining))
        return True

    def _write(self, text: str) -> None:
        try:
            os.write(self.master, text.encode("utf-8"))
        except OSError:
            self._down.set()

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.HEARTBEAT):
            if self.proc.poll() is not None:
                break
            self._write("SELECT 1;\n")

    def _read_pty(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    break
                if not data:
                    break
                self._buf += data.decode("utf-8", "replace")
                *complete, self._buf = self._buf.split("\n")
                for raw in complete:
                    line = raw.strip()
                    if not line:
                        continue
                    match = _NOTIFY_RE.match(line)
                    if match:
                        self._queue.put({"channel": match.group(1), "payload": match.group(2)})
                    elif line.startswith(self.READY_PREFIX):
                        self._ready_channels = [
                            c for c in line[len(self.READY_PREFIX):].split(self.READY_SEP) if c]
                        if set(self.channels) <= set(self._ready_channels):
                            self._ready.set()
                        else:
                            self._lines.append("psql listening on [%s] only, wanted [%s]"
                                               % (",".join(self._ready_channels),
                                                  ", ".join(self.channels)))
                            del self._lines[:-20]
                    else:
                        self._lines.append(line)
                        del self._lines[:-20]
        finally:
            self._down.set()
            self._queue.put({"event": "down", "error": self.error})

    @property
    def error(self) -> str:
        return self._lines[-1] if self._lines else ""

    def wait(self, timeout: float) -> dict | None:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            if self._down.is_set():
                return {"event": "down", "error": self.error}
            return None

    def close(self) -> None:
        self._stop.set()
        self._write("\\q\n")
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        try:
            os.close(self.master)
        except OSError:
            pass


# --------------------------------------------------------------------------
# pilote psycopg
# --------------------------------------------------------------------------

def _serial(method):
    """#1469 : une instruction hors `transaction()` attend la fin du bloc
    ouvert par un autre fil sur la même connexion (`_tx_lock`) ; sans cela
    elle entrait dans cette transaction et disparaissait à son ROLLBACK."""
    @functools.wraps(method)
    def run(self, *args, **kwargs):
        with self._tx_lock:
            return method(self, *args, **kwargs)
    return run


class PsycopgDriver:
    """Pilote psycopg 3 : connexion directe, LISTEN/NOTIFY natif.

    L61 — chaque aller-retour compte quand la base est loin :

    * search_path et statement_timeout partent dans le paquet de démarrage
      (`options`), pas en `SET` ; la connexion établie suffit comme sonde ;
    * `require_schema(db, defer=True)` ne coûte rien sur le moment : la
      vérification part en pipeline AVEC la requête suivante ;
    * `query_batch` envoie plusieurs SELECT indépendants en un seul échange.
    """

    name = "psycopg"
    #: ce pilote sait écouter ; un échec d'abonnement est donc passager
    supports_listen = True

    def __init__(self, cfg: Config):
        try:
            import psycopg  # noqa: F401
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise Unavailable("psycopg (v3) missing: %s" % exc) from exc
        self._psycopg = psycopg
        self._dict_row = dict_row
        self.cfg = cfg
        #: #6869 : le DSN réellement remis à libpq ; un DSN multi-hôtes vise
        #: le primaire. Direct `Config(...)` constructions get it too.
        self.dsn = dsn_mod.primary(cfg.dsn)
        #: #5986 : nom de session figé à la construction, dans le bloc
        #: `application` de l'appelant ; une reconnexion (L72) le reprend
        self._application_name = application_name()
        #: reconnexion après une coupure (L72) : un seul fil rouvre la connexion
        self._reconnect_lock = threading.Lock()
        #: transactions explicites ouvertes : jamais de reconnexion au milieu
        self._tx_depth = 0
        #: #1469 : un seul fil à la fois dans un bloc `transaction()`
        #: #4602 : priorité aux fils réveillés par du travail et au listener
        #: (``admission_lock``) ; désactivable, repli sur le RLock d'avant.
        self._tx_lock = (admission_lock.PriorityRLock()
                         if admission_lock.enabled() else threading.RLock())
        self._schema_ok: bool | None = None
        #: vérification de schéma différée, jointe à la prochaine requête
        self._schema_pending = False
        #: la vérification différée a trouvé le schéma absent (voir _schema_from)
        self._schema_missing = False
        self.conn = self._connect()

    def _connect(self):
        # #2339: additive migrations change SELECT * result shapes while old
        # runners remain connected. Cached plans then fail with SQLSTATE
        # 0A000 until restart. Keep parameter binding, without named plans.
        # https://www.psycopg.org/psycopg3/docs/advanced/prepare.html
        kwargs: dict = dict(autocommit=True, prepare_threshold=None,
                            connect_timeout=max(1, int(self.cfg.connect_timeout)),
                            row_factory=self._dict_row)
        try:
            existing = self._psycopg.conninfo.conninfo_to_dict(self.dsn).get("options")
        except Exception:
            existing = None
        if existing is None:
            # un `options=` explicite écraserait PGOPTIONS : on le reprend
            existing = os.environ.get("PGOPTIONS", "")
        options = startup_options(self.cfg, str(existing or ""))
        if options:
            kwargs["options"] = options
        # #5976 : un application_name du DSN ou PGAPPNAME prime (libpq)
        kwargs["fallback_application_name"] = self._application_name
        TRACE.connect()
        try:
            return self._psycopg.connect(self.dsn, **kwargs)
        except Exception as exc:  # psycopg.OperationalError et cie
            raise Unavailable("psycopg: %s" % _one_line(exc)) from exc

    def _check(self) -> None:
        TRACE.trip("SELECT 1")
        try:
            if self.cfg.schema != "public":
                self.conn.execute("SET search_path TO %s" % quote_ident(self.cfg.schema))
            if self.cfg.statement_timeout_ms and self.cfg.statement_timeout_ms > 0:
                self.conn.execute("SET statement_timeout = %d"
                                  % int(self.cfg.statement_timeout_ms))
            if getattr(self.cfg, "read_only", False):
                self.conn.execute("SET default_transaction_read_only = on")
            self.conn.execute("SELECT 1").fetchone()
        except Exception as exc:
            raise Unavailable("psycopg: %s" % _one_line(exc)) from exc

    def _live(self) -> None:
        """Rouvre la connexion si une coupure l'a cassée (L72).

        psycopg marque la connexion `broken` (ou `closed`) après une erreur
        réseau, et ne se reconnecte jamais seul : sans ceci, une panne de base
        de quelques secondes rendait le pilote inutilisable jusqu'au
        redémarrage du processus. Jamais au milieu d'une transaction
        explicite : la suite de ses instructions passerait hors transaction ;
        on lève `Unavailable`, la transaction est perdue (annulée par la
        coupure) et l'appelant la rejoue en entier."""
        conn = self.conn
        if not (getattr(conn, "closed", False) or getattr(conn, "broken", False)):
            return
        if self._tx_depth:
            raise Unavailable("psycopg: connection lost during a transaction")
        with self._reconnect_lock:
            if self.conn is not conn:
                return  # un autre fil a déjà rouvert
            try:
                conn.close()
            except Exception:
                pass
            self.conn = self._connect()
            self._check()

    # -- vérification de schéma différée ------------------------------------
    def _pipeline_ok(self) -> bool:
        try:
            return bool(self._psycopg.Pipeline.is_supported())
        except Exception:
            return False

    def _settle_schema(self) -> None:
        """Vérifie maintenant (une requête) le schéma laissé en attente."""
        self._schema_pending = False
        require_schema(self)

    def _run_batch(self, items: list, *, probe: bool, fetch: bool) -> list:
        """Un seul échange (pipeline) : la sonde de schéma éventuelle, puis
        les requêtes. Rend, par requête, ses lignes (`fetch`) ou son rowcount."""
        TRACE.trip(" ;; ".join(sql for sql, _ in items))
        statements = ([(_SCHEMA_PROBE, ())] if probe else []) + list(items)
        cursors = []
        try:
            with self.conn.pipeline():
                for sql, params in statements:
                    cur = self.conn.cursor()
                    if params:
                        cur.execute(sql, tuple(params))
                    else:
                        cur.execute(sql)
                    cursors.append(cur)
            out = []
            for cur in cursors[1 if probe else 0:]:
                if fetch:
                    out.append([_normalize_row(dict(row)) for row in cur.fetchall()])
                else:
                    out.append(cur.rowcount)
        except Exception as exc:
            if probe:
                self._schema_from(cursors)
            raise _map_error(exc) from exc
        if probe:
            self._schema_from(cursors)
        return out

    def _schema_from(self, cursors: list) -> None:
        """Lit la sonde jointe ; lève SchemaMissing si le schéma manque."""
        try:
            row = cursors[0].fetchone() if cursors else None
        except Exception:
            row = None
        if row is None:
            return  # sonde sans réponse : l'erreur de la requête dira le reste
        self._schema_ok = bool(dict(row).get("ok"))
        if not self._schema_ok:
            # définitif pour cette connexion : un appelant qui avale l'erreur
            # (« liaison illisible → non lié ») ne doit pas continuer comme si
            # de rien n'était — la requête suivante redit de migrer
            self._schema_missing = True
            raise SchemaMissing(_schema_message(self))

    def _deferred(self, sql: str) -> bool:
        """La vérification en attente peut-elle voyager avec `sql` ?"""
        if self._schema_missing:
            raise SchemaMissing(_schema_message(self))
        if not self._schema_pending:
            return False
        if (not single_statement(sql) or not self._pipeline_ok()
                or self.conn.info.transaction_status != self._psycopg.pq.TransactionStatus.IDLE):
            # plusieurs instructions (interdit en pipeline), ou transaction
            # ouverte : la sonde passe seule, d'abord
            self._settle_schema()
            return False
        self._schema_pending = False
        return True

    # -- interface ---------------------------------------------------------
    @_serial
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        self._live()
        if self._deferred(sql):
            return self._run_batch([(sql, params)], probe=True, fetch=True)[0]
        TRACE.trip(sql)
        started = time.monotonic()
        try:
            with self.conn.cursor() as cur:
                if params:
                    cur.execute(sql, tuple(params))
                else:
                    cur.execute(sql)
                return [_normalize_row(dict(row)) for row in cur.fetchall()]
        except Exception as exc:
            raise _map_error(exc, sql=sql,
                             elapsed_ms=(time.monotonic() - started) * 1000.0) from exc

    @_serial
    def query_batch(self, items: Sequence[tuple]) -> list[list[dict]]:
        """Plusieurs SELECT indépendants en UN aller-retour (pipeline psycopg).

        `items` : des `(sql, params)` (ou `sql` seul). Rend une liste de
        résultats dans le même ordre. Sans pipeline (libpq < 14) : séquentiel.
        Pas de DML ici : une erreur annule le lot entier.
        """
        items = [_batch_item(item) for item in items]
        if not items:
            return []
        self._live()
        if self._schema_missing:
            raise SchemaMissing(_schema_message(self))
        probe = False
        if self._schema_pending:
            if any(not single_statement(sql) for sql, _ in items):
                self._settle_schema()
            else:
                probe = self._deferred(items[0][0])
        if len(items) == 1 and not probe:
            return [self.query(*items[0])]
        if not self._pipeline_ok() or any(not single_statement(sql) for sql, _ in items):
            if probe:
                self._schema_pending = True
                self._settle_schema()
            return [self.query(sql, params) for sql, params in items]
        return self._run_batch(items, probe=probe, fetch=True)

    @_serial
    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self._live()
        if self._deferred(sql):
            return self._run_batch([(sql, params)], probe=True, fetch=False)[0]
        TRACE.trip(sql)
        started = time.monotonic()
        try:
            with self.conn.cursor() as cur:
                if params:
                    cur.execute(sql, tuple(params))
                else:
                    cur.execute(sql)
                return cur.rowcount
        except Exception as exc:
            raise _map_error(exc, sql=sql,
                             elapsed_ms=(time.monotonic() - started) * 1000.0) from exc

    @_serial
    def script(self, sql: str) -> None:
        self._live()
        if self._schema_missing:
            raise SchemaMissing(_schema_message(self))
        if self._schema_pending:
            self._settle_schema()
        TRACE.trip(sql)
        try:
            with self.conn.transaction():
                self.conn.execute(sql)
        except Exception as exc:
            raise _map_error(exc) from exc

    @contextlib.contextmanager
    def transaction(self, *, isolation: str | None = None,
                    read_only: bool = False):
        """Transaction explicite sur la connexion (BEGIN … COMMIT, ROLLBACK sur
        exception) ; rend le pilote lui-même, dont les requêtes passent par
        cette connexion. Imbriquée : un point de sauvegarde.

        #1469 : les fils d'un exécuteur partagent ce pilote (`runner.db`). Le
        bloc tient `_tx_lock` (réentrant) de BEGIN à COMMIT : sans lui, le bloc
        d'un autre fil devenait un point de sauvegarde du premier, psycopg
        refusait les deux COMMIT (« wrong nesting level ») et la session
        restait dans une transaction ouverte, verrous gardés ; et un verrou
        consultatif de transaction, réentrant dans une session, ne
        sérialisait pas deux fils du même exécuteur.

        `isolation`/`read_only` ne s'appliquent qu'à la transaction extérieure
        (un point de sauvegarde ne peut pas changer l'isolation) ; les
        demander imbriqué lève `DbError` plutôt que de les ignorer."""
        modes = transaction_modes(isolation=isolation, read_only=read_only)
        with self._tx_lock:
            self._live()
            if self._schema_missing:
                raise SchemaMissing(_schema_message(self))
            if self._schema_pending:
                self._settle_schema()
            if modes and self._tx_depth:
                raise DbError("transaction modes require the outer transaction")
            self._tx_depth += 1
            try:
                with self.conn.transaction():
                    if modes:
                        self.conn.execute("SET TRANSACTION " + modes)
                    yield self
            except self._psycopg.Error as exc:
                raise _map_error(exc) from exc
            finally:
                self._tx_depth -= 1

    def listen(self, channels: Iterable[str]) -> "Listener":
        try:
            conn = self._connect()
            for channel in channels:
                TRACE.trip("LISTEN %s" % channel)
                conn.execute("LISTEN %s" % quote_ident(channel))
        except AttributeError as exc:  # psycopg trop ancien
            raise Unavailable("psycopg without LISTEN support: %s" % exc) from exc
        except DbError:
            raise
        except Exception as exc:
            # R2 auditeur P2-3 : une base qui refuse LISTEN (veille chaude,
            # coupure entre connexion et LISTEN) doit rendre l'écouteur
            # indisponible, pas tuer le fil du hub.
            raise _map_error(exc) from exc
        return _PsycopgListener(conn, list(channels))

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def ping(self) -> None:
        self._live()
        self._check()


class _PsycopgListener:
    """Écoute LISTEN/NOTIFY avec psycopg 3.

    `Connection.notifies(stop_after=1)` jette les notifications non consommées
    à la fermeture du générateur : on draine donc la connexion entière dans un
    tampon (`notifies(timeout=0)`), puis on rend les notifications une à une.
    """

    def __init__(self, conn, channels: list[str]):
        self.conn = conn
        self.channels = channels
        self._pending: deque = deque()

    def wait(self, timeout: float) -> dict | None:
        import select

        attente = timeout
        while True:
            try:
                if not self._pending:
                    self._pending.extend(self.conn.notifies(timeout=0))
            except Exception as exc:
                return {"event": "down", "error": _one_line(exc)}
            if self._pending:
                notify = self._pending.popleft()
                return {"channel": notify.channel, "payload": notify.payload}
            try:
                pret, _, _ = select.select([self.conn], [], [], attente)
            except Exception as exc:
                return {"event": "down", "error": _one_line(exc)}
            if not pret:
                return None
            attente = 0  # réveillé : ne pas re-bloquer

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


#: champs structurés qui suivent le message principal d'un rapport
#: PostgreSQL : DETAIL, HINT et CONTEXT recopient des valeurs de ligne
#: (#2358). Un journal ne garde que le message principal et le SQLSTATE.
_DIAGNOSTIC_FIELD_RE = re.compile(
    r"^\s*(?:DETAIL|DÉTAIL|HINT|INDICE|CONTEXT|CONTEXTE|QUERY|REQUÊTE|"
    r"STATEMENT|INSTRUCTION)\s*:",
    re.IGNORECASE | re.MULTILINE)


def _primary(exc: BaseException) -> str:
    """Le message principal d'une erreur de pilote, sans ses champs DETAIL,
    HINT ni CONTEXT : psycopg les sépare dans `diag.message_primary`, sinon le
    rapport est coupé avant son premier champ structuré (#2358)."""
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if isinstance(primary, str) and primary.strip():
        return primary
    text = str(exc)
    match = _DIAGNOSTIC_FIELD_RE.search(text)
    return text[:match.start()] if match else text


def _one_line(exc: BaseException) -> str:
    return " ".join(_primary(exc).split())[:300]


def brief(exc: BaseException, limit: int = 300) -> str:
    """Diagnostic borné pour un journal : message principal et code SQLSTATE,
    jamais les valeurs de ligne d'un DETAIL/HINT (#2358)."""
    text = " ".join(_primary(exc).split())[:limit]
    state = _sqlstate(exc) if isinstance(exc, Exception) else None
    return "%s (SQLSTATE %s)" % (text, state) if state else text


def _sqlstate(exc: Exception) -> str | None:
    """Le code SQLSTATE d'une exception de pilote, quand il le donne :
    psycopg 3 (`sqlstate`), psycopg 2 (`pgcode`)."""
    state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return state if isinstance(state, str) and state else None


def _constraint(exc: Exception) -> str | None:
    """Le nom de la contrainte violée, quand le pilote le donne : psycopg 3
    et psycopg 2 l'exposent dans `exc.diag.constraint_name` (codex #478 r2)."""
    diag = getattr(exc, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) and name else None


def _map_error(exc: Exception, *, sql: str | None = None,
               elapsed_ms: float | None = None) -> DbError:
    text = _one_line(exc).lower()
    state = _sqlstate(exc)
    if any(hint in text for hint in _CONNECT_HINTS):
        return Unavailable(_one_line(exc), sqlstate=state, sql=sql,
                           elapsed_ms=elapsed_ms)
    if "does not exist" in text and ("relation" in text or "table" in text):
        return SchemaMissing(_one_line(exc), sqlstate=state, sql=sql,
                             elapsed_ms=elapsed_ms)
    return DbError(_one_line(exc), sqlstate=state, constraint=_constraint(exc),
                   sql=sql, elapsed_ms=elapsed_ms)


def timeout_detail(exc: BaseException, limit: int = 240) -> str:
    """#3631 : nomme la requête qu'un `statement_timeout` a annulée.

    Un délai dépassé ne dit pas, à lui seul, quelle instruction a expiré :
    le pilote attache l'instruction et sa durée à `DbError` (`sql`,
    `elapsed_ms`). Rend le message d'origine pour toute autre erreur, et
    l'instruction tronquée quand elle est connue — le journal de l'exécuteur
    porte alors le nom de la requête coupable, pas seulement « timeout ».
    """
    text = _one_line(exc)
    sql = getattr(exc, "sql", None)
    if not sql or getattr(exc, "sqlstate", None) != QUERY_CANCELED:
        return text
    elapsed = getattr(exc, "elapsed_ms", None)
    took = "" if elapsed is None else " after %.1fs" % (float(elapsed) / 1000.0)
    return "%s%s on: %s" % (text, took, _one_line(sql)[:limit])


def is_unavailable(exc: BaseException) -> bool:
    """La base est-elle injoignable (panne passagère, L72) plutôt qu'en erreur ?"""
    return isinstance(exc, Unavailable)


def in_transaction(db) -> bool:
    """`db` porte-t-il une transaction ouverte ?

    Pilote psql : `db` EST la transaction (`_PsqlTransaction`) une fois entré
    dans le bloc ; psycopg : le pilote lui-même porte sa profondeur
    (`_tx_depth`). Sert aux écrivains qui ne doivent pas rejouer une erreur en
    transaction appelante : sous psql l'erreur a fermé la session, et la
    reprise rouvrirait une transaction neuve, hors du bloc atomique de
    l'appelant (#879)."""
    return isinstance(db, _PsqlTransaction) or getattr(db, "_tx_depth", 0) > 0


def explain(exc: BaseException, limit: int = 160) -> str:
    """Cause lisible d'une erreur de base, sur une ligne, pour un statut ou un
    journal (L72). Un délai de connexion dépassé n'est pas un problème de
    migration : « ameesh migrate » n'est suggéré que si une table manque."""
    text = _one_line(exc)[:limit]
    low = text.lower()
    if ("timeout expired" in low or "client timeout exceeded" in low
            or "délai client dépassé" in low or "timed out" in low):
        return ("connection timeout exceeded, database unreachable (network, VPN or server; "
                "timeout set by AMEESH_CONNECT_TIMEOUT): %s" % text)
    if isinstance(exc, Unavailable):
        return "database unreachable: %s" % text
    if isinstance(exc, SchemaMissing) or (
            "does not exist" in low and ("relation" in low or "table" in low
                                         or "column" in low or "colonne" in low)) \
            or "n'existe pas" in low:
        return "%s: \"ameesh migrate\"?" % text
    return text


# --------------------------------------------------------------------------
# fabrique
# --------------------------------------------------------------------------

def connect(cfg: Config, driver: str | None = None, *, writer: bool = True) -> PsqlDriver | PsycopgDriver:
    """Ouvre une connexion. Lève `Unavailable` si la base (ou le pilote) manque.

    L109 : `backend: mediated` (exécuteur médié, session du harnais dans la
    VM) n'a pas de base : la « connexion » est le client de `/api/exec/v1`
    (`storage.remote.RemoteDb`), que `storage.of()` reconnaît."""
    if getattr(cfg, "backend", "") == "mediated":
        from .storage import remote
        from .mediated_executor import device
        # L110 dans L109 : jeton d'accès par l'identité de l'appareil enrôlé
        device.install_token_source()
        return remote.connect(cfg)  # type: ignore[return-value]
    wanted = driver or cfg.driver
    errors: list[str] = []
    if wanted in ("auto", "psycopg"):
        try:
            return _writer_connection(PsycopgDriver(cfg), writer=writer)
        except Unavailable as exc:
            errors.append(str(exc))
            if wanted == "psycopg":
                raise
    if wanted in ("auto", "psql"):
        try:
            return _writer_connection(PsqlDriver(cfg), writer=writer)
        except Unavailable as exc:
            errors.append(str(exc))
    raise Unavailable("; ".join(errors) or "no Postgres driver available")


def _writer_connection(db, *, writer: bool):
    """Process admission; diagnostics/migration opt out explicitly.

    Admission successes are shared for at most five seconds (#5980).
    Long-lived processes also call require_compatible_writer at tick boundaries.
    """
    if writer and not getattr(db.cfg, 'read_only', False):
        from .migrations import admit_writer_connection
        try:
            admit_writer_connection(db)
        except BaseException:
            db.close()
            raise
    return db


def _schema_message(db) -> str:
    return ("agent-mesh schema missing (database %s, schema %s): run \"agent-mesh migrate\""
            % (mask_dsn(db.cfg.dsn), db.cfg.schema))


def require_schema(db: PsqlDriver | PsycopgDriver, *, defer: bool = False) -> None:
    """Vérifie que les migrations sont passées, avec un message actionnable.

    L61 : la réponse est gardée sur la connexion (pilote psql : elle vient de
    la sonde de connexion, sans requête de plus). `defer=True` (psycopg) :
    rien n'est envoyé maintenant, la vérification part avec la prochaine
    requête et `SchemaMissing` est levée à ce moment-là.
    """
    if getattr(db, "_schema_ok", None) is True:
        return
    if defer and hasattr(db, "_schema_pending"):
        db._schema_pending = True
        return
    ok = bool(db.query(_SCHEMA_PROBE)[0].get("ok"))
    if hasattr(db, "_schema_ok"):
        db._schema_ok = ok
    if not ok:
        raise SchemaMissing(_schema_message(db))


def open_db(cfg: Config) -> PsqlDriver | PsycopgDriver:
    """Connexion + schéma vérifié, au moindre coût (L61) : le chemin des
    commandes. Avec psycopg, la vérification voyage avec la première requête
    (`SchemaMissing` peut donc venir d'elle) ; avec psql, de la sonde."""
    db = connect(cfg)
    try:
        require_schema(db, defer=True)
    except BaseException:
        db.close()
        raise
    return db


# --------------------------------------------------------------------------
# lecture groupée (L61)
# --------------------------------------------------------------------------
#
# Une commande de lecture (`work list`, `progress`, `alerts`…) enchaîne des
# requêtes indépendantes, éparpillées dans les modules métier : sur une base
# lointaine, chacune coûte un aller-retour. `batched(db, fn)` les regroupe
# SANS toucher au SQL des opérations de stockage (règle de `storage`) :
#
# 1. `fn` est d'abord jouée « à blanc » sur un enregistreur : chaque SELECT
#    inconnu est noté et reçoit une liste vide ;
# 2. les SELECT notés partent en UN aller-retour (`query_batch`) ;
# 3. on rejoue à blanc avec ces réponses : les requêtes qui dépendaient des
#    premières (`WHERE id IN (…)`) apparaissent, et partent au tour suivant ;
# 4. quand plus rien de neuf n'apparaît, `fn` est jouée pour de vrai : ses
#    lectures sont servies par les réponses gardées, toute autre requête va
#    à la base. Le résultat est donc toujours celui d'une vraie exécution —
#    au pire, une requête imprévue coûte son aller-retour, comme avant.
#
# Une sonde de schéma explicitement marquée `prerequisite_query` est résolue
# avant la découverte de ses dépendants ; elle ne simule pas un schéma absent.
# Seules les lectures pures sont regroupées (SELECT/WITH sans DML, sans verrou,
# sans fonction à effet) ; une écriture ou une transaction arrête la passe à
# blanc, et, dans la vraie passe, coupe le cache (lecture de ses écritures).
# `fn` ne doit rien afficher ni écrire hors de la base : elle est rejouée.

_READ_RE = re.compile(r"^\s*\(?\s*(select|with|values)\b", re.I)
_UNSAFE_RE = re.compile(
    r"\b(insert|update|delete|merge|truncate|for\s+(no\s+key\s+)?update|for\s+(key\s+)?share"
    r"|pg_advisory\w*|nextval|setval|pg_notify|set_config|pg_sleep|txid_current\w*"
    r"|pg_current_xact_id\w*|lo_\w+|dblink\w*)\b", re.I)
#: écart toléré entre deux « maintenant » passés en paramètre (époque, en s)
_NOW_SLACK = 120.0
#: historiques en ajout seul, qu'aucune vue ne relit : un INSERT dans l'une
#: d'elles (relevé de jauges fait en passant par un affichage) ne retire du
#: cache que les réponses qui la lisent, au lieu de tout couper
APPEND_ONLY = ("quota_gauge_readings",)
_INSERT_RE = re.compile(r"^\s*insert\s+into\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.I)


class _Abort(Exception):
    """Une passe à blanc rencontre une écriture : elle s'arrête là."""


def pure_read(sql: str) -> bool:
    """SELECT sans effet : peut être regroupé et rejoué depuis le cache."""
    return bool(_READ_RE.match(sql)) and not _UNSAFE_RE.search(sql)


#: dollar-quoted string opening (`$$`, `$tag$`) — rare here, but a `;` inside
#: one is not a separator either
_DOLLAR_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$")


def _skip_trivia(sql: str, index: int) -> int:
    """Index after whitespace and comments, starting at `index`."""
    length = len(sql)
    while index < length:
        char = sql[index]
        if char.isspace():
            index += 1
        elif sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline + 1
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = length if end < 0 else end + 2
        else:
            break
    return index


@functools.lru_cache(maxsize=1024)
def single_statement(sql: str) -> bool:
    """True when `sql` holds at most one statement (a trailing `;` allowed).

    A pipeline carries a single statement: `query_batch` therefore falls back
    to one query per item as soon as it sees a `;`. Scanning the raw text made
    that test fire on a `;` written inside a `--` comment, which turned a
    whole batch into one round trip per query (L521: `alerts` paid 33 trips
    for 31 statements, ~7 s from a laptop). Comments, string literals, quoted
    identifiers and dollar-quoted strings are skipped here.
    """
    index, length = 0, len(sql)
    while index < length:
        char = sql[index]
        if char == "'" or char == '"':
            index += 1
            while index < length:
                if sql[index] == char:
                    if index + 1 < length and sql[index + 1] == char:
                        index += 2  # doubled quote: escaped, stay inside
                        continue
                    break
                index += 1
            index += 1
        elif sql.startswith("--", index) or sql.startswith("/*", index):
            index = _skip_trivia(sql, index)
        elif char == "$":
            match = _DOLLAR_RE.match(sql, index)
            if match is None:
                index += 1
                continue
            end = sql.find(match.group(0), match.end())
            index = length if end < 0 else end + len(match.group(0))
        elif char == ";":
            return _skip_trivia(sql, index + 1) >= length
        else:
            index += 1
    return True


def _same_params(left: tuple, right: tuple) -> bool:
    if len(left) != len(right):
        return False
    for a, b in zip(left, right):
        if a == b and type(a) is type(b):
            continue
        # un horodatage « maintenant » recalculé entre deux passes
        if (isinstance(a, float) and isinstance(b, float) and a > 1e9 and b > 1e9
                and abs(a - b) <= _NOW_SLACK):
            continue
        return False
    return True


def _copy_rows(value):
    """Copie profonde de lignes lues : dict et listes, le reste est immuable.

    #5404 : chaque passe lit ses réponses (1 200 lectures par `ameesh alerts`) ;
    `copy.deepcopy` en coûtait à lui seul plus d'une seconde."""
    if isinstance(value, dict):
        return {key: _copy_rows(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_rows(item) for item in value]
    return value


class _Answers:
    """Réponses gardées, par SQL puis paramètres (horodatages tolérés)."""

    def __init__(self) -> None:
        self._by_sql: dict[str, list[tuple[tuple, list[dict]]]] = {}
        #: requêtes refusées par la base pendant le préchargement : jamais
        #: redemandées par les passes à blanc suivantes
        self.refused: list[tuple[str, tuple]] = []

    def get(self, sql: str, params: tuple):
        for known, rows in self._by_sql.get(sql, ()):
            if _same_params(known, params):
                return _copy_rows(rows)
        return None

    def forget(self, table: str) -> None:
        """Oublie les réponses des requêtes qui lisent `table`."""
        pattern = re.compile(r"\b%s\b" % re.escape(table), re.I)
        for sql in [sql for sql in self._by_sql if pattern.search(sql)]:
            del self._by_sql[sql]

    def put(self, sql: str, params: tuple, rows: list[dict]) -> None:
        self._by_sql.setdefault(sql, []).append((params, rows))


class _Recorder:
    """La vue à blanc : les requêtes ordinaires sont seulement enregistrées.

    `prerequisite_query` peut résoudre une sonde de schéma explicitement
    marquée et les lectures déjà enregistrées avant de poursuivre.
    """

    def __init__(self, db, answers: _Answers):
        self._db = db
        self._answers = answers
        self.cfg = db.cfg
        self.name = db.name
        self.misses: list[tuple[str, tuple]] = []

    def __getattr__(self, name: str):
        value = getattr(self._db, name)
        if callable(value):
            raise _Abort(name)  # une méthode inconnue : on ne devine pas
        return value

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        params = tuple(params or ())
        rows = self._answers.get(sql, params)
        if rows is not None:
            return rows
        if not pure_read(sql):
            raise _Abort(sql)
        if sql.count("%s") != len(params) or (sql, params) in self._answers.refused:
            # requête bâtie sur une réponse vide de la passe à blanc : elle
            # serait refusée ; la vraie passe la construira correctement
            return []
        if not any(s == sql and _same_params(p, params) for s, p in self.misses):
            self.misses.append((sql, params))
        return []

    def query_batch(self, items: Sequence[tuple]) -> list[list[dict]]:
        return [self.query(sql, params) for sql, params in map(_batch_item, items)]

    def execute(self, *_a, **_k):
        raise _Abort("execute")

    def script(self, *_a, **_k):
        raise _Abort("script")

    def transaction(self):
        raise _Abort("transaction")

    def listen(self, *_a, **_k):
        raise _Abort("listen")

    def close(self) -> None:
        pass


class _Replay:
    """La connexion vue par la vraie passe : lectures servies par les réponses
    gardées tant qu'aucune écriture n'a eu lieu, le reste va à la base."""

    def __init__(self, db, answers: _Answers, *, owns: bool = False):
        self._db = db
        self._answers: _Answers | None = answers
        #: `prefetch` : la vue remplace la connexion, sa fermeture la ferme
        self._owns = owns

    def __getattr__(self, name: str):
        return getattr(self._db, name)

    def _cut(self, sql: str = "") -> None:
        match = _INSERT_RE.match(sql or "")
        if match and self._answers is not None and match.group(1).lower() in APPEND_ONLY:
            self._answers.forget(match.group(1).lower())
            return
        self._answers = None

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        if self._answers is not None:
            rows = self._answers.get(sql, tuple(params or ()))
            if rows is not None:
                return rows
        if not pure_read(sql):
            self._cut(sql)
        return self._db.query(sql, params)

    def query_batch(self, items: Sequence[tuple]) -> list[list[dict]]:
        items = [_batch_item(item) for item in items]
        out: list = [None] * len(items)
        todo = []
        for index, (sql, params) in enumerate(items):
            rows = self._answers.get(sql, params) if self._answers is not None else None
            if rows is None:
                todo.append(index)
            else:
                out[index] = rows
        if todo:
            for index, rows in zip(todo, self._db.query_batch([items[i] for i in todo])):
                out[index] = rows
        return out

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        self._cut(sql)
        return self._db.execute(sql, params)

    def script(self, sql: str) -> None:
        self._cut()
        return self._db.script(sql)

    def transaction(self, **kwargs):
        self._cut()
        return self._db.transaction(**kwargs)

    def close(self) -> None:
        if self._owns:
            self._db.close()
        # sinon la connexion appartient à l'appelant de `batched`


def is_dry_pass(db) -> bool:
    """La connexion est-elle une passe à blanc de `batched` ?

    Une passe à blanc découvre les lectures de base : un appelant qui lit
    autre chose (une sonde réseau, #2582) doit attendre la vraie passe,
    sinon la sonde est refaite à chaque niveau de préchargement."""
    return isinstance(db, _Recorder)


def prerequisite_query(db, sql: str, params: Sequence[Any] = ()) -> list[dict]:
    """Read a schema prerequisite before discovering its dependent queries.

    An ordinary dry-pass miss returns []; for a schema probe that would
    invent an old schema and preload its expensive fallback queries. Resolve
    this explicit prerequisite immediately and retain its actual answer in
    the preload window. Ordinary queries still make no I/O in the dry pass.
    """
    if isinstance(db, _Recorder):
        params = tuple(params or ())
        rows = db._answers.get(sql, params)
        if rows is None:
            if not pure_read(sql):
                raise _Abort("prerequisite must be a pure read")
            db.query(sql, params)  # record the prerequisite with pending reads
            _fill_answers(db._db, db._answers, db.misses)
            db.misses.clear()
            rows = db._answers.get(sql, params)
            return rows if rows is not None else []
        return rows
    return db.query(sql, params)


def batched(db, fn, *, levels: int = 4):
    """Exécute `fn(db)` en regroupant ses lectures (voir plus haut).

    `levels` borne les passes ordinaires de préchargement (une requête qui
    dépend d'une autre demande une passe de plus). Une sonde explicitement
    marquée `prerequisite_query` résout ses dépendances avant de continuer
    la passe. Rend la valeur de `fn`.
    """
    if isinstance(db, (_Recorder, _Replay)) or not hasattr(db, "query_batch"):
        return fn(db)
    return fn(_Replay(db, _preload(db, fn, levels)))


def prefetch(db, fn, *, levels: int = 4):
    """Précharge les lectures de `fn` (passes à blanc, voir plus haut) et rend
    une connexion qui les sert : le code qui suit, inchangé, lit depuis ces
    réponses ; toute autre requête va à la base. La fermer ferme `db`.

    Pour une commande dont le code de lecture est déjà écrit en ligne :
    `db = db_mod.prefetch(db, lambda d: (registry.overview(d), …))`."""
    if isinstance(db, (_Recorder, _Replay)) or not hasattr(db, "query_batch"):
        return db
    return _Replay(db, _preload(db, fn, levels), owns=True)


def _schema_migrated(db) -> bool:
    """La sonde de schéma répond-elle oui ? Sert à distinguer une base non
    migrée d'une lecture optionnelle qui manque une table (L521)."""
    try:
        require_schema(db)
    except DbError:
        return False
    return True


def _requery_faulty(db, items: list[tuple[str, tuple]]) -> list:
    """Repli du préchargement, une requête à la fois : les fautives sont
    écartées (`None`), une base injoignable remonte."""
    results: list = []
    for sql, params in items:
        try:
            results.append(db.query(sql, params))
        except Unavailable:
            raise
        except DbError:
            results.append(None)
    return results


def _fill_answers(db, answers: _Answers, items: list[tuple]) -> None:
    try:
        results = db.query_batch(items)
    except Unavailable:
        raise
    except SchemaMissing:
        # `SchemaMissing` recouvre deux cas (L521) : la sonde dit que la
        # base n'est pas migrée — à dire tout de suite —, ou une lecture
        # optionnelle référence une table d'une migration absente. Le
        # pilote psql rend la seconde en `DbError`, psycopg en
        # `SchemaMissing` : sans cette distinction, `work show` échouait
        # sous psycopg au lieu de rendre « resolutions: unavailable »
        # (L160d). La lecture fautive est écartée ; la vraie passe la
        # redemandera à l'appelant, qui sait quoi en faire.
        if not _schema_migrated(db):
            raise
        results = _requery_faulty(db, items)
    except DbError:
        # une requête de la passe à blanc est invalide (bâtie sur une
        # réponse vide) : le lot échoue en entier. Repli : une à une, les
        # fautives écartées — la vraie passe fera les bonnes.
        results = _requery_faulty(db, items)
    for (sql, params), rows in zip(items, results):
        if rows is None:
            answers.refused.append((sql, params))
        else:
            answers.put(sql, params, rows)


def _preload(db, fn, levels: int) -> _Answers:
    answers = _Answers()
    for _level in range(levels):
        recorder = _Recorder(db, answers)
        try:
            fn(recorder)
        except Exception:
            pass  # réponses vides ou écriture : on garde ce qui a été noté
        if not recorder.misses:
            break
        _fill_answers(db, answers, recorder.misses)
    return answers


def listener(db: PsqlDriver | PsycopgDriver, channels: Iterable[str]) -> "Listener | None":
    """Ouvre un écouteur, ou None si le pilote ne sait pas écouter."""
    try:
        return db.listen(channels)
    except (Unavailable, DbError, NotImplementedError):
        return None


#: type commun aux deux pilotes (et à une transaction psql ouverte, même interface)
Db = Union[PsqlDriver, PsycopgDriver, _PsqlTransaction]
Listener = Union[_PsqlListener, _PsycopgListener]
