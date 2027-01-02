# SPDX-License-Identifier: AGPL-3.0-only
"""Client interface to canon-defined roadmap projects (#9655)."""
from __future__ import annotations

import argparse
import json
import sys

from . import config, db as database, roadmap, roadmap_gantt, roadmap_project_lifecycle as lifecycle
from . import roadmap_portfolio_order as ordering, roadmap_project_identity as identity
from . import roadmap_project_links as links, roadmap_projects as projects, roadmap_signed, work
from .storage.postgres import roadmap_project_links as link_store

SCHEMA = "ameesh-portfolio/1"
DECISION_SCHEMA = "ameesh-project-decision/1"


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON field: {key}")
        obj[key] = value
    return obj


def parse_decision(text):
    try:
        doc = json.loads(text, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("decision exceeds JSON nesting limit") from exc
    if not isinstance(doc, dict) or doc.get("schema") != DECISION_SCHEMA:
        raise ValueError(f"expected schema {DECISION_SCHEMA}")
    required = {"schema", "operation", "decision_id", "revision", "expected_version", "data"}
    for key in ("operation", "decision_id", "revision"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            raise ValueError(f"{key} must be nonempty text")
    if type(doc.get("expected_version")) is not int or doc["expected_version"] < 0:
        raise ValueError("expected_version must be a nonnegative integer")
    if not isinstance(doc.get("data"), dict):
        raise ValueError("data must be an object")
    if "signed_decision" in doc and (type(doc["signed_decision"]) is not int or doc["signed_decision"] <= 0):
        raise ValueError("signed_decision must be a positive decision ID")
    if doc["operation"] in ("attach", "detach", "verify"):
        data_fields = set(doc["data"])
        if (not {"relation", "target_kind", "target_id"} <= data_fields
                or data_fields - {"relation", "target_kind", "target_id", "milestone"}):
            raise ValueError("attach/detach/verify need relation, target_kind and target_id")
        if "milestone" in data_fields and doc["operation"] != "attach":
            raise ValueError("only attach names a milestone")
        optional = ({"signed_decision", "approval"}
                    if doc["operation"] == "verify" else set())
        if doc["operation"] == "attach":
            optional.add("reason")
    else:
        required.add("source")
        optional = {"reason"}
        if doc["operation"] in ("accept-target", "revise-forecast"):
            optional.add("signed_decision")
        if doc["operation"] in lifecycle.DELEGATED_OPERATIONS:
            optional.add("approval")
    if missing := required - doc.keys():
        raise ValueError("missing fields: " + ", ".join(sorted(missing)))
    if unknown := doc.keys() - required - optional:
        raise ValueError("unknown fields: " + ", ".join(sorted(unknown)))
    if "approval" in doc and "signed_decision" in doc:
        raise ValueError("a decision takes an approval reference or a signed decision, not both")
    if "approval" in doc:
        if not isinstance(doc["approval"], dict) or set(doc["approval"]) != {"human", "at", "ref"}:
            raise ValueError("approval needs human, at and ref")
    return doc


def apply(db, project_id, doc, actor, binding_id=None):
    if doc["operation"] in ("attach", "detach", "verify"):
        return links.change_link(db, project_id, target_kind=doc["data"]["target_kind"],
                                 target_id=doc["data"]["target_id"], relation=doc["data"]["relation"],
                                 action=doc["operation"], actor=actor, expected_revision=doc["revision"],
                                 request_id=doc["decision_id"], expected_version=doc["expected_version"], binding_id=binding_id,
                                 signed_decision=doc.get("signed_decision"),
                                 approval=doc.get("approval"),
                                 milestone=doc["data"].get("milestone"),
                                 reason=doc.get("reason"))
    return lifecycle.apply(db, project_id, actor=actor, revision=doc["revision"],
                           expected_version=doc["expected_version"], decision_id=doc["decision_id"],
                           operation=doc["operation"], data=doc["data"], source=doc["source"],
                           reason=doc.get("reason"), signed_decision=doc.get("signed_decision"),
                           approval=doc.get("approval"), binding_id=binding_id)


def scope(tx, project_id, doc, actor):
    """The clause an owner-signed decision must name to approve this document (#9747)."""
    if doc["operation"] == "verify":
        if doc.get("approval") is not None:
            # #9898 : a delegated verification is authorized by the Project
            # card's approval reference, not by an owner signature; there is no
            # clause to name. The signed flow still asks for the clause before
            # the decision exists, so a verify document without either
            # authorization keeps its clause.
            raise ValueError("an approval reference has no signed decision clause")
        data = doc["data"]
        target = links._lot_id(data["target_id"]) if data["target_kind"] == "lot" else data["target_id"]
        lot_id, package_id = (target, None) if data["target_kind"] == "lot" else (None, target)
        targets = link_store.target(tx, data["target_kind"], target, lock=False)
        if not targets:
            raise ValueError("target unavailable")
        attached = link_store.attached_canons(tx, project_id, data["relation"], lot_id, package_id)
        canon = links.open_canon(targets[0]["canon"], attached)
        proposal = link_store.latest_state(tx, project_id, data["relation"], lot_id, package_id, canon)
        if not proposal or proposal["action"] != "attach" or proposal["verification"] != "proposed":
            raise ValueError("link is not awaiting verification")
        return roadmap_signed.link_scope(project_id, proposal)
    if doc["operation"] in ("accept-target", "revise-forecast"):
        decision = dict(operation=doc["operation"], actor=actor, revision=doc["revision"], data=doc["data"])
        return roadmap_signed.date_scope(project_id, doc["expected_version"] + 1, decision)
    raise ValueError("only verify, accept-target and revise-forecast take a signed decision")


def _summary(definition, status):
    milestones = {m["id"]: m for m in status["milestones"]}
    delivery = milestones.get(status["delivery_milestone"])
    return {
        "id": definition["id"], "title": definition["title"], "outcome": definition["outcome"],
        "responsible": definition["responsible"], "revision": definition["revision"],
        "first_milestone": definition.get("first_milestone"),
        "target": definition.get("target"),
        "execution_project": definition.get("execution_project"),
        "state": status["state"], "initial_delivery_target": delivery and delivery["initial_target"],
        "delivery_forecast": delivery and delivery["forecast"],
        "next_milestone": milestones.get(status["next_milestone"]), "last_verified": status["last_verified"],
    }


def read(tx, args):
    if args.command == "list":
        definitions = projects.list_definitions(tx, args.id)
        rows = [_summary(d, lifecycle.read(tx, d["id"])) for d in definitions]
        totals = links.portfolio_work(tx, [d["id"] for d in definitions])
        return {"schema": SCHEMA, "projects": rows,
                "counts": {key: len(totals[key]) for key in ("lots", "prerequisites")}}
    if args.command == "gantt":
        return roadmap_gantt.read(tx, args.id)
    if args.command == "affected":
        return {"schema": SCHEMA, "lot": args.lot, "projects": links.affected_projects(tx, args.lot)}
    definition = projects.get_definition(tx, args.project)
    if definition is None:
        raise ValueError("project unavailable")
    return {
        "schema": SCHEMA, "definition": definition,
        "definition_history": projects.definition_history(tx, args.project),
        "lifecycle": lifecycle.read(tx, args.project), "work": links.project_work(tx, args.project),
        "link_history": links.link_history(tx, args.project),
    }


def build_parser():
    parser = argparse.ArgumentParser(prog="ameesh portfolio", description="Roadmap project portfolio (JSON)")
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list", help="list active projects and distinct lot counts")
    listing.add_argument("--id", action="append", help="select a qualified project ID (repeatable)")
    gantt = sub.add_parser(
        "gantt", help="read a Gantt snapshot of active projects (ameesh-portfolio-gantt/1;"
        " each lot's estimate carries its source and the module's fallback group)")
    gantt.add_argument("--id", action="append", help="select a qualified project ID (repeatable)")
    detail = sub.add_parser("get", help="read a project and its history, including retired cards")
    detail.add_argument("project")
    affected = sub.add_parser("affected", help="list projects affected by a lot")
    affected.add_argument("lot", type=int)
    create = sub.add_parser("create", help="create a shared portfolio with an ordered selection")
    create.add_argument("name")
    create.add_argument("--id", action="append", default=[], help="project ID in initial display order")
    create.add_argument("--editor", action="append", default=[], help="additional editor (repeatable)")
    create.add_argument("--reader", action="append", default=[], help="read-only principal (repeatable)")
    create.add_argument("--delegate", action="append", default=[],
                        help="agent that may move with a human editor's approval (repeatable)")
    ordered = sub.add_parser("order", help="read a named portfolio and its order history")
    ordered.add_argument("name")
    move = sub.add_parser("move-before", help="move a member immediately before another member, "
                                              "or to the end with --to-end")
    move.add_argument("name")
    move.add_argument("project")
    move.add_argument("before", nargs="?", help="member to move before (omit with --to-end)")
    move.add_argument("--to-end", action="store_true", help="move the member to the end of the order")
    move.add_argument("--approval", metavar="-",
                      help="read a delegated move's approval {human, at, ref} as JSON from stdin")
    move.add_argument("--if-version", type=int, required=True, help="observed portfolio version")
    move.add_argument("--decision-id", required=True, help="stable ID for retrying this decision")
    acl = sub.add_parser("change", help="add delegates and append projects to a portfolio")
    acl.add_argument("name")
    acl.add_argument("--add-delegate", action="append", default=[], metavar="AGENT",
                     help="agent that may move with a human editor's approval (repeatable)")
    acl.add_argument("--add-project", action="append", default=[], metavar="ID",
                     help="project ID appended at the end of the order (repeatable)")
    acl.add_argument("--approval", metavar="-",
                     help="read a delegated change's approval {human, at, ref} as JSON from stdin")
    acl.add_argument("--if-version", type=int, required=True, help="observed portfolio version")
    acl.add_argument("--decision-id", required=True, help="stable ID for retrying this decision")
    change = sub.add_parser("apply", help="apply or replay one versioned decision")
    change.add_argument("project")
    change.add_argument("file", help="UTF-8 JSON file, or - for stdin")
    clause = sub.add_parser("scope", help="print the clause an owner-signed decision must name "
                                          "to verify a link or make a delegated date effective")
    clause.add_argument("project")
    clause.add_argument("file", help="UTF-8 JSON decision file, or - for stdin")
    clause.add_argument("--actor", help="human:<id> who will apply a delegated date")
    for command in (change, create, ordered, move, acl):
        command.add_argument("--actor", help="verified human:<id>, or use the bound agent identity")
    return parser


def run(db, cfg, args, doc=None):
    if args.command in ("list", "affected", "get", "gantt"):
        # Canon, milestones and epic membership share one read snapshot.
        with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            return read(tx, args)
    if args.command == "scope":
        if doc["operation"] != "verify" and not (args.actor or "").startswith("human:"):
            raise ValueError("a delegated date clause names its delegate: --actor human:<id>")
        with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
            return {"schema": SCHEMA, "project": args.project, "operation": doc["operation"],
                    "scope": scope(tx, args.project, doc, args.actor)}
    canon_id = args.project.partition("/")[0] if args.command == "apply" else None
    actor = identity.actor(cfg, db, args.actor, canon_id=canon_id)
    if args.command == "apply":
        binding_id = None
        if not actor.startswith("human:") and (
                doc["operation"] in ("attach", "detach", "verify")
                or doc["operation"] in lifecycle.DELEGATED_OPERATIONS):
            from . import session_bindings
            row = session_bindings.by_ancestry(cfg, db)
            if not row or row.get("agent") != actor:
                what = ("project link" if doc["operation"] in ("attach", "detach", "verify")
                        else "delegated project decision")
                raise ValueError("%s requires this agent's active L41 session binding" % what)
            binding_id = row["id"]
        return {"schema": SCHEMA, "project": args.project,
                "event": apply(db, args.project, doc, actor, binding_id=binding_id)}
    if args.command in ("move-before", "change"):
        binding_id = None
        if doc is not None:
            # #10190 : a delegated move or change (#10191) is made by the
            # agent of this bound session, never by a connection that merely
            # names it.
            from . import session_bindings
            row = None if actor.startswith("human:") else session_bindings.by_ancestry(cfg, db)
            if not row or row.get("agent") != actor:
                raise ValueError("a delegated portfolio %s requires this agent's active L41 session binding"
                                 % ("move" if args.command == "move-before" else "change"))
            binding_id = row["id"]
    if args.command == "change":
        event = ordering.change(db, args.name, expected_version=args.if_version,
                                decision_id=args.decision_id, actor=actor,
                                add_delegates=args.add_delegate, add_projects=args.add_project,
                                approval=doc, binding_id=binding_id)
        return {"schema": SCHEMA, "event": event}
    if args.command == "move-before":
        event = ordering.move_before(db, args.name, project=args.project, before=args.before,
                                     expected_version=args.if_version, decision_id=args.decision_id,
                                     actor=actor, approval=doc, binding_id=binding_id)
        return {"schema": SCHEMA, "event": event}
    if args.command == "create":
        portfolio = ordering.create(db, args.name, project_ids=args.id, readers=args.reader,
                                    editors=args.editor, actor=actor, delegates=args.delegate)
    else:
        portfolio = ordering.get(db, args.name, actor=actor)
    portfolio["projects"] = portfolio.pop("project_ids")
    return {"schema": SCHEMA, "portfolio": portfolio}


def parse_approval(text):
    try:
        doc = json.loads(text, object_pairs_hook=_unique)
    except RecursionError as exc:
        raise ValueError("approval exceeds JSON nesting limit") from exc
    if not isinstance(doc, dict) or set(doc) != {"human", "at", "ref"}:
        raise ValueError("approval needs human, at and ref")
    return doc


def main(argv=None):
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    # An optional BEFORE (#10190) is not matched after the options; callers
    # that put it there, as the required positional allowed, keep working.
    if (args.command == "move-before" and args.before is None and len(extra) == 1
            and not extra[0].startswith("-")):
        args.before, extra = extra[0], []
    if extra:
        parser.error("unrecognized arguments: " + " ".join(extra))
    if args.command == "move-before" and args.to_end == (args.before is not None):
        parser.error("move-before needs exactly one of BEFORE or --to-end")
    if args.command == "change" and not (args.add_delegate or args.add_project):
        parser.error("change needs --add-delegate or --add-project")
    if args.command in ("move-before", "change"):
        if args.approval not in (None, "-"):
            parser.error("--approval reads stdin: pass --approval -")
    try:
        if args.command in ("apply", "scope"):
            doc = parse_decision(roadmap._read_plan_text(args.file))
        elif args.command in ("move-before", "change") and args.approval:
            doc = parse_approval(roadmap._read_plan_text("-"))
        else:
            doc = None
        cfg = config.load()
        db = database.connect(cfg)
        try:
            database.require_schema(db)
            result = run(db, cfg, args, doc)
        finally:
            db.close()
    except ordering.Conflict as exc:
        print(json.dumps({"schema": SCHEMA, "error": "conflict", "message": str(exc)}), file=sys.stderr)
        return 3
    except (ValueError, work.WorkError, database.DbError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0
