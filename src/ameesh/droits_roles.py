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
script unavailable).
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass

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


def replay(cfg, sql_dir: str, item: Replay) -> tuple[int, str]:
    """Run one replay script; (exit code, one-line verdict)."""
    path = os.path.join(sql_dir, item.script)
    if not os.path.isfile(path):
        return 2, "%s : %s introuvable" % (item.role_script, path)
    try:
        driver = db_mod.PsqlDriver(cfg)
    except db_mod.Unavailable as exc:
        return 2, "%s : %s" % (item.role_script, exc)
    try:
        args: list[str] = []
        if item.role_env:
            role = os.environ.get(item.role_env) or "ameesh_executor"
            args += ["-v", "role=%s" % role]
        for key, value in item.variables:
            args += ["-v", "%s=%s" % (key, value)]
        args += ["-f", path]
        proc = driver._run(args)
    except db_mod.Unavailable as exc:
        return 2, "%s : %s" % (item.role_script, exc)
    finally:
        driver.close()
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode == 0:
        return 0, proc.stdout.strip() or "%s rejoue" % item.role_script
    detail = next((line.split("ERROR:", 1)[1].strip() for line in proc.stderr.splitlines()
                   if "ERROR:" in line), "psql code %d" % proc.returncode)
    # psql -v ON_ERROR_STOP : 3 = SQL error of the script, the rest did not run it
    code = 1 if proc.returncode == 3 else 2
    return code, "%s refuse : %s" % (item.role_script, detail)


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
    worst = 0
    for item in REPLAYS:
        if args.only and item.role_script not in args.only:
            continue
        try:
            code, verdict = replay(cfg, args.sql_dir, item)
        except db_mod.DbError as exc:
            code, verdict = 2, "%s : rejeu illisible : %s" % (item.role_script, exc)
        print(verdict, file=sys.stderr if code else sys.stdout)
        worst = max(worst, code)
    return worst


if __name__ == "__main__":
    sys.exit(main())
