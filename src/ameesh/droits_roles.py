# SPDX-License-Identifier: AGPL-3.0-only
"""Replay the replayable role contracts after the staging migrations (#7986).

`#7982` decoupled the supervisor role's contract from the owner's station: the
staging sequence replays `deploy/sql/rejeu-superviseur.sql` right after
`migrate`, under the table owner's connection, before restarting any executor.
The same hole exists for every other role whose column/table contract is a
`deploy/sql/role-*.sql` script with no automatic caller: a migration that adds
a column or a table to the contract leaves the role without that right until an
administrator re-runs the script by hand.

This module carries the declared list of scripts that the migration owner can
replay. Each entry has its own SQL replay script, which:

* checks that the role exists and prints `absent, rejeu saute` otherwise;
* replays the grant/revoke part of the reviewed role script in replay mode
  (no `CREATE ROLE`, no `ALTER ROLE`, no password, no membership), and runs the
  same contract audit in the same transaction;
* refuses (non-zero) on a missing or extra right, naming it, and rolls back.

The scripts that cannot run under the migration owner, or are already replayed
by another migration-path caller, declare it in their own SQL header
(`-- rejeu-exempte:` and `-- rejeu-ailleurs:`, read by `exemptions()` and
`replayed_elsewhere()`): the declaration and its reason live in the SQL file,
not in an executed core string (#7634, #7660). `tests/test_7986_rejeu_roles.py`
requires every `deploy/sql/role-*.sql` to be replayed here, declared elsewhere,
or exempted.

Exit codes: 0 every replay succeeded or was skipped, 1 one contract was refused
(the violated right is named on stderr), 2 could not run (psql, database or
script unavailable), 3 the audit did not conclude (client timeout, or server
timeout SQLSTATE 57014/55P03 (#10901), after the one bounded retry).
A refusal wins over a non-conclusive audit: it is the only code that means the
rights drifted (#10345).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass, replace

from . import config, db as db_mod


@dataclass(frozen=True)
class Replay:
    """One replayed role script and its SQL replay script."""

    role_script: str
    script: str
    #: default role names the script addresses, for the declared list/readers
    roles: tuple[str, ...] = ()
    #: extra psql -v variables required by the replay script
    variables: tuple[tuple[str, str], ...] = ()
    #: environment variable holding the role name passed as `-v role=...`
    #: (executor contract, whose role may be renamed by the administrator)
    role_env: str | None = None


#: The role scripts replayed by this module. Each one is a grant-only contract:
#: the migration owner (table owner, no CREATEROLE) can reapply it.
#:
#: #7986, limite déclarée (N1 de la relecture auditeur) : le rejeu vise le nom
#: par défaut du script. Sur une base où ce nom sert à une autre équipe (autre
#: schéma), l'audit refuse les droits hors du schéma et la séquence s'arrête
#: (code 7) au lieu de deviner ; l'administrateur rejoue alors le script avec
#: le nom de son équipe (`psql -v role=<nom> -f deploy/sql/rejeu-approve.sql`)
#: ou renomme le rôle. Le rejeu ne crée, n'altère ni ne renomme jamais un rôle.
REPLAYS: tuple[Replay, ...] = (
    Replay(
        "role-executor.sql",
        "rejeu-executor.sql",
        ("ameesh_executor",),
        role_env="AMEESH_EXECUTOR_ROLE",
    ),
    Replay("role-roadmap-portfolio.sql", "role-roadmap-portfolio.sql"),
    Replay(
        "role-superviseur-contenus.sql",
        "rejeu-superviseur-contenus.sql",
        ("ameesh_superviseur_contenus",),
    ),
    Replay(
        "role-approve.sql",
        "rejeu-approve.sql",
        ("ameesh_approve",),
    ),
    Replay(
        "role-module-writers.sql",
        "rejeu-module-writers.sql",
        ("ameesh_canon_sync", "ameesh_it_proof", "ameesh_it_qa"),
    ),
    Replay(
        "role-pod-provisioner.sql",
        "rejeu-pod-provisioner.sql",
        ("ameesh_pod_provisioner", "ameesh_pod_admission"),
    ),
)

#: Header markers of a role script's declaration, read from the SQL file: an
#: executable core string must not name a Manaty role (#7634, #7660).
ELSEWHERE_MARKER = "-- rejeu-ailleurs:"
EXEMPTION_MARKER = "-- rejeu-exempte:"

#: #10345 : un délai client n'est pas un refus de droit. Un contrat qui expire
#: est rejoué une fois, après une courte pause (l'hôte peut être sous pression)
#: et avec une borne serveur doublée (au moins 60 s) ; s'il expire encore,
#: l'audit est « non concluante : délai », jamais « refusé ».
RETRY_PAUSE_S = 10.0
RETRY_TIMEOUT_MS = 60_000.0

#: #10345 : codes du module. Le refus (1) prime sur le non-concluant (2, 3) :
#: seul un refus prouve une dérive des droits.
REFUSED = 1
UNAVAILABLE = 2
NON_CONCLUSIVE = 3

#: #10901 : SQLSTATE d'un délai côté serveur sur une sortie psql rc=3 :
#: 57014 (`statement_timeout`, requête annulée) et 55P03 (`lock_timeout`,
#: verrou non obtenu). Le script n'a pas conclu, il n'a pas été refusé : non
#: concluant, rejoué une fois avec la borne doublée comme un délai client.
SERVER_TIMEOUT_STATES = frozenset((db_mod.QUERY_CANCELED, "55P03"))
#: ligne de sévérité psql `verbose` d'un script `-f` : préfixe
#: « psql:<fichier>:<ligne>: », puis « <sévérité>:  <SQLSTATE>: ». La sévérité
#: peut être traduite (ERREUR) : seul le code tranche, jamais le libellé.
_SCRIPT_ERROR_RE = re.compile(
    r"^(?:psql:[^\n]*?:\d+:\s+)?(\w+):\s+([0-9A-Z]{5}):", re.MULTILINE)


def _script_sqlstate(stderr: str) -> str | None:
    """SQLSTATE de la première erreur (hors classes 00/01/02) d'un script psql."""
    for match in _SCRIPT_ERROR_RE.finditer(stderr or ""):
        if match.group(2)[:2] not in ("00", "01", "02"):
            return match.group(2)
    return None


def _role_headers(sql_dir: str, marker: str) -> dict[str, str]:
    """Role scripts whose header starts with `marker`, with the rest of the line."""
    found: dict[str, str] = {}
    try:
        names = sorted(os.listdir(sql_dir))
    except OSError:
        return found
    for name in names:
        if not (name.startswith("role-") and name.endswith(".sql")):
            continue
        path = os.path.join(sql_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                text = line.strip()
                if text.startswith(marker):
                    found[name] = text[len(marker):].strip()
                    break
    return found


def replayed_elsewhere(sql_dir: str) -> dict[str, str]:
    """Role scripts whose header declares another replay caller (#7986).

    A `role-*.sql` script carries `-- rejeu-ailleurs: <reason>` when another
    migration-path caller already replays its contract. The manifest test
    requires every role script to be replayed here, declared elsewhere this
    way, or exempted; an undeclared script fails instead of being ignored.
    """
    return _role_headers(sql_dir, ELSEWHERE_MARKER)


def exemptions(sql_dir: str) -> dict[str, str]:
    """Role scripts whose header declares why the migration owner cannot replay it.

    A `role-*.sql` script carries `-- rejeu-exempte: <reason>` when its contract
    needs an administrator with more rights than the migration owner. The
    reason lives in the SQL file, not in an executed core string (#7660).
    """
    return _role_headers(sql_dir, EXEMPTION_MARKER)


def _attempt(cfg, item: Replay, path: str, *, timeout_ms: float | None = None
             ) -> tuple[int, str]:
    """One psql attempt for one contract; (code, one-line verdict)."""
    if timeout_ms is not None:
        cfg = replace(cfg, statement_timeout_ms=timeout_ms)
    try:
        driver = db_mod.PsqlDriver(cfg)
    except db_mod.ClientTimeout as exc:
        return NON_CONCLUSIVE, str(exc)
    except db_mod.Unavailable as exc:
        return UNAVAILABLE, "%s : %s" % (item.role_script, exc)
    try:
        args: list[str] = []
        if item.role_env:
            role = os.environ.get(item.role_env) or "ameesh_executor"
            args += ["-v", "role=%s" % role]
        for key, value in item.variables:
            args += ["-v", "%s=%s" % (key, value)]
        args += ["-f", path]
        proc = driver._run(args)
    except db_mod.ClientTimeout as exc:
        return NON_CONCLUSIVE, str(exc)
    except db_mod.Unavailable as exc:
        return UNAVAILABLE, "%s : %s" % (item.role_script, exc)
    finally:
        driver.close()
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode == 0:
        return 0, proc.stdout.strip() or "%s rejoue" % item.role_script
    detail = next((line.split("ERROR:", 1)[1].strip() for line in proc.stderr.splitlines()
                   if "ERROR:" in line), "psql code %d" % proc.returncode)
    # psql -v ON_ERROR_STOP : 3 = SQL error of the script, the rest did not run it
    if proc.returncode == 3:
        state = _script_sqlstate(proc.stderr)
        if state in SERVER_TIMEOUT_STATES:
            # #10901 : un délai serveur (verrou attendu, requête annulée) n'est
            # pas un refus de droit : même traitement que le délai client.
            return NON_CONCLUSIVE, "délai serveur SQLSTATE %s : %s" % (state, detail)
        return REFUSED, "%s refuse : %s" % (item.role_script, detail)
    return UNAVAILABLE, "%s refuse : %s" % (item.role_script, detail)


def replay(cfg, sql_dir: str, item: Replay, *,
           retry_pause: float = RETRY_PAUSE_S,
           retry_timeout_ms: float | None = None) -> tuple[int, str]:
    """Run one replay script, with one bounded retry on a client or server timeout.

    #10345 : the 35 s client timeout used to surface as the same code 7 as an
    audit refusal, and a single slow query launched a GRANT-drift hunt. A
    timeout is now non-conclusive: the contract is replayed once with a longer
    server bound (and a short pause), then reported as `audit non concluante :
    délai` if it still does not answer. A real refusal is returned at once and
    never retried.
    """
    path = os.path.join(sql_dir, item.script)
    if not os.path.isfile(path):
        return UNAVAILABLE, "%s : %s introuvable" % (item.role_script, path)
    code, verdict = _attempt(cfg, item, path)
    if code != NON_CONCLUSIVE:
        return code, verdict
    if retry_timeout_ms is None:
        base = float(getattr(cfg, "statement_timeout_ms", 0) or 0)
        retry_timeout_ms = max(RETRY_TIMEOUT_MS, base * 2)
    sys.stderr.write(
        "%s : audit non concluante : délai (%s) ; nouvel essai dans %ss "
        "avec une borne de %ss\n"
        % (item.role_script, verdict, retry_pause, retry_timeout_ms / 1000.0))
    if retry_pause and retry_pause > 0:
        time.sleep(retry_pause)
    code, retry_verdict = _attempt(cfg, item, path, timeout_ms=retry_timeout_ms)
    if code == 0:
        return 0, "%s (second essai après délai)" % retry_verdict
    if code == NON_CONCLUSIVE:
        return NON_CONCLUSIVE, (
            "%s : audit non concluante : délai (%s, deux essais)"
            % (item.role_script, retry_verdict))
    return code, retry_verdict


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay the replayable role contracts and audit them (staging, #7986)")
    parser.add_argument("--sql-dir", required=True,
                        help="deploy/sql of the snapshot being deployed")
    parser.add_argument("--only", action="append", default=[],
                        choices=[item.role_script for item in REPLAYS],
                        help="replay only this role script (repeatable)")
    args = parser.parse_args(argv)
    cfg = config.load(register_credentials=False)
    codes: list[int] = []
    for item in REPLAYS:
        if args.only and item.role_script not in args.only:
            continue
        try:
            code, verdict = replay(cfg, args.sql_dir, item)
        except db_mod.DbError as exc:
            code, verdict = UNAVAILABLE, "%s : rejeu illisible : %s" % (item.role_script, exc)
        print(verdict, file=sys.stderr if code else sys.stdout)
        codes.append(code)
    # #10345 : un refus de droit prime sur un audit non concluant ; un délai
    # n'est jamais annoncé comme un refus par l'appelant (codes 7/8/9).
    for code in (REFUSED, NON_CONCLUSIVE, UNAVAILABLE):
        if code in codes:
            return code
    return 0


if __name__ == "__main__":
    sys.exit(main())
