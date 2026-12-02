# SPDX-License-Identifier: AGPL-3.0-only
"""Client interface to canon-defined roadmap projects (#9655)."""
from __future__ import annotations

import argparse
import json
import sys

from . import config, db as database, roadmap, roadmap_project_lifecycle as lifecycle
from . import roadmap_project_links as links, roadmap_projects as projects, work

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
    if doc["operation"] in ("attach", "detach"):
        if set(doc["data"]) != {"relation", "target_kind", "target_id"}:
            raise ValueError("attach/detach need relation, target_kind and target_id")
        optional = set()
    else:
        required.add("source")
        optional = {"reason"}
    if missing := required - doc.keys():
        raise ValueError("missing fields: " + ", ".join(sorted(missing)))
    if unknown := doc.keys() - required - optional:
        raise ValueError("unknown fields: " + ", ".join(sorted(unknown)))
    return doc


def apply(db, project_id, doc, actor):
    if doc["operation"] in ("attach", "detach"):
        return links.change_link(db, project_id, target_kind=doc["data"]["target_kind"],
                                 target_id=doc["data"]["target_id"], relation=doc["data"]["relation"],
                                 action=doc["operation"], actor=actor, expected_revision=doc["revision"],
                                 request_id=doc["decision_id"], expected_version=doc["expected_version"])
    return lifecycle.apply(db, project_id, actor=actor, revision=doc["revision"],
                           expected_version=doc["expected_version"], decision_id=doc["decision_id"],
                           operation=doc["operation"], data=doc["data"], source=doc["source"],
                           reason=doc.get("reason"))


def _summary(definition, status):
    milestones = {m["id"]: m for m in status["milestones"]}
    delivery = milestones.get(status["delivery_milestone"])
    return {
        "id": definition["id"], "title": definition["title"], "outcome": definition["outcome"],
        "responsible": definition["responsible"], "revision": definition["revision"],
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
    detail = sub.add_parser("get", help="read a project and its history, including retired cards")
    detail.add_argument("project")
    affected = sub.add_parser("affected", help="list projects affected by a lot")
    affected.add_argument("lot", type=int)
    change = sub.add_parser("apply", help="apply or replay one versioned decision")
    change.add_argument("project")
    change.add_argument("file", help="UTF-8 JSON file, or - for stdin")
    change.add_argument("--actor", help="human:<id> at a human terminal, otherwise the session identity")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        doc = parse_decision(roadmap._read_plan_text(args.file)) if args.command == "apply" else None
        cfg = config.load()
        db = database.connect(cfg)
        try:
            database.require_schema(db)
            if doc is None:
                # Canon, milestones and epic membership share one read snapshot.
                with db.transaction(isolation="REPEATABLE READ", read_only=True) as tx:
                    result = read(tx, args)
            else:
                actor = work.milestone_actor(cfg, db, args.actor, what="project decision")
                if actor == work.UNKNOWN_ACTOR:
                    raise ValueError("a project decision needs a bound identity or --actor human:<id>")
                result = {"schema": SCHEMA, "project": args.project, "event": apply(db, args.project, doc, actor)}
        finally:
            db.close()
    except (ValueError, work.WorkError, database.DbError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0
