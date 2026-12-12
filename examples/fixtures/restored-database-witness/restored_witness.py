# SPDX-License-Identifier: AGPL-3.0-only
"""External witness of ``Fixture.attach`` on a restored database (#10234).

A consumer rehearses an upgrade on a disposable PostgreSQL database it
restored from a backup and keeps owning.  This distribution plays both parts:

* the **operator**, with its own SQL client (``psql``) on its own database:
  it creates the database, restores a schema (here ``ameesh migrate`` into the
  non-public schema ``rehearsal`` stands in for ``pg_restore``), writes a
  marker table, later records a non-additive migration this release does not
  know (as a backup of a newer release would carry), and drops the database
  at the end;
* the **smoke**, through the published surfaces only
  (:mod:`ameesh.public.fixture`, :mod:`ameesh.public.mail`) and the installed
  executables: it attaches the database, sees the marker, runs one bounded
  runner pass (``--once --wait``) with a fake harness written under the
  fixture root (no real model), gets a mail receipt and a turn held under a
  lease on that schema, then closes; the database, the schema and the marker
  survive.  On the incompatible inventory the attachment still succeeds, and
  the installed writer refuses.

It never imports ``tests.support`` or a private ameesh module.  Run it with
``AMEESH_FIXTURE_ADMIN_DSN`` set to a DSN allowed to CREATE DATABASE (see
README.md).  It prints one JSON report and exits 0 only if every check passed.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile

from ameesh.public import fixture as public_fixture
from ameesh.public import mail as public_mail

SCHEMA = "ameesh-restored-database-witness/1"
#: the non-public schema the consumer restored
REHEARSAL = "rehearsal"
#: the operator's database name: the consumer's own, not ``ameesh_fixture_*``
DATABASE_PREFIX = "rehearsal_"
MARKER = "consumer_marker"
ACTOR = "orchestre"
PEER = "relecteur"
HOST = "atelier"
PROJECT = "rehearsal"
#: a non-additive migration of a newer release, unknown to this one
FUTURE = (9999, "future_non_additive", "f" * 64)
#: the runner pass is bounded: it waits this long for the woken turn
RUNNER_WAIT = "20"


class WitnessFailure(AssertionError):
    """A published element is missing or behaves differently."""


# -- the operator: its own SQL client on its own database ----------------------
def _psql(dsn: str, statement: str) -> str:
    done = subprocess.run(["psql", "-w", "-X", "-v", "ON_ERROR_STOP=1", "-d", dsn,
                           "-Atc", statement],
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise WitnessFailure("operator psql refused: %s"
                             % (done.stderr or "").strip()[-500:])
    return done.stdout.strip()


def _with_database(dsn: str, name: str) -> str:
    """The admin DSN pointed at the operator's database (URI or keywords)."""
    if dsn.startswith(("postgresql://", "postgres://")):
        head, _, query = dsn.partition("?")
        scheme, _, rest = head.partition("://")
        authority = rest.split("/", 1)[0]
        return "%s://%s/%s%s" % (scheme, authority, name, "?" + query if query else "")
    words = [word for word in dsn.split() if not word.startswith("dbname=")]
    return " ".join(words + ["dbname=%s" % name])


def _restore(dsn: str, root: str) -> None:
    """Stand-in for ``pg_restore``: the released schema in ``rehearsal``."""
    config = os.path.join(root, "operator-config.json")
    with open(config, "w", encoding="utf-8") as handle:
        handle.write("{}\n")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("AMEESH_", "AGENT_MESH_", "AGENT_MAIL_"))}
    env.update({"AMEESH_DSN": dsn, "AMEESH_SCHEMA": REHEARSAL,
                "AMEESH_CONFIG": config})
    done = subprocess.run([sys.executable, "-m", "ameesh", "migrate"], env=env,
                          cwd=root, capture_output=True, text=True, timeout=900)
    if done.returncode != 0:
        raise WitnessFailure("operator restore (migrate) refused: %s"
                             % (done.stderr or "").strip()[-500:])


def _marker(dsn: str) -> list:
    return _psql(dsn, "SELECT token FROM %s.%s ORDER BY token"
                 % (REHEARSAL, MARKER)).splitlines()


def _schema_present(dsn: str) -> bool:
    return _psql(dsn, "SELECT count(*) FROM pg_namespace WHERE nspname = '%s'"
                 % REHEARSAL) == "1"


# -- the consumer's canon and fake harness -------------------------------------
INDEX = """---
type: Index
title: rehearsal canon
---

# rehearsal canon
"""

FEDERATION = """id: rehearsal
root: canon
members: []
extensions:
  ameesh:
    projects:
      %s:
        modules: [work-types]
""" % PROJECT

HOST_CARD = """---
type: Host
title: %s
responsible: human:owner
policy:
  harnesses: [deepseek]
  providers: [deepseek]
  credential_modes: [api-key]
  workspaces:
    roots: {%s: %%(workspace)s}
  max_agents: 4
  # the host load of a shared CI runner is not the witness's subject (#10297)
  resources:
    max_load: 10000
---

# %s
""" % (HOST, PROJECT, HOST)

MEMBER_CARD = """---
type: Member
title: owner
description: "The consumer's rehearsal human."
roles: [project-lead, reviewer]
authenticators: []
---

# owner
"""


def _agent(name: str) -> str:
    return """---
type: Agent
title: %s
responsible: human:owner
team: %s
capabilities: [read, propose]
harness: deepseek
provider: deepseek
credential_mode: api-key
---

# %s
""" % (name, PROJECT, name)


def _placement(name: str) -> str:
    return """---
type: Placement
title: %s@%s
agent: %s
hosts: [%s]
credential_mode: api-key
---

# %s on %s
""" % (name, HOST, name, HOST, name, HOST)


#: the fake harness: answers the version probe, logs the turn, ends the turn
FAKE_HARNESS = """#!%s
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("9.9.9")
    sys.exit(0)
with open(os.environ["RESTORED_WITNESS_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({key: os.environ.get(key, "") for key in (
        "AGENT_MAIL_NAME", "AMEESH_SCHEMA", "AMEESH_LEASE_EPOCH",
        "AMEESH_RUNNER_ID")}) + "\\n")
print(json.dumps({"type": "session", "sessionId": "rehearsal-session"}), flush=True)
print(json.dumps({"type": "final", "text": "done", "cost_usd": 0}), flush=True)
"""


def _canon_files(workspace: str) -> dict:
    return {
        "index.md": INDEX,
        "federation.yaml": FEDERATION,
        "membres/owner.md": MEMBER_CARD,
        "hotes/%s.md" % HOST: HOST_CARD % {"workspace": workspace},
        "agents/%s.md" % ACTOR: _agent(ACTOR),
        "agents/%s.md" % PEER: _agent(PEER),
        "placements/%s-%s.md" % (ACTOR, HOST): _placement(ACTOR),
        "placements/%s-%s.md" % (PEER, HOST): _placement(PEER),
    }


def _json(proc, label: str):
    if proc.returncode != 0:
        raise WitnessFailure("%s: exit %d: %s%s" % (
            label, proc.returncode, (proc.stderr or "").strip()[-500:],
            (proc.stdout or "").strip()[-500:]))
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise WitnessFailure("%s: no JSON document" % label) from exc


def _refusal(call, label: str) -> dict:
    try:
        call()
    except public_fixture.FixtureError as exc:
        return {"error": type(exc).__name__, "code": exc.code}
    raise WitnessFailure("%s: accepted, expected a refusal" % label)


# -- the smoke: published surfaces only ----------------------------------------
def _smoke(dsn: str, admin_dsn: str, report: dict) -> None:
    fixture = public_fixture.Fixture.attach(dsn, schema=REHEARSAL)
    root = fixture.root
    try:
        attachment = fixture.attachment or {}
        if (attachment.get("schema") != public_fixture.ATTACH_SCHEMA
                or attachment.get("database_schema") != REHEARSAL
                or not attachment.get("migrations")):
            raise WitnessFailure("attachment report: %r" % attachment)
        env = fixture.env()
        if env["AMEESH_SCHEMA"] != REHEARSAL or env["AMEESH_DSN"] != dsn:
            raise WitnessFailure("the child environment does not select the restored schema")
        if admin_dsn in env.values():
            raise WitnessFailure("the admin DSN leaked into the child environment")
        if _marker(fixture.dsn) != ["restored"]:
            raise WitnessFailure("the restored marker is not visible")
        report["attach"] = {"database": fixture.database, "schema": fixture.schema,
                            "migrations": attachment["migrations"],
                            "latest": attachment["latest"], "marker": True}

        # A canon, the agents of the host, a mail and one bounded runner pass.
        workspace = fixture.path("workspace")
        os.makedirs(workspace, exist_ok=True)
        fixture.canon(_canon_files(workspace))
        _json(fixture.cli("canon", "sync", "--json", "--host", HOST), "canon sync")
        harness = fixture.write("bin/dsh", FAKE_HARNESS % sys.executable)
        os.chmod(harness, 0o700)
        log = fixture.path("turns.jsonl")
        receipt = public_mail.submit(fixture.db, ACTOR, public_mail.Submission(
            PEER, "rehearsal hello", idempotency_key="rehearsal-1"))
        runner = fixture.run(
            [sys.executable, "-m", "ameesh.runner"], "--once", "--wait", RUNNER_WAIT,
            "--host", HOST, "--agents", PEER,
            env={"AMEESH_HOST": HOST, "AMEESH_DSH_BIN": harness, "AMEESH_MAIL_BATCH": "0",
                 "DEEPSEEK_API_KEY": "rehearsal-not-a-key",
                 "RESTORED_WITNESS_LOG": log},
            timeout=300)
        output = (runner.stdout or "") + (runner.stderr or "")
        if runner.returncode != 0 or "lease acquired: %s" % PEER not in output:
            raise WitnessFailure("bounded runner pass (exit %d): %s"
                                 % (runner.returncode, output[-1500:]))
        turns = [json.loads(line) for line in fixture.read("turns.jsonl").splitlines()
                 if line.strip()] if os.path.exists(log) else []
        held = [turn for turn in turns if turn.get("AGENT_MAIL_NAME") == PEER]
        if not held or held[0]["AMEESH_SCHEMA"] != REHEARSAL \
                or not held[0]["AMEESH_LEASE_EPOCH"]:
            raise WitnessFailure("no turn held under a lease on the restored schema: %r"
                                 % turns)
        delivered = [entry for entry in public_mail.history(
            fixture.db, ACTOR, peer=PEER).entries if entry.id == receipt.id]
        if not delivered or delivered[0].delivered_ts is None:
            raise WitnessFailure("the mail receipt was not delivered by the turn")
        report["runner"] = {"receipt": receipt.id, "delivered": True,
                            "lease": {"agent": PEER, "epoch": bool(held[0]["AMEESH_LEASE_EPOCH"]),
                                      "schema": held[0]["AMEESH_SCHEMA"]}}
    finally:
        fixture.close()
    report["close"] = {"root_removed": not os.path.exists(root),
                       "schema": _schema_present(dsn), "marker": _marker(dsn)}
    if report["close"] != {"root_removed": True, "schema": True, "marker": ["restored"]}:
        raise WitnessFailure("close() touched the consumer's database: %r" % report["close"])


def _incompatible(dsn: str, report: dict) -> None:
    """A newer release's non-additive entry: attach succeeds, the writer refuses."""
    _psql(dsn, "INSERT INTO %s.schema_migrations (version, name, checksum)"
          " VALUES (%d, '%s', '%s');"
          " INSERT INTO %s.schema_non_additive_migrations (version, name, checksum)"
          " VALUES (%d, '%s', '%s')"
          % ((REHEARSAL,) + FUTURE + (REHEARSAL,) + FUTURE))
    with public_fixture.Fixture.attach(dsn, schema=REHEARSAL) as fixture:
        refused = fixture.mail("send", PEER, "after the newer release", "--from", ACTOR)
        if refused.returncode == 0:
            raise WitnessFailure("an older writer was admitted on an incompatible schema")
        reason = (refused.stderr or "") + (refused.stdout or "")
        if "writes refused" not in reason:
            raise WitnessFailure("the writer refusal is not the admission's: %s"
                                 % reason[-500:])
        report["incompatible"] = {"attached": True, "writer_refused": True,
                                  "latest": fixture.attachment["latest"]}
    if _marker(dsn) != ["restored"] or not _schema_present(dsn):
        raise WitnessFailure("a refused smoke touched the consumer's database")


def _refusals(dsn: str, report: dict) -> None:
    report["refusals"] = {
        "invalid": _refusal(lambda: public_fixture.Fixture.attach(
            dsn, schema="Rehearsal; DROP SCHEMA rehearsal"), "invalid schema"),
        "absent": _refusal(lambda: public_fixture.Fixture.attach(
            dsn, schema="rehearsal_absent"), "absent schema"),
    }


def run(admin_dsn: str, report: dict) -> None:
    name = DATABASE_PREFIX + secrets.token_hex(8)
    dsn = _with_database(admin_dsn, name)
    scratch = tempfile.mkdtemp(prefix="restored-witness-")
    _psql(admin_dsn, 'CREATE DATABASE "%s"' % name)
    try:
        _restore(dsn, scratch)
        _psql(dsn, "CREATE TABLE %s.%s (token text PRIMARY KEY);"
              " INSERT INTO %s.%s VALUES ('restored')" % (REHEARSAL, MARKER, REHEARSAL, MARKER))
        report["operator"] = {"database": name, "schema": REHEARSAL}
        _smoke(dsn, admin_dsn, report)
        _refusals(dsn, report)
        _incompatible(dsn, report)
        report["operator"]["kept"] = _psql(
            admin_dsn, "SELECT count(*) FROM pg_database WHERE datname = '%s'" % name) == "1"
    finally:
        # The consumer owns the database: the operator drops it, never the fixture.
        _psql(admin_dsn, 'DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % name)
        shutil.rmtree(scratch, ignore_errors=True)
    report["operator"]["dropped"] = _psql(
        admin_dsn, "SELECT count(*) FROM pg_database WHERE datname = '%s'" % name) == "0"
    report["checks"] = [key for key in ("operator", "attach", "runner", "close",
                                        "refusals", "incompatible") if key in report]


def main(argv=None) -> int:
    admin = os.environ.get("AMEESH_FIXTURE_ADMIN_DSN", "")
    if not admin:
        print("AMEESH_FIXTURE_ADMIN_DSN is required (a DSN allowed to CREATE DATABASE)",
              file=sys.stderr)
        return 2
    report = {"schema": SCHEMA, "checks": [], "ok": False}
    try:
        run(admin, report)
        report["ok"] = True
    except Exception as exc:  # noqa: BLE001 — the report is the public result
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
