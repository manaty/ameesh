# SPDX-License-Identifier: AGPL-3.0-only
"""External witness of the public surfaces, contract v1.7 (#7701/#6573/#8341/#10058).

This distribution is outside ``src/`` on purpose: it is an installed consumer,
not part of the package.  It imports only the published Python surfaces
(:mod:`ameesh.public.fixture`, :mod:`ameesh.public.mail` and
:mod:`ameesh.public.database`), runs the installed executables as subprocesses,
and never imports ``tests.support`` or an internal ameesh module.

It proves the Fixture and production-connection rows of
docs/api/module-contract-v1-coverage.md:

* a consumer-owned disposable database is created, migrated through
  ``ameesh migrate``, used by public commands, and dropped again;
* Process admission (``ameesh process check``), a Pipeline module adoption, a
  verifier acceptance, a verifier refusal and the resulting journal are
  observed through public JSON, after the documented preparation sequence
  (``canon``, ``canon sync``, ``work add``, ``module <name> adopt``);
* a lot prepared at a non-initial stage by ``Fixture.process_lot`` (#10058)
  keeps its state and version on a refused command, takes a real transition
  and replays it from another process, without writing a core table;
* usage and accounting observations (``ameesh cost turns``, ``ameesh budget``)
  are readable on the fixture;
* mail usage, refusals and races go through :mod:`ameesh.public.mail`, with one
  connection per racing thread;
* a clean child process of the fixture environment connects with the only
  public surface (``ameesh.public.database.connect()``), submits and reads
  through ``ameesh.public.mail``, closes, and observes the documented schema,
  storage and unavailable refusals without an internal import;
* an agent is put into two qualification states (an expired lease, a stale
  canon) and back with ``Fixture.agent_state`` (1.7, #8341), a ``kept``
  reservation is placed on the eve of a DST day (#10104), never by writing a
  core table, and an unknown state is refused with its code;
* a billing account's daily envelope is set by ``Fixture.account_budget``
  (#10248), read back through ``ameesh budget account --json`` (#7345) and
  leaves no row in ``ameesh reservations --json`` (#8343).

Run it with ``AMEESH_FIXTURE_ADMIN_DSN`` set to a DSN allowed to CREATE DATABASE
(see README.md).  It prints one JSON report and exits 0 only if every check
passed; the fixture drops its database before the report is printed.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, Mapping

from ameesh.public import database as public_database
from ameesh.public import fixture as public_fixture
from ameesh.public import mail as public_mail

SCHEMA = "ameesh-public-fixture-witness/1"
ACTOR = "orchestre"
PEER = "relecteur"
HOST = "atelier"
PIPELINE = "witness-delivery"
PROJECT = "witness"
STATE_AGENT = "witness-states"
#: fixed command keys of the prepared-stage scenario (UUIDs, as the registry wants)
STOP_COMMAND = "00000000-0000-4000-8000-000000010058"
REFUSED_COMMAND = "00000000-0000-4000-8000-000000010059"


#: A clean child of the fixture environment.  ``connect()`` reads the process
#: environment, so only a subprocess proves that the fixture environment is
#: enough; it imports only ``ameesh.public.*``, like an installed consumer.
CONNECT_WITNESS = r"""
import json
import os

from ameesh.public import database, mail


def refusal(env):
    # Run connect() under one refusal environment and restore it.
    saved = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        try:
            database.connect()
        except database.DatabaseError as exc:
            message = str(exc)
            return {"error": type(exc).__name__, "code": exc.code,
                    "shows_dsn": ("postgresql://" in message
                                  or "password=" in message)}
        return {"error": "", "code": "", "shows_dsn": False}
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


report = {"ok": False}
connection = None
try:
    connection = database.connect()
    report["package_contract"] = database.CONTRACT_VERSION
    report["mail_contract"] = mail.CONTRACT_VERSION
    sent = mail.submit(
        connection, os.environ["CONNECT_ACTOR"],
        mail.Submission(os.environ["CONNECT_PEER"], "public connect hello"))
    page = mail.history(connection, os.environ["CONNECT_ACTOR"],
                        peer=os.environ["CONNECT_PEER"])
    report["id"] = sent.id
    report["bodies"] = [entry.body for entry in page.entries]
    report["repr"] = repr(connection)
    report["repr_shows_dsn"] = ("postgresql://" in report["repr"]
                                or "password=" in report["repr"])
    report["refusals"] = {
        "schema": refusal({"AMEESH_SCHEMA": "witness_absent"}),
        "storage": refusal({"AMEESH_BACKEND": "mediated",
                            "AMEESH_EXEC_URL": "http://127.0.0.1:9"}),
        "unavailable": refusal({"AMEESH_DSN": "postgresql://nobody@127.0.0.1:1/none",
                                "AMEESH_CONNECT_TIMEOUT": "2"}),
    }
    report["ok"] = True
finally:
    if connection is not None:
        connection.close()
print(json.dumps(report, sort_keys=True))
"""


class WitnessFailure(AssertionError):
    """A published element is missing or behaves differently."""


# -- the consumer's own canon: two agents, a host, a placement, a Pipeline ---
INDEX = """---
type: Index
title: witness canon
---

# witness canon

A consumer-owned canon for the public fixture witness.
"""

FEDERATION = """id: witness
root: canon
members: []
extensions:
  ameesh:
    projects:
      %s:
        modules: [work-types, %s]
""" % (PROJECT, PIPELINE)

HOST_CARD = """---
type: Host
title: %s
responsible: human:owner
policy:
  harnesses: [deepseek]
  providers: [deepseek]
  credential_modes: [api-key]
  workspaces:
    roots: {%s: /srv/%s}
  max_agents: 4
---

# %s

The consumer's disposable witness host.
""" % (HOST, PROJECT, PROJECT, HOST)

MEMBER_CARD = """---
type: Member
title: owner
description: "The consumer's witness human."
roles: [project-lead, reviewer]
authenticators: []
---

# owner

The consumer's responsible human; a real canon names its own Member.
"""


def _agent(name: str) -> str:
    return """---
type: Agent
title: %s
responsible: human:owner
capabilities: [read, propose]
harness: deepseek
provider: deepseek
credential_mode: api-key
---

# %s

The consumer's witness agent.
""" % (name, name)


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


#: The workflow block is valid canon data: the same shape a Process card uses.
WORKFLOW = """schema: process-workflow/1
initial: draft
types: [docs]
stages:
  draft: {core: intake, status: Draft}
  review: {core: qa, status: Review}
  done: {core: promoted, status: Done}
  stopped: {core: closed, status: Stopped}
transitions:
  - {from: draft, to: review, guard: planning}
  - {from: draft, to: done, guard: review_requested}
  - {from: review, to: done, guard: work_completed}
  - {from: [draft, review], to: stopped, guard: stop_work}
projection:
  project: %s
  status_field: Stage
  product_field: Product
  issue_open: [draft, review]
  issue_completed: [done]
  issue_not_planned: [stopped]
""" % PROJECT

PIPELINE_CARD = """---
type: Pipeline
title: %s
name: %s
responsible: human:owner
updated: 2026-11-18
pipeline:
%s
---

# %s

A consumer-owned Pipeline card; the module is activated by the canon.
""" % (PIPELINE, PIPELINE, "\n".join("  " + line for line in WORKFLOW.splitlines()),
       PIPELINE)

PROCESS_CARD = """---
type: Process
title: %s-process
responsible: human:owner
updated: 2026-11-18
workflow:
%s
---

# %s process

A consumer-owned Process card.  ``ameesh process check`` admits its block.
""" % (PIPELINE, "\n".join("  " + line for line in WORKFLOW.splitlines()), PIPELINE)

BROKEN_PROCESS = PROCESS_CARD.replace(
    "    review: {core: qa, status: Review}\n", "")


def canon_files() -> dict:
    """The consumer's canon, as files a real project would commit."""
    return {
        "index.md": INDEX,
        "federation.yaml": FEDERATION,
        "membres/owner.md": MEMBER_CARD,
        "hotes/%s.md" % HOST: HOST_CARD,
        "agents/%s.md" % ACTOR: _agent(ACTOR),
        "agents/%s.md" % PEER: _agent(PEER),
        "placements/%s-%s.md" % (ACTOR, HOST): _placement(ACTOR),
        "placements/%s-%s.md" % (PEER, HOST): _placement(PEER),
        "pipelines/%s.md" % PIPELINE: PIPELINE_CARD,
        "processus/%s.md" % PIPELINE: PROCESS_CARD,
    }


# -- JSON helpers -----------------------------------------------------------
def _json(proc, label: str) -> Any:
    if proc.returncode != 0:
        raise WitnessFailure("%s: exit %d: %s%s" % (
            label, proc.returncode, (proc.stderr or "").strip()[-500:],
            (proc.stdout or "").strip()[-800:]))
    return _document(proc, label)


def _document(proc, label: str) -> Any:
    """Parse the JSON document of a command that also reports refusals as JSON."""
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise WitnessFailure("%s: no JSON document (exit %d): %s"
                             % (label, proc.returncode, (proc.stdout or "")[-300:])) from exc


def _ok(proc, label: str):
    if proc.returncode != 0:
        raise WitnessFailure("%s: exit %d: %s" % (label, proc.returncode,
                                                  (proc.stderr or "").strip()[-500:]))
    return proc


def _refused(proc, label: str) -> str:
    if proc.returncode == 0:
        raise WitnessFailure("%s: accepted, expected a refusal" % label)
    return (proc.stderr or "").strip()


def _error(call, label: str):
    """Run a public Python call that must refuse; return (class name, code)."""
    try:
        call()
    except Exception as exc:  # noqa: BLE001 — the published refusal is the witness
        return {"error": type(exc).__name__, "code": getattr(exc, "code", "")}
    raise WitnessFailure("%s: accepted, expected a refusal" % label)


def _race(fixture, key: str, bodies) -> list:
    """Submit the same idempotency key from one connection per thread."""
    results, errors = [], []
    barrier = threading.Barrier(len(bodies))

    def worker(body):
        connection = fixture.connect()
        try:
            barrier.wait(timeout=30)
            receipt = public_mail.submit(
                connection, ACTOR,
                public_mail.Submission(PEER, body, idempotency_key=key))
            results.append(receipt.as_dict())
        except Exception as exc:  # noqa: BLE001 — a raced refusal is an outcome
            errors.append({"error": type(exc).__name__,
                           "code": getattr(exc, "code", "")})
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(body,)) for body in bodies]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    if any(thread.is_alive() for thread in threads):
        raise WitnessFailure("idempotency race did not finish")
    return results + errors


# -- the scenario -----------------------------------------------------------
def run(admin_dsn: str, report: dict) -> None:
    fixture = public_fixture.Fixture(admin_dsn)
    database = ""
    try:
        fixture.create()
        database = fixture.database
        report["fixture"] = {"database": database, "prefix": public_fixture.DATABASE_PREFIX}
        if not database.startswith(public_fixture.DATABASE_PREFIX):
            raise WitnessFailure("database %r does not carry the published prefix" % database)

        # 1. Process admission, refusal and Pipeline activation.
        commit = fixture.canon(canon_files())
        report["canon"] = {"commit": commit}
        process_path = fixture.path("canon/processus/%s.md" % PIPELINE)
        check_proc = fixture.cli("canon", "check", "--json", "--host", HOST)
        check = _document(check_proc, "canon check")
        if check_proc.returncode != 0 or not check.get("ok"):
            raise WitnessFailure("canon check: %s"
                                 % (check.get("diagnostic")
                                    or [f.get("code") for f in check.get("findings", [])]))
        sync_proc = fixture.cli("canon", "sync", "--json", "--host", HOST)
        sync = _document(sync_proc, "canon sync")
        if sync_proc.returncode != 0 or sync.get("errors"):
            raise WitnessFailure("canon sync: %s" % (sync.get("errors") or sync.get("diagnostic")))
        active = _json(fixture.cli("modules", "--active", "--json"), "modules --active")
        names = {row.get("module") for row in active.get("active", [])}
        if PIPELINE not in names:
            raise WitnessFailure("active modules do not contain %s: %r" % (PIPELINE, names))

        admitted = _json(fixture.cli("process", "check", process_path, "--json"),
                         "process check")
        if not admitted.get("document"):
            raise WitnessFailure("process check returned no compiled document")
        refused = _refused(fixture.cli("process", "check", fixture.write(
            "broken-process.md", BROKEN_PROCESS), "--json"), "process check broken card")
        if "edge-undeclared" not in refused:
            raise WitnessFailure("broken Process card was refused without its named "
                                 "reason: %s" % refused[-300:])

        # 2. A lot, the Pipeline adoption, the verifier refusal and success.
        actor_env = {"AGENT_MAIL_NAME": ACTOR}
        added = _json(fixture.cli(
            "work", "add", "--title", "public fixture witness", "--app", PROJECT,
            "--new-project", "--assignee", ACTOR, "--estimate", "1h", "--type", "docs",
            "--json", "--actor", ACTOR), "work add")
        lot = added["lot"]["id"]
        adopted = _json(fixture.cli("module", PIPELINE, "adopt", str(lot), env=actor_env),
                        "module adopt")
        if adopted.get("workflow_stage") != "draft":
            raise WitnessFailure("adoption did not start at draft: %r" % adopted)
        denial = _refused(fixture.cli(
            "module", PIPELINE, "advance", str(lot), "--to", "done",
            "--guard", "review_requested", env=actor_env), "advance review_requested")
        if "verifier-refused" not in denial:
            raise WitnessFailure("expected verifier-refused, got: %s" % denial[-300:])
        accepted = _json(fixture.cli(
            "module", PIPELINE, "advance", str(lot), "--to", "review",
            "--guard", "planning", env=actor_env), "advance planning")
        if not accepted.get("accepted"):
            raise WitnessFailure("planning was not accepted: %r" % accepted)
        shown = _json(fixture.cli("work", "show", str(lot), "--json"), "work show")
        if shown.get("workflow_stage") != "review":
            raise WitnessFailure("journal stage is %r, expected review"
                                 % shown.get("workflow_stage"))
        notes = [event.get("note", "") for event in shown.get("events", [])]
        if not any("pipeline adopted" in note for note in notes):
            raise WitnessFailure("journal has no adoption event: %r" % notes[:5])
        if not any("draft" in note and "review" in note and "planning" in note
                   for note in notes):
            raise WitnessFailure("journal has no planning transition: %r" % notes[:5])
        report["process"] = {"lot": lot, "stage": shown.get("workflow_stage"),
                             "events": len(notes), "admitted": True, "refused": True}

        # 2b. A lot prepared at a non-initial stage, then a real transition.
        report["process_lot"] = _process_lot(fixture)

        # 3. Native usage and accounting observation, from the public CLI.
        turns = _json(fixture.cli("cost", "turns", "--json"), "cost turns")
        budget = _json(fixture.cli("budget", "--json"), "budget")
        if not isinstance(turns, dict) or "turns" not in turns:
            raise WitnessFailure("cost turns is not the documented document: %r" % turns)
        if not isinstance(budget, dict):
            raise WitnessFailure("budget is not the documented document: %r" % budget)
        report["usage"] = {"turns": len(turns.get("turns") or []),
                           "budget_keys": sorted(budget)[:8]}

        # 4. Mail usage, refusal and races through the published Python surface.
        sent = _ok(fixture.mail("send", PEER, "cli hello", "--from", ACTOR), "agent-mail send")
        if sent.returncode != 0:
            raise WitnessFailure("agent-mail send failed")
        db = fixture.db
        receipt = public_mail.submit(
            db, ACTOR, public_mail.Submission(
                PEER, "python hello", payload={"module": {"witness": True}},
                idempotency_key="witness-usage-1"))
        found = public_mail.find(db, ACTOR, PEER, "witness-usage-1")
        if found is None or found.id != receipt.id or not found.reused:
            raise WitnessFailure("find did not return the durable receipt")
        history = public_mail.history(db, ACTOR, peer=PEER)
        bodies = [entry.body for entry in history.entries]
        if "python hello" not in bodies or "cli hello" not in bodies:
            raise WitnessFailure("history does not carry both mail paths: %r" % bodies)
        refusals = {
            "reserved_actor": _error(
                lambda: public_mail.submit(
                    db, "ameesh", public_mail.Submission(PEER, "reserved")),
                "reserved actor"),
            "unknown_recipient": _error(
                lambda: public_mail.submit(
                    db, ACTOR, public_mail.Submission("nobody-here", "unknown")),
                "unknown recipient"),
            "idempotency_conflict": _error(
                lambda: public_mail.submit(
                    db, ACTOR, public_mail.Submission(
                        PEER, "another body", idempotency_key="witness-usage-1")),
                "idempotency conflict"),
        }
        identical = _race(fixture, "witness-race-1", ["same one", "same one"])
        ids = {outcome.get("id") for outcome in identical if "id" in outcome}
        if len(ids) != 1 or len(identical) != 2:
            raise WitnessFailure("identical race did not end on one durable id: %r" % identical)
        if sum(1 for outcome in identical if outcome.get("reused")) != 1:
            raise WitnessFailure("identical race did not mark exactly one reuse: %r" % identical)
        raced_history = public_mail.history(db, ACTOR, peer=PEER)
        if sum(1 for entry in raced_history.entries if entry.body == "same one") != 1:
            raise WitnessFailure("identical race left more than one durable row")
        conflicting = _race(fixture, "witness-race-2", ["first body", "second body"])
        if len(conflicting) != 2:
            raise WitnessFailure("conflicting race did not return two outcomes: %r" % conflicting)
        if sum(1 for outcome in conflicting if "id" in outcome) != 1:
            raise WitnessFailure("conflicting race did not end on one durable row: %r" % conflicting)
        if sum(1 for outcome in conflicting if outcome.get("code") == "conflict") != 1:
            raise WitnessFailure("conflicting race did not name one conflict: %r" % conflicting)
        report["mail"] = {"usage": True, "refusals": refusals,
                          "identical": identical, "conflicting": conflicting,
                          "history": len(history.entries)}

        # 5. The production connection in a clean child of the fixture
        # environment: no argument, only the public surface, then refusals.
        connect_proc = fixture.run(
            [sys.executable, "-c", CONNECT_WITNESS],
            env={"CONNECT_ACTOR": ACTOR, "CONNECT_PEER": PEER})
        if connect_proc.returncode != 0:
            raise WitnessFailure(
                "public connect child failed (exit %d): %s%s"
                % (connect_proc.returncode, (connect_proc.stdout or "")[-800:],
                   (connect_proc.stderr or "")[-800:]))
        connect = _document(connect_proc, "public connect")
        if not connect.get("ok"):
            raise WitnessFailure("public connect child: %r" % connect)
        if connect.get("package_contract") != public_database.CONTRACT_VERSION:
            raise WitnessFailure(
                "child contract %r != published %r"
                % (connect.get("package_contract"),
                   public_database.CONTRACT_VERSION))
        if connect.get("repr_shows_dsn"):
            raise WitnessFailure("the returned connection repr exposes the DSN")
        for name, code in (("schema", "schema"), ("storage", "unsupported"),
                           ("unavailable", "unavailable")):
            outcome = (connect.get("refusals") or {}).get(name) or {}
            if outcome.get("code") != code:
                raise WitnessFailure("public connect %s refusal: %r"
                                     % (name, outcome))
            if outcome.get("shows_dsn"):
                raise WitnessFailure("public connect %s refusal exposes the DSN"
                                     % name)
        if "public connect hello" not in connect.get("bodies", []):
            raise WitnessFailure("public connect child did not read its mail: %r"
                                 % connect.get("bodies"))
        report["connect"] = connect

        # 6. Qualification states through the fixture, never a core table.
        report["states"] = _states(fixture)

        # 7. The named read views are the only SQL the fixture exposes.
        agents = fixture.read_view("agent_mesh_overview", ("name", "host"))
        registered = {row["name"] for row in agents}
        if not {ACTOR, PEER} <= registered:
            raise WitnessFailure("named view does not carry the two agents: %r" % registered)
        report["views"] = {"agents": sorted(registered)}
    finally:
        fixture.close()
    report["teardown"] = {"database": database, "closed": True}
    report["checks"] = [name for name in
                        ("fixture", "canon", "process", "process_lot", "usage", "mail",
                         "connect", "states", "views", "teardown")
                        if name in report]


def _registry(fixture, lot: int) -> dict:
    """The lot's Process fields, read through ``work show --json``."""
    shown = _json(fixture.cli("work", "show", str(lot), "--json"), "work show")
    fields = {key: shown.get(key) for key in ("state", "workflow_ref", "workflow_stage",
                                              "workflow_version")}
    fields["events"] = len(shown.get("events") or [])
    return fields


def _process_lot(fixture) -> dict:
    """A lot prepared at ``review`` keeps its state on a refusal, then moves."""
    prepared = fixture.process_lot(PIPELINE, project=PROJECT, assignee=PEER,
                                   lot_type="docs", stage="review")
    lot = prepared["lot"]
    if (prepared["schema"] != public_fixture.PROCESS_LOT_SCHEMA
            or prepared["initial"] != "draft" or not prepared["prepared"]
            or prepared["workflow_stage"] != "review" or prepared["state"] != "qa"):
        raise WitnessFailure("process_lot did not prepare review: %r" % prepared)
    before = _registry(fixture, lot)
    if before["workflow_stage"] != "review" or before["state"] != "qa":
        raise WitnessFailure("work show does not carry the prepared stage: %r" % before)
    peer_env = {"AGENT_MAIL_NAME": PEER}
    denial = _refused(fixture.cli(
        "module", PIPELINE, "advance", str(lot), "--to", "done", "--guard",
        "work_completed", "--command-id", REFUSED_COMMAND, env=peer_env),
        "advance work_completed")
    if "verifier-refused" not in denial:
        raise WitnessFailure("expected verifier-refused, got: %s" % denial[-300:])
    if _registry(fixture, lot) != before:
        raise WitnessFailure("a refused command changed the lot: %r"
                             % _registry(fixture, lot))
    command = ("module", PIPELINE, "advance", str(lot), "--to", "stopped",
               "--guard", "stop_work", "--ref", "reason=abandoned",
               "--command-id", STOP_COMMAND)
    accepted = _json(fixture.cli(*command, env=peer_env), "advance stop_work")
    if not accepted.get("accepted") or accepted.get("workflow_stage") != "stopped":
        raise WitnessFailure("stop_work was not accepted: %r" % accepted)
    after = _registry(fixture, lot)
    replayed = _json(fixture.cli(*command, env=peer_env), "replay stop_work")
    if not replayed.get("replayed") or replayed.get("event_id") != accepted.get("event_id"):
        raise WitnessFailure("the replay did not return the receipt: %r" % replayed)
    if _registry(fixture, lot) != after:
        raise WitnessFailure("the replay changed the lot: %r" % _registry(fixture, lot))
    return {"lot": lot, "prepared": prepared["workflow_stage"],
            "refused": {"stage": before["workflow_stage"], "unchanged": True},
            "accepted": {"stage": after["workflow_stage"], "state": after["state"]},
            "replayed": True}


def _states(fixture) -> dict:
    """Agent states and their reverse, and one bare billing envelope."""
    registered = fixture.agent(STATE_AGENT)
    if registered["lease"]["owner"] or not registered["canon"]["fresh"]:
        raise WitnessFailure("a registered agent is not claimable: %r" % registered)
    expired = fixture.agent_state(STATE_AGENT, "lease_expired")
    if not expired["lease"]["owner"] or expired["lease"]["live"]:
        raise WitnessFailure("lease_expired: %r" % expired["lease"])
    freed = fixture.agent_state(STATE_AGENT, "lease_free")
    if freed["lease"]["owner"]:
        raise WitnessFailure("lease_free: %r" % freed["lease"])
    stale = fixture.agent_state(STATE_AGENT, "canon_stale")
    if stale["canon"]["fresh"] is not False or "canon_stale" not in stale["reasons"]:
        raise WitnessFailure("canon_stale: %r" % stale["canon"])
    fresh = fixture.agent_state(STATE_AGENT, "canon_fresh")
    if fresh["canon"]["fresh"] is not True or "canon_stale" in fresh["reasons"]:
        raise WitnessFailure("canon_fresh: %r" % fresh["canon"])
    # #10104: a kept reservation of the eve of a DST day (25 h) counts in its
    # day only; the consumer writes no account_reservations row.
    kept = fixture.agent_state(STATE_AGENT, "reservation_kept",
                               account="witness-kept", usd=2, period="2026-10-24",
                               limit_usd=100)
    if kept["reservation"]["state"] != "kept" or kept["budget"]["kept"] != 2:
        raise WitnessFailure("reservation_kept: %r" % kept)
    rolled = fixture.agent_state(STATE_AGENT, "reservation_kept",
                                 account="witness-kept", usd=1, period="2026-10-25",
                                 at="2026-10-25T00:00:00+02:00")
    if rolled["budget"]["kept"] != 1 or rolled["budget"]["period"] != "2026-10-25":
        raise WitnessFailure("reservation_kept rollover: %r" % rolled["budget"])
    fixture.agent_state(STATE_AGENT, "spend_clear")
    # #10248: the daily envelope of a billing account, without an agent, a
    # reservation or a cost row; #7345's public read carries it back.
    budget = fixture.account_budget("witness-budget", 25.5, tz="UTC")
    if (budget["schema"] != public_fixture.ACCOUNT_BUDGET_SCHEMA
            or budget["billing_account"] != "witness-budget"
            or budget["usd"] != 25.5 or budget["tz"] != "UTC"
            or budget["settled"] or budget["reserved"] or budget["kept"]
            or budget["remaining"] != 25.5):
        raise WitnessFailure("account_budget: %r" % budget)
    read = _json(fixture.cli("budget", "account", "witness-budget", "--json"),
                 "budget account")
    if (not read.get("available") or read.get("usd") != 25.5
            or read.get("tz") != "UTC" or read.get("remaining_usd") != 25.5):
        raise WitnessFailure("account budget read: %r" % read)
    view = _json(fixture.cli("reservations", "--json"), "reservations")
    if any(row.get("billing_account") == "witness-budget"
           for row in view.get("reservations") or []):
        raise WitnessFailure("account_budget created a reservation: %r" % view)
    refusal = _error(lambda: fixture.agent_state(STATE_AGENT, "no_such_state"),
                     "unknown agent state")
    return {"agent": STATE_AGENT,
            "lease_expired": {"owner": expired["lease"]["owner"],
                              "live": expired["lease"]["live"]},
            "lease_free": {"owner": freed["lease"]["owner"]},
            "canon_stale": {"fresh": stale["canon"]["fresh"],
                            "reasons": stale["reasons"]},
            "canon_fresh": {"fresh": fresh["canon"]["fresh"]},
            "reservation_kept": {
                "period": kept["reservation"]["period"], "kept": kept["budget"]["kept"],
                "next_day": {"period": rolled["budget"]["period"],
                             "hours": (rolled["budget"]["reset_ts"]
                                       - rolled["budget"]["day_start_ts"]) / 3600,
                             "kept": rolled["budget"]["kept"]}},
            "account_budget": {
                "schema": budget["schema"], "usd": budget["usd"],
                "tz": budget["tz"], "remaining": budget["remaining"],
                "reservation": False},
            "unknown": refusal,
            "contract": public_fixture.CONTRACT_VERSION}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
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
