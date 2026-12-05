# SPDX-License-Identifier: AGPL-3.0-only
"""#8193 : `ameesh work subject add|list|show|close|attach` (sujets de lots) ;
#8195 : `add --github owner/repo#N` et `project --repo` (épique GitHub) ;
#9836 : `major` (plancher majeur du sujet, au registre).

Gardées hors de `mesh_cli` (qui les branche), comme `plan_cli`. Le domaine
est `work_subjects`."""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import work_subjects

COMMANDS = ("subject",)


def add_parsers(work_sub, func) -> None:
    """Ajoute `subject` à `ameesh work`."""
    p_subject = work_sub.add_parser(
        "subject", help="#8193: subjects grouping lots of a project (add, list, show, "
                        "close, attach, project, major)")
    sub = p_subject.add_subparsers(dest="subject_command", required=True)
    p_add = sub.add_parser("add", help="create a subject (idempotent on the slug)")
    p_add.add_argument("slug", help="short slug, unique per project (e.g. pricing-v2)")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--app", default=None,
                       help="project; default: the creating agent's project")
    p_add.add_argument("--order", type=int, default=None, metavar="N",
                       help="#9790: rank of this phase in its project (0 first); replayed "
                            "on an existing subject, moves it to that rank")
    p_add.add_argument("--github", default=None, metavar="OWNER/REPO#N",
                       help="#8195: adopt this existing GitHub issue as the subject's epic "
                            "(it must be readable by the mesh's GitHub identity)")
    p_add.add_argument("--actor", default="")
    p_add.add_argument("--json", action="store_true")
    p_list = sub.add_parser("list", help="the subjects")
    p_list.add_argument("--open", action="store_true", help="open subjects only")
    p_list.add_argument("--app", default=None, help="only this project's subjects")
    p_list.add_argument("--json", action="store_true")
    p_show = sub.add_parser("show", help="a subject and its lots (state, assignee, next wake)")
    p_show.add_argument("slug")
    p_show.add_argument("--app", default=None)
    p_show.add_argument("--json", action="store_true")
    p_close = sub.add_parser("close", help="close a subject (its lots are untouched)")
    p_close.add_argument("slug")
    p_close.add_argument("--app", default=None)
    p_close.add_argument("--actor", default="")
    p_attach = sub.add_parser("attach", help="attach an existing lot to a subject of its "
                                             "project, or detach it with --none")
    p_attach.add_argument("id", type=int)
    p_attach.add_argument("slug", nargs="?", default=None)
    p_attach.add_argument("--none", action="store_true", help="detach the lot from its subject")
    p_attach.add_argument("--actor", default="")
    p_project = sub.add_parser("project", help="#8195: create the GitHub epic of a subject "
                                               "born without --github")
    p_project.add_argument("slug")
    p_project.add_argument("--repo", required=True, metavar="OWNER/REPO")
    p_project.add_argument("--app", default=None)
    p_major = sub.add_parser("major", help="#9836: the subject's major floor in the registry "
                                           "(its first lot opens N.0.0, on the owner's go)")
    p_major.add_argument("slug")
    p_major.add_argument("--major", type=int, default=None, metavar="N",
                         help="the major the subject's first released lot opens (N.0.0)")
    p_major.add_argument("--lot", type=int, default=None, metavar="L",
                         help="the lot the signed owner go is asked and read on")
    p_major.add_argument("--none", action="store_true",
                         help="a subject created before 0646 has no major floor: its "
                              "lots stop holding the cutoff")
    p_major.add_argument("--app", default=None)
    p_major.add_argument("--json", action="store_true")
    for parser in (p_add, p_list, p_show, p_close, p_attach, p_project, p_major):
        parser.set_defaults(func=func)


def _ts(value) -> str:
    if not value:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(float(value)))


def _subject_line(row: dict) -> str:
    return "%-5s %-20s %-12s %-7s %-16s %s" % (
        "—" if row.get("position") is None else row["position"],
        row["slug"][:20], (row.get("project") or "—")[:12], row["state"],
        _ts(row.get("created_ts")), row["title"])


def lot_line(row: dict) -> str:
    """Une ligne de lot d'un sujet : état, assigné, prochain réveil."""
    return "%-6s %-14s %-18s %-16s %s" % (
        "#%d" % int(row["id"]), row["state"], (row.get("assignee") or "—")[:18],
        _ts(row.get("wake_ts")), (row.get("title") or "")[:60])


LOT_HEADER = "%-6s %-14s %-18s %-16s %s" % ("ID", "STATE", "ASSIGNEE", "NEXT WAKE", "TITLE")


def _lot_view(row: dict) -> dict:
    return {key: row.get(key) for key in
            ("id", "title", "type", "state", "assignee", "app", "wake_ts",
             "subject_id", "package_id")}


def _github_context(cfg, db):
    """#8195 : le client `gh` (identité GitHub du mesh) et la garde de publication."""
    from . import plan_github, subject_github
    from .work import WorkError
    try:
        # garde fermée : réglages `github` invalides → refus, rien n'est publié
        return subject_github.Context(cfg, db, plan_github.Gh())
    except plan_github.GithubError as exc:
        raise WorkError("GitHub epic: %s; nothing published" % exc) from exc


def run(cfg, db, args: argparse.Namespace) -> int:
    command = args.subject_command
    if command == "add":
        from . import work_projects
        project = work_projects.creation_project(cfg, db, args.actor, args.app)
        ctx = None
        if args.github:
            # #8195 : ticket illisible, fermé ou déjà adopté refusé AVANT la création
            from . import subject_github
            work_subjects.check_slug(args.slug)
            ctx = _github_context(cfg, db)
            known = work_subjects.find(db, args.slug, project=project)
            subject_github.check_adoptable(
                db, ctx.gh, args.github, subject=known)
        subject, created = work_subjects.add(db, args.slug, args.title, project=project,
                                             actor=args.actor, order=args.order)
        if ctx is not None:
            subject = subject_github.adopt(db, ctx, subject, args.github)
        if args.json:
            print(json.dumps({"created": created, "subject": subject},
                             ensure_ascii=False, indent=2, default=str))
        elif created:
            print("subject %s created in %s: %s" % (subject["slug"], subject["project"],
                                                   subject["title"]))
        else:
            print("subject %s already exists in %s (%s): %s"
                  % (subject["slug"], subject["project"], subject["state"], subject["title"]))
        if ctx is not None and not args.json:
            print("epic: %s (lot list kept in its body)" % subject["github_ref"])
        return 0
    if command == "project":
        from . import subject_github
        subject = work_subjects.get(db, args.slug, project=args.app)
        subject = subject_github.create_epic(db, _github_context(cfg, db), subject, args.repo)
        print("subject %s (%s): epic %s created" % (subject["slug"], subject["project"],
                                                   subject["github_ref"]))
        return 0
    if command == "list":
        rows = work_subjects.list_subjects(db, project=args.app, open_only=args.open)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
            return 0
        if not rows:
            print("no subjects")
            return 0
        print("%-5s %-20s %-12s %-7s %-16s %s" % ("ORDER", "SLUG", "PROJECT", "STATE",
                                                 "CREATED", "TITLE"))
        for row in rows:
            print(_subject_line(row))
        return 0
    if command == "show":
        subject = work_subjects.get(db, args.slug, project=args.app)
        _, lots = work_subjects.lots(db, subject["slug"], project=subject["project"])
        if args.json:
            print(json.dumps({"subject": subject, "lots": [_lot_view(r) for r in lots]},
                             ensure_ascii=False, indent=2, default=str))
            return 0
        print("subject  : %s (%s) — %s" % (subject["slug"], subject["project"], subject["title"]))
        if subject.get("position") is not None:
            print("order    : %s" % subject["position"])
        if subject.get("github_ref"):
            print("epic     : %s" % subject["github_ref"])
        if subject.get("major") is not None:
            print("major    : %s.0.0 (owner go on lot #%s)" % (subject["major"],
                                                            subject["major_lot"]))
        print("state    : %s   author: %s   created: %s%s" % (
            subject["state"], subject.get("author") or "—", _ts(subject.get("created_ts")),
            "   closed: %s by %s" % (_ts(subject.get("closed_ts")), subject.get("closed_by") or "—")
            if subject["state"] == "closed" else ""))
        if not lots:
            print("no lots")
            return 0
        print(LOT_HEADER)
        for row in lots:
            print(lot_line(row))
        return 0
    if command == "major":
        if args.none == (args.major is not None or args.lot is not None):
            raise work_subjects.WorkError("subject major: either --major N --lot L, or --none")
        if args.none:
            subject = work_subjects.settle_no_major(db, args.slug, project=args.app)
        else:
            if args.major is None or args.lot is None:
                raise work_subjects.WorkError("subject major: --major N and --lot L together")
            subject = work_subjects.set_major(db, args.slug, args.major, args.lot,
                                              project=args.app)
        if args.json:
            print(json.dumps(subject, ensure_ascii=False, indent=2, default=str))
        elif args.none:
            print("subject %s (%s): no major floor" % (subject["slug"], subject["project"]))
        else:
            print("subject %s (%s): its first released lot opens %s.0.0, owner go on lot #%s"
                  % (subject["slug"], subject["project"], subject["major"],
                     subject["major_lot"]))
        return 0
    if command == "close":
        subject = work_subjects.close(db, args.slug, project=args.app, actor=args.actor)
        print("subject %s (%s) closed" % (subject["slug"], subject["project"]))
        return 0
    # attach
    if args.none == bool(args.slug):
        print("error: a subject slug OR --none", file=sys.stderr)
        return 2
    row = work_subjects.attach(db, args.id, None if args.none else args.slug, actor=args.actor)
    print("lot #%d %s" % (row["id"], "attached to subject %s" % args.slug
                          if args.slug else "detached from its subject"))
    return 0
