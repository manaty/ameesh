# SPDX-License-Identifier: AGPL-3.0-only
"""Sous-commandes `ameesh work` du plan de travail (lot L29).

  ameesh work link <id> <fiche>|--none
  ameesh work close <id> --abandoned | --superseded-by <id>
                          | --delivered --sha <reviewed head> | --done [--note …]  (#988, #1280)
  ameesh work reopen <id> --note <why> [--actor <actor>] [--json]
                          (#10177 : annule la fermeture et ses jalons closed/delivered ;
                           le lot revient en intake)
  ameesh work sync-merges --git-dir D [--target T] [--repo R] [--dry-run] [--json]
                          (cible : celle du lot, sinon `ameesh.target` du dépôt,
                           sinon sa branche par défaut, puis les refs
                           d'intégration develop/main/master/release/*)
  ameesh work sync-branches [--host H | --all-hosts] [--dry-run] [--json]  (L118 : branche
                            ou commit de fusion qui désigne le lot)
  ameesh work sync-packets --git-dir D [--target T] [--dry-run] [--json]
                          (unités des manifestes `reviews/**paquet**.md` de la
                           cible : le gel de chaque unité, #2426)
  ameesh work sync-github --repo R [--limit N] [--dry-run] [--json]
  ameesh work project-github --repo R [--dry-run] [--canon-url URL] [--json]
  ameesh work project-github --app P [--repo R] [--dry-run] [--json]   (L126)
  ameesh work plan <id|fiche> [--start J] [--end J] [--delivery J] [--source S]  (L96)
                  [--estimate 90m] [--estimate-source S]                (L157, une tâche)
  ameesh work plan <id> --estimate-clear --source S  (#9899 : effacer l'estimation
                  en vigueur d'une source exacte, jamais une estimation humaine)
  ameesh work estimates [--app P] [--json]   (L157 : écarts réel/estimé, pour l'auditeur)
  ameesh work estimate <lot> [--assignee X] [--explain] [--json]   (#9773 :
                  effort, délai et coût en p50/p80 depuis le moteur #9771)
  ameesh work packet record <porteur> [--repo R] [--base SHA] [--head REF]
                             [--expect-pushed SHA] [--dry-run]
  ameesh work packet show <lot|porteur> [--json]   (#2443 : paquet d'une unité)
  ameesh work packet hold <porteur> [--project P] [--owner O] [--ttl S] [--json]
                             (#6563 : tenir le bail de composition du porteur)
  ameesh work packet check <porteur> [--project P] [--owner O] [--epoch N] [--json]
                             (#6563 : preuve fraîche bornée de ce bail)

Gardées hors de `mesh_cli` (qui les branche) pour que leurs évolutions n'y
touchent pas. Voir `plan_github` pour les règles de GitHub (vue, jamais
source ; lecture seule pour `sync-github`).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time

from . import estimates, packet_close, packet_composition, plan_git, plan_github, work
from .canon import GitError
from .deprecated import DeprecatedAlias

COMMANDS = ("link", "close", "reopen", "sync-merges", "sync-branches", "sync-packets",
            "sync-github", "project-github",
            "plan", "estimate", "estimates", "schedule", "measure", "packet")


def add_parsers(work_sub, func) -> None:
    """Ajoute les sous-commandes du plan à `ameesh work`."""
    p_link = work_sub.add_parser("link", help="link a work item to a WorkPackage (L29)")
    p_link.add_argument("id", type=int)
    p_link.add_argument("package", nargs="?", default=None, help="package id")
    p_link.add_argument("--none", action="store_true", help="detach the work item from the plan")
    p_link.add_argument("--actor", default="")
    p_link.set_defaults(func=func)

    p_packet = work_sub.add_parser(
        "packet", help="#2443: record the composition of a package (a lot on an "
                       "integration/** branch), or show a lot's recorded package")
    packet_sub = p_packet.add_subparsers(dest="packet_command", required=True)
    p_prec = packet_sub.add_parser(
        "record", help="read the composition commits (`ameesh-work:` trailers) and link "
                       "each unit to the carrier lot; --composition-owner also records an exact "
                       "snapshot of the composition and its manifest rendering")
    p_prec.add_argument("id", type=int, metavar="CARRIER", help="package carrier lot")
    p_prec.add_argument("--repo", default=None,
                        help="local clone of the carrier's repository (default: this "
                             "worktree; its origin must be the lot's repository)")
    p_prec.add_argument("--base", default=None,
                        help="first commit outside the composition (default: merge-base of "
                             "HEAD and the carrier's target)")
    p_prec.add_argument("--head", default="HEAD", help="composed head (default: HEAD)")
    p_prec.add_argument("--branch", default=None,
                        help="package branch (default: the carrier's branch)")
    p_prec.add_argument("--target", default=None,
                        help="target branch (default: the carrier's, then the repository's)")
    p_prec.add_argument("--expect-pushed", default=None, metavar="SHA",
                        help="#4501: the pushed head this composition replaces; a head "
                             "other than the carrier's frozen one is refused without it")
    p_prec.add_argument("--composition-file", default=None, metavar="FILE",
                        help="transient composition rendering for the exact-head snapshot; "
                             "requires a composer lease; never committed")
    p_prec.add_argument("--composition-owner", default="")
    p_prec.add_argument("--composition-epoch", type=int, default=0)
    p_prec.add_argument("--dry-run", action="store_true",
                        help="read and print the composition without writing")
    p_prec.add_argument("--actor", default="")
    p_prec.add_argument("--json", action="store_true")
    p_prec.set_defaults(func=func)
    p_pshow = packet_sub.add_parser(
        "show", help="show the recorded packages of a lot, or the units of a carrier")
    p_pshow.add_argument("id", type=int)
    p_pshow.add_argument("--json", action="store_true")
    p_pshow.set_defaults(func=func)
    p_phold = packet_sub.add_parser(
        "hold", help="#6563: hold a carrier's composition lease while composing "
                     "it, renewing it until stdin closes or SIGTERM")
    p_phold.add_argument("id", type=int, metavar="CARRIER")
    p_phold.add_argument("--project", default="",
                         help="project of the lease (default: the carrier's app)")
    p_phold.add_argument("--owner", default="",
                         help="lease owner token (default: a fresh packet-hold token)")
    p_phold.add_argument("--ttl", type=float,
                         default=packet_composition.TTL_S,
                         help="lease TTL in seconds, renewed every third "
                              "(default: %(default)s)")
    p_phold.add_argument("--json", action="store_true",
                         help="print the lease as one JSON object")
    p_phold.set_defaults(func=func)
    p_pcheck = packet_sub.add_parser(
        "check", help="#6563: prove a carrier's composition lease is still "
                      "held by this owner and epoch (fresh, read-only)")
    p_pcheck.add_argument("id", type=int, metavar="CARRIER")
    p_pcheck.add_argument("--project", default="",
                          help="project of the lease (default: the carrier's app)")
    p_pcheck.add_argument("--owner", default="",
                          help="required lease owner token")
    p_pcheck.add_argument("--epoch", type=int, default=None,
                          help="required lease epoch")
    p_pcheck.add_argument("--json", action="store_true",
                          help="print the proof as one JSON object")
    p_pcheck.set_defaults(func=func)

    p_close = work_sub.add_parser(
        "close", help="close an abandoned, superseded, delivered-outside-target or done work "
                      "item (closed milestone, L29; delivered: #988; done: #1280)")
    p_close.add_argument("id", type=int)
    how = p_close.add_mutually_exclusive_group(required=True)
    how.add_argument("--abandoned", action="store_true", help="the work item will not be done")
    how.add_argument("--superseded-by", type=int, default=None, metavar="ID",
                     help="the work item is superseded by this one")
    how.add_argument("--delivered", action="store_true",
                     help="delivered outside the target (report, note): the reviewed head "
                          "stays on its branch, without a merge; counts as delivered in "
                          "estimates (#988)")
    p_close.add_argument("--sha", default="",
                         help="the reviewed head of --delivered (7 to 64 hex characters)")
    how.add_argument("--done", action="store_true",
                     help="delivered without a merge (a review, an analysis); refused "
                          "when the work item carries a branch, and for a review whose "
                          "parent has no verdict milestone")
    p_close.add_argument("--force", default="", metavar="REASON",
                         help="force abandonment of a preflight lot, recording the reason")
    p_close.add_argument("--note", default="")
    p_close.add_argument("--actor", default="")
    p_close.set_defaults(func=func)

    p_reopen = work_sub.add_parser(
        "reopen", help="reopen a closed work item: closed → intake, journaled, the closed "
                       "and delivered milestones are annulled (#10177)")
    p_reopen.add_argument("id", type=int)
    p_reopen.add_argument("--note", required=True, metavar="WHY",
                          help="why the closure is undone; the reason is written on the "
                               "`reopened` milestone and in the journal")
    p_reopen.add_argument("--actor", default="",
                          help="who reopens (a human: `human:<id>`); a bound agent session "
                               "acts in its own name")
    p_reopen.add_argument("--json", action="store_true",
                          help="print the ameesh.work.reopen/1 object")
    p_reopen.set_defaults(func=func)

    p_merges = work_sub.add_parser(
        "sync-merges", help="close the work items whose frozen content is merged (git, L29)")
    p_merges.add_argument("--git-dir", default=".", help="local clone (read-only)")
    p_merges.add_argument("--target", default=None,
                          help="target branch, alone authoritative (default: the lot's, "
                               "else the repository's `git config ameesh.target`, else its "
                               "default branch, then the integration refs "
                               "develop/main/master/release/*; no fetch)")
    p_merges.add_argument("--repo", default=None,
                          help="owner/repo: failing proof by content, the linked PR")
    p_merges.add_argument("--dry-run", action="store_true", help="report without closing")
    p_merges.add_argument("--id", type=int, action="append", default=None,
                          help="examine only this work item (repeatable; #5891)")
    p_merges.add_argument("--json", action="store_true")
    p_merges.set_defaults(func=func)

    p_branches = work_sub.add_parser(
        "sync-branches", help="close the work items whose merge into their target is observed, "
                              "with or without a PR: work item branch, or merge commit "
                              "carrying \"ameesh-work: <id>\" (or #<id> if git config "
                              "ameesh.lotRef hash); L118; also done by the runner")
    p_branches.add_argument("--host", default=None,
                            help="host whose assignees are examined (default: this host)")
    p_branches.add_argument("--all-hosts", action="store_true",
                            help="all assignees (their directories must be here)")
    p_branches.add_argument("--dry-run", action="store_true", help="report without closing")
    p_branches.add_argument("--actor", default="")
    p_branches.add_argument("--json", action="store_true")
    p_branches.set_defaults(func=func)

    p_packages = work_sub.add_parser(
        "sync-packets", help="close the unit work items of merged packages from their "
                              "git manifest (reviews/**paquet**.md, #2426)")
    p_packages.add_argument("--git-dir", default=".", help="local clone (read-only)")
    p_packages.add_argument("--target", default=None,
                            help="target branch carrying the merged manifests (default: "
                                 "`git config ameesh.target`, else the default branch)")
    p_packages.add_argument("--dry-run", action="store_true", help="report without closing")
    p_packages.add_argument("--actor", default="")
    p_packages.add_argument("--json", action="store_true")
    p_packages.set_defaults(func=func)

    p_sync = work_sub.add_parser(
        "sync-github", help="close the work items whose PR is merged (GitHub read-only)")
    p_sync.add_argument("--repo", required=True, help="owner/repo")
    p_sync.add_argument("--limit", type=int, default=200, help="merged PRs read (default 200)")
    p_sync.add_argument("--dry-run", action="store_true", help="report without closing")
    p_sync.add_argument("--json", action="store_true")
    p_sync.set_defaults(func=func)

    p_plan = work_sub.add_parser(
        "plan", help="planned dates of a task or a WorkPackage (L96)")
    p_plan.add_argument("target", nargs="?", help="task number, or package id")
    p_plan.add_argument("--project", action="append", metavar="PROJECT",
                        help="read the project dispatch plan and waiting reasons; #10057: "
                             "repeat it to read up to %d projects in one invocation "
                             "(schema ameesh-project-plans/1, one entry per project; "
                             "#10178: an unknown project is read like a single read, "
                             "empty plan with known: false; an unreadable project is "
                             "an error entry and the exit code is 1)" % MAX_PLAN_PROJECTS)
    p_plan.add_argument("--executor", metavar="NAME",
                        help="#6043: with --project, the lots reserved to this external "
                             "executor count as ready for it (every project read)")
    p_plan.add_argument("--capacity-plan", metavar="JSON", help="forecast a capacity/graph snapshot: p50/p80, human calendars, budget, milestones (#4201, #9791)")
    p_plan.add_argument("--previous-plan", metavar="JSON", help="previous capacity forecast; report moved lots")
    p_plan.add_argument("--start", dest="debut", default=None,
                        help="planned start: YYYY-MM-DD, tomorrow, monday...; - clears")
    p_plan.add_argument("--debut", dest="debut", action=DeprecatedAlias, canonical="--start",
                        default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p_plan.add_argument("--end", dest="fin", default=None, help="planned end")
    p_plan.add_argument("--fin", dest="fin", action=DeprecatedAlias, canonical="--end",
                        default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p_plan.add_argument("--delivery", dest="livraison",
                        default=None, help="planned delivery or deployment")
    p_plan.add_argument("--livraison", dest="livraison", action=DeprecatedAlias,
                        canonical="--delivery", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    p_plan.add_argument("--deploiement", dest="livraison", action=DeprecatedAlias,
                        canonical="--delivery", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    p_plan.add_argument("--source", default=None,
                        help="where the date comes from (conversation, decision, message...); "
                             "also that of the estimate, failing --estimate-source; for "
                             "--estimate-clear, the exact estimate source to match")
    p_plan.add_argument("--estimate", default=None, metavar="DURATION",
                        help="estimated duration of a task: 90m, 2h, 1h30, 1,5h, 2d (L157)")
    p_plan.add_argument("--estimate-clear", action="store_true",
                        help="#9899: clear the estimate in force when its source is exactly "
                             "the one given by --source; never a human estimate (empty author "
                             "or human:*), never the module's; the clear is journaled")
    p_plan.add_argument("--estimate-source", default=None, metavar="SOURCE",
                        help="where the estimate comes from (design, history...)")
    p_plan.add_argument("--actor", default="")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=func)

    p_est_one = work_sub.add_parser(
        "estimate", help="#9773: effort, delay and cost of a work item at p50/p80 "
                         "(read-only; text or --json, schema ameesh-estimate/1)")
    p_est_one.add_argument("id", type=int, metavar="LOT",
                           help="work item to estimate")
    p_est_one.add_argument("--assignee", default=None, metavar="NAME",
                           help="estimate for this executor instead of the lot's "
                                "assignee: an agent name, human:<id>, or a Member "
                                "of the canon")
    p_est_one.add_argument("--explain", action="store_true",
                           help="show the target, each group and its effectif, the "
                                "fallback path and (when available) similar lots")
    p_est_one.add_argument("--json", action="store_true",
                           help="schema ameesh-estimate/1")
    p_est_one.set_defaults(func=func)

    p_est = work_sub.add_parser(
        "estimates", help="actual/estimated gaps of delivered work items, by work item type and by "
                          "estimate author (median, p80); L157, for the auditor")
    p_est.add_argument("--app", default=None, metavar="PROJECT", help="one project only")
    p_est.add_argument("--json", action="store_true", help="schema ameesh-estimates/1")
    p_est.add_argument("--publish", action="store_true",
                       help="auditor pass (L157b): computes and publishes the duration "
                            "reference table of this mesh (schema ameesh-estimate-reference/2: "
                            "the v1 groups plus effort, delay and cost p50/p80 by type and "
                            "by executor profile, #9774), which work add and work show read; "
                            "clears estimate_bias; the auditor (or a human) only, and a table "
                            "identical to the one in force is not republished (#3501, #3502); "
                            "carries the bias report (engine.replay, #9776)")
    p_est.add_argument("--bias", action="store_true",
                       help="bias report of the estimation engine (#9776): the lots delivered "
                            "in the last 30 days replayed blind (engine fed only with the lots "
                            "delivered before each one), p80 coverage and median error against "
                            "the hand estimates; schema ameesh-estimate-replay/1 with --json")
    p_est.add_argument("--actor", default="", help="who publishes (--publish)")
    p_est.add_argument("--mesh", default=None, metavar="NAME",
                       help="name of the publishing mesh, written in the table "
                            "(--publish)")
    p_est.set_defaults(func=func)

    p_sched = work_sub.add_parser(
        "schedule", help="planned dates of the open assigned work items at the p80 of the "
                         "reference table, queues ordered at the median (L157c); shows, "
                         "--apply writes")
    p_sched.add_argument("--assignee", default=None, help="one agent's queue only")
    p_sched.add_argument("--apply", action="store_true",
                         help="write the dates (work items without dates, or dated by the schedule)")
    p_sched.add_argument("--force", action="store_true",
                         help="with --apply: also overwrite dates set by a person")
    p_sched.add_argument("--pin", nargs="*", type=int, default=None, metavar="ID",
                         help="#740: without ids, the work items whose dates carry the "
                              "schedule's source (a date set by hand before #704 does too) "
                              "and who dated them; with ids, keep those dates from the "
                              "schedule (a human, an orchestrator or a design agent)")
    p_sched.add_argument("--actor", default="")
    p_sched.add_argument("--json", action="store_true", help="schema ameesh-schedule/1")
    p_sched.set_defaults(func=func)

    p_meas = work_sub.add_parser(
        "measure", help="actual time of delivered work items by phase (agent, CI, review, human) "
                        "and size of the merged diff (L157c); the runner does it after each "
                        "branch sweep")
    p_meas.add_argument("ids", nargs="*", type=int,
                        help="these work items (measured again); default: those not measured yet")
    p_meas.add_argument("--repo", action="append", default=None, metavar="DIR",
                        help="repository holding the merge commits (repeatable; default: the "
                             "current one)")
    p_meas.add_argument("--no-ci", action="store_true",
                        help="do not read the CI runs (gh): CI time stays unknown")
    p_meas.add_argument("--json", action="store_true")
    p_meas.set_defaults(func=func)

    p_proj = work_sub.add_parser(
        "project-github", help="one GitHub issue per work item of a project (--app, L126), or "
                               "the plan as issues (--repo alone); a view, never a source")
    p_proj.add_argument("--app", default=None, metavar="PROJECT",
                        help="project whose work items each get an issue; "
                             "repository read from github.projects (host configuration)")
    p_proj.add_argument("--repo", default=None,
                        help="owner/repo: the plan's repository; with --app, overrides the "
                             "configured repository")
    p_proj.add_argument("--dry-run", action="store_true",
                        help="read GitHub and show without writing anything")
    p_proj.add_argument("--canon-url", default=None,
                        help="plan: base of the links to the packages (e.g. https://.../blob/{commit})")
    p_proj.add_argument("--json", action="store_true")
    p_proj.set_defaults(func=func)


def run(db, args: argparse.Namespace, cfg=None) -> int:
    """Exécute une sous-commande du plan sur la connexion `db` ouverte."""
    command = args.work_command
    if command == "plan":
        return _plan(db, args, cfg)
    if command == "estimate":
        from . import work_estimate
        body, item, assignee, restricted = work_estimate.estimate(
            db, args.id, assignee=args.assignee, cfg=cfg)
        if args.json:
            print(json.dumps(body, ensure_ascii=False, indent=2))
        else:
            print(work_estimate.format_estimate(body, item, assignee=assignee,
                                                explain=args.explain,
                                                restricted=restricted))
        return 0
    if command == "estimates":
        from . import estimates
        if args.publish:
            if args.app:
                print("error: --publish covers all projects (without --app)",
                      file=sys.stderr)
                return 2
            if args.bias:
                print("error: --bias is a reading; the published table already carries "
                      "it (engine.replay)", file=sys.stderr)
                return 2
            row = estimates.publish(db, actor=args.actor, mesh_name=args.mesh,
                                    fence=getattr(args, "publish_fence", None))
            if args.json:
                print(json.dumps(row, ensure_ascii=False, indent=2))
            else:
                print(estimates.format_published(row))
            return 0
        if args.bias:
            from . import estimate_replay
            if args.app:
                print("error: --bias covers the whole mesh (without --app)",
                      file=sys.stderr)
                return 2
            report = estimate_replay.report(db, now=time.time())
            print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
                  else estimate_replay.format_report(report))
            return 0
        report = estimates.report(db, app=args.app)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(estimates.format_report(report))
        return 0
    if command == "schedule" and args.pin is not None:
        return _pin(db, args)
    if command == "schedule":
        from . import lot_schedule
        sched = lot_schedule.build(db, assignee=args.assignee,
                                   force=bool(args.apply and args.force))
        written = (lot_schedule.apply(db, sched, force=args.force, actor=args.actor)
                   if args.apply else None)
        if args.json:
            print(json.dumps(dict(sched, written=[e["id"] for e in written or ()]),
                             ensure_ascii=False, indent=2))
        else:
            print(lot_schedule.format_schedule(sched, written))
        return 0
    if command == "measure":
        from . import lot_measures
        repos = [os.path.abspath(os.path.expanduser(r)) for r in args.repo or [os.getcwd()]]
        rows = lot_measures.measure(db, args.ids or None, repos=repos,
                                    ci=None if args.no_ci else lot_measures.gh_ci_runs)
        if args.json:
            print(json.dumps([lot_measures.view(r) | {"id": int(r["work_item_id"])}
                              for r in rows], ensure_ascii=False, indent=2))
        else:
            print(lot_measures.format_measures(rows))
        return 0
    if command == "packet":
        from . import packet_link
        if args.packet_command == "record":
            return _packet_record(db, args, packet_link)
        if args.packet_command == "hold":
            return _packet_hold(db, args)
        if args.packet_command == "check":
            return _packet_check(db, args)
        return _packet_show(db, args, packet_link)
    if command == "link":
        if args.none == bool(args.package):
            print("error: a package OR --none", file=sys.stderr)
            return 2
        row = work.link(db, args.id, None if args.none else args.package, actor=args.actor)
        print("work item #%d %s" % (row["id"], "linked to %s" % row["package_id"]
                                     if row.get("package_id") else "detached from the plan"))
        return 0
    if command == "close":
        row = work.close(db, args.id, abandoned=args.abandoned,
                         superseded_by=args.superseded_by, delivered=args.delivered,
                         done=args.done, sha=args.sha, note=args.note, actor=args.actor,
                         force=args.force)
        print("work item #%d closed: %s" % (row["id"], work.close_label(row)))
        return 0
    if command == "reopen":
        result = work.reopen(db, args.id, note=args.note, actor=args.actor, cfg=cfg)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return 0
        lot = result["lot"]
        if not result["reopened"]:
            print("work item #%d is %s: not reopened" % (lot["id"], lot["state"]))
            return 0
        print("work item #%d reopened (closed → intake)" % lot["id"])
        previous = result["previous"]
        if previous.get("close_reason") or previous.get("closed_by"):
            closed_at = previous.get("closed_at")
            print("previous closure: %s by %s%s" % (
                work.close_how(previous.get("close_reason")),
                previous.get("closed_by") or "an unknown actor",
                " at %s" % time.strftime("%Y-%m-%d %H:%M:%SZ",
                                         time.gmtime(float(closed_at)))
                if closed_at is not None else ""))
        return 0
    if command == "sync-merges":
        return _sync_merges(db, args)
    if command == "sync-branches":
        return _sync_branches(db, args)
    if command == "sync-packets":
        return _sync_packages(db, args)
    try:
        return _github(db, args)
    except plan_github.GithubError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


def _pin(db, args: argparse.Namespace) -> int:
    """#740: `work schedule --pin [ID ...]`, dry run without ids."""
    from . import lot_schedule

    if args.apply or args.force:
        print("error: --pin goes without --apply and --force", file=sys.stderr)
        return 2
    if not args.pin:
        rows = lot_schedule.pin_candidates(lot_schedule.build(db, assignee=args.assignee))
        if args.json:
            print(json.dumps({"candidates": rows}, ensure_ascii=False, indent=2))
            return 0
        print("dated with the schedule's source (dry run; --pin <id> keeps a date set by hand):")
        for r in rows:
            print("  #%-5d %-14s %s → %s  by %s%s  %s" % (
                r["id"], r["assignee"], r["planned_start"] or "—", r["planned_end"] or "—",
                r["planned_by"] or "?", "  (next --apply moves it)" if r["moves"] else "",
                r["title"][:50]))
        if not rows:
            print("  none")
        return 0
    rows = lot_schedule.pin(db, args.pin, actor=args.actor)
    if args.json:
        print(json.dumps({"pinned": rows}, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            print("#%d: %s%s" % (r["id"], r["status"],
                                  " (%s)" % (r.get("source") or r.get("reason"))
                                  if r.get("source") or r.get("reason") else ""))
    return 0


#: #10057 : borne des projets lus en une invocation de `work plan --project`.
MAX_PLAN_PROJECTS = 64
PLANS_SCHEMA = "ameesh-project-plans/1"


def _project_plan(db, project: str, executor=None) -> dict:
    """Le plan d'un projet (`ameesh-project-plan/1`) et sa prévision de
    capacité enregistrée ; le même pour une ou plusieurs lectures (#10057)."""
    from . import capacity_replan, project_plan
    out = project_plan.report(db, project, executor=executor)
    saved = capacity_replan.latest(db, project)
    if saved:
        out["capacity_forecast"] = saved["forecast"]
    return out


def _print_project_plan(project: str, out: dict) -> None:
    print("%s: %s" % (project, out["phase"]))
    forecast = out.get("capacity_forecast")
    if forecast:
        print("capacity forecast: p50 %s · p80 %s" % (
            forecast.get("end"), forecast.get("p80_end") or forecast.get("end")))
        for milestone in forecast.get("milestones", []):
            p50 = (milestone.get("p50") or {}).get("date") or "—"
            p80 = (milestone.get("p80") or {}).get("date") or "—"
            print("  milestone %s: p50 %s · p80 %s%s" % (
                milestone.get("id"), p50, p80,
                " (reference table missing)" if forecast.get("reference", {}).get("published") is False else ""))
    projected = {r["id"]: r for r in forecast["lots"]} if forecast else {}
    for row in out["lots"]:
        dates = " · ".join("%s %s" % (label, row[key]) for label, key in
            (("start", "planned_start"), ("end", "planned_end"),
             ("delivery", "planned_delivery")) if row.get(key))
        reserved = (" (chained sub-lot reserved to %s)" % row["reserved_to"]
                    if row.get("reserved_to") else "")
        print("#%s %s: %s%s%s" % (row["id"], row["title"],
              "ready" if row["ready"] else "; ".join(row["waiting"]), reserved,
              " · " + dates if dates else ""))
        if row["id"] in projected:
            eta = projected[row["id"]]
            print("  capacity: %s → %s" % (eta["start"], eta["end"]))


def _project_plans(db, names, executor, as_json: bool, cfg=None) -> int:
    """#10057 : plusieurs projets en une invocation, une connexion. Chaque
    projet lu porte le payload mono-projet ; un projet illisible est une
    entrée d'erreur et le code de sortie vaut 1. #10178 : un projet inconnu
    rend, comme la lecture simple, son plan vide (`known: false`), pour que
    son premier lot puisse être créé. Doublons : première occurrence gardée, ordre de la ligne de commande."""
    from . import work_projects
    projects = list(dict.fromkeys(str(name).strip() for name in names))
    if len(projects) > MAX_PLAN_PROJECTS:
        raise work.WorkError("work plan reads at most %d projects per invocation (%d given)"
                             % (MAX_PLAN_PROJECTS, len(projects)))
    known = work_projects.known_projects(cfg if cfg is not None else getattr(db, "cfg", None),
                                         db)
    entries = []
    for project in projects:
        if not project:
            error = {"code": "invalid-project", "message": "empty project name"}
        else:
            try:
                entries.append({"project": project, "ok": True,
                                "known": project in known,
                                "plan": _project_plan(db, project, executor)})
                continue
            except Exception as exc:  # un projet illisible n'arrête pas les autres
                error = {"code": "read-error", "message": "%s: %s" % (type(exc).__name__, exc)}
        entries.append({"project": project, "ok": False, "error": error})
    failed = [e["project"] for e in entries if not e["ok"]]
    if as_json:
        print(json.dumps({"schema": PLANS_SCHEMA, "executor": executor,
                          "projects": entries, "failed": failed},
                         ensure_ascii=False, indent=2, default=str))
    else:
        for entry in entries:
            if entry["ok"]:
                _print_project_plan(entry["project"], entry["plan"])
            else:
                print("%s: error %s: %s" % (entry["project"], entry["error"]["code"],
                                            entry["error"]["message"]))
    return 1 if failed else 0


def _plan(db, args: argparse.Namespace, cfg=None) -> int:
    """L96 : dates prévues d'une tâche ou d'une fiche WorkPackage ; L157 :
    durée estimée d'une tâche (`--estimate`) ; #9899 : effacer l'estimation
    en vigueur d'une tâche quand sa source correspond (`--estimate-clear`)."""
    from . import estimates, roadmap

    capacity_path = getattr(args, "capacity_plan", None)
    if getattr(args, "previous_plan", None) and not capacity_path:
        raise work.WorkError("--previous-plan requires --capacity-plan")
    if capacity_path:
        if (args.target is not None or getattr(args, "estimate_clear", False)
                or any(getattr(args, k, None) is not None for k in
                       ("debut", "fin", "livraison", "estimate", "source",
                        "estimate_source"))):
            raise work.WorkError("--capacity-plan cannot edit dates or estimates")
        from . import canon, capacity_plan
        projects = getattr(args, "project", None) or []
        if len(projects) > 1:
            raise work.WorkError("--capacity-plan takes a single --project")
        project = projects[0] if projects else None
        # #5601 : les réservations des fiches Host, celles de l'admission live
        canons = canon.load_configured(cfg) if project and cfg is not None else None
        try:
            out = capacity_plan.run_file(capacity_path, previous_path=args.previous_plan,
                                         db=db, project=project, canons=canons, cfg=cfg)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise work.WorkError("invalid capacity plan: %s" % exc) from exc
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    projects = getattr(args, "project", None) or []
    if projects:
        if (args.target is not None or getattr(args, "estimate_clear", False)
                or any(getattr(args, k, None) is not None for k in
                       ("debut", "fin", "livraison", "estimate", "source",
                        "estimate_source"))):
            raise work.WorkError("--project is read-only; use work plan <id> to edit dates")
        executor = getattr(args, "executor", None)
        if len(projects) > 1:
            return _project_plans(db, projects, executor, args.json, cfg)
        out = _project_plan(db, projects[0], executor)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        else:
            _print_project_plan(projects[0], out)
        return 0
    if getattr(args, "executor", None):
        raise work.WorkError("--executor goes with --project P")
    if args.target is None:
        raise work.WorkError("work plan requires a target or --project P")

    kwargs = {k: v for k, v in (("start", args.debut), ("end", args.fin),
                                ("delivery", args.livraison)) if v is not None}
    if getattr(args, "estimate_clear", False):
        text = str(args.target).strip().lstrip("#")
        if not text.isdigit():
            raise estimates.EstimateError(
                "--estimate-clear applies to a task (its number), not to the package %s"
                % args.target)
        if args.estimate is not None:
            raise estimates.EstimateError(
                "choose --estimate <duration> or --estimate-clear, not both")
        if kwargs:
            raise estimates.EstimateError(
                "--estimate-clear is a single gesture: it does not change planned dates")
        if (args.source is not None and args.estimate_source is not None
                and estimates.normalize_source(args.source)
                != estimates.normalize_source(args.estimate_source)):
            raise estimates.EstimateError(
                "--source and --estimate-source disagree; give the exact estimate source once")
        source = args.source if args.source is not None else args.estimate_source
        cleared = estimates.clear_estimate(db, int(text), source=source,
                                           actor=args.actor)
        view = estimates.view(cleared["item"], estimates=cleared["estimates"])
        clear = cleared["clear"]
        out = {"target": int(text), "kind": "task", "plan": None,
               "estimate": view, "estimate_clear": clear,
               "estimates": cleared["estimates"]}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("task #%s: no estimate in force; old estimate %s (source: %s, by %s) "
                  "cleared by %s" % (
                      text, estimates.label(clear.get("previous_minutes")),
                      clear.get("previous_source") or "none",
                      clear.get("previous_by") or "?",
                      clear.get("estimated_by") or "?"))
            print("history  : %s" % " → ".join(
                estimates.history_label(row) for row in cleared["estimates"]))
        return 0
    if args.estimate is not None:
        text = str(args.target).strip().lstrip("#")
        if not text.isdigit():
            raise estimates.EstimateError(
                "--estimate applies to a task (its number), not to the package %s"
                % args.target)
        estimates.parse(args.estimate)          # illisible : rien n'est écrit
        out = None
        if kwargs:
            out = roadmap.plan(db, args.target, source=args.source, actor=args.actor,
                               **kwargs)
        estimated = estimates.set_estimate(
            db, int(text), args.estimate, source=args.estimate_source or args.source,
            actor=args.actor)
        from . import storage
        history = storage.of(db).work.estimates(int(text))
        if out is None:             # l'estimation seule : aucune date touchée
            out = {"target": int(text), "kind": "task", "plan": None,
                   "estimate": estimates.view(estimated, estimates=history)}
            if args.json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print("task #%s: %s%s" % (text, out["estimate"]["label"],
                                          " (source: %s)" % out["estimate"]["source"]
                                            if out["estimate"].get("source") else ""))
            _print_divergence(out["estimate"])
            return 0
        out["estimate"] = estimates.view(estimated, estimates=history)
    else:
        out = roadmap.plan(db, args.target, source=args.source, actor=args.actor, **kwargs)
        if db is not None and out.get("kind") == "task":
            # #9775 : le plan affiche l'estimation du module en regard quand
            # l'estimation humaine en diverge. Sans base (test de la délégation
            # à roadmap.plan), cette lecture facultative est sautée plutôt que
            # de faire échouer le plan.
            from . import storage
            item = work.get(db, int(out["target"]))
            if item is not None:
                merged = (out.get("real") or {}).get("livree")
                out["estimate"] = estimates.view(
                    item, merged_ts=merged,
                    estimates=storage.of(db).work.estimates(int(item["id"])))
    if out.get("warning"):
        print("warning: %s" % out["warning"], file=sys.stderr)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    row = out["plan"]
    label = "task #%s" % out["target"] if out["kind"] == "task" else "package %s" % out["target"]
    print("%s: start %s · end %s · delivery %s%s%s" % (
        label, row.get("planned_start") or "—", row.get("planned_end") or "—",
        row.get("planned_delivery") or "—",
        " (source: %s)" % row["planned_source"] if row.get("planned_source") else "",
        " · %s" % out["estimate"]["label"] if out.get("estimate") else ""))
    _print_divergence(out.get("estimate"))
    return 0


def _print_divergence(view: dict | None) -> None:
    """#9775 : la ligne du module en regard de l'estimation humaine.
    #10185 : et le délai du module en vigueur, distinct de son effort."""
    div = (view or {}).get("divergence")
    if div:
        print("module   : %s %s p50 · %s p80 — human estimate %s is %s" % (
            div["metric"], estimates.label(div["p50_minutes"]),
            estimates.label(div["p80_minutes"]),
            estimates.label(div["human_minutes"]), div["reason"]))
    delay = estimates.delay_line(view)
    if delay:
        print("delay    : %s" % delay)


#: libellés des issues d'un relevé des branches
_BRANCH_RESULTS = {"merged": "CLOSED (delivered)", "already": "already delivered",
                   "refused": "work item closed", "would-merge": "would be closed",
                   "open": "open", "skipped": "skipped", "no-repo": "no repository",
                   "no-target": "no target", "error": "error",
                   "doubt": "doubt (kept open; freeze again with the full head)",
                   "off-target": "delivered off target (kept open)"}


def _sync_branches(db, args: argparse.Namespace) -> int:
    """L118 : la fusion d'une branche, avec ou sans PR."""
    host = None if args.all_hosts else (args.host or db.cfg.host)
    report = plan_git.sync_branches(db, host=host, dry_run=args.dry_run, actor=args.actor)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if not report["results"]:
        print("no open work item to examine%s" % (" on %s" % host if host else ""))
        return 0
    for entry in report["results"]:
        print("work item #%-5d %-36s %-17s %s" % (
            entry["work_item"], entry["branch"] or "(no branch)",
            _BRANCH_RESULTS.get(entry["result"], entry["result"]), entry["detail"]))
    print("%d work item(s) closed%s" % (report["merged"], " (dry run)" if args.dry_run else ""))
    return 0


def _sync_packages(db, args: argparse.Namespace) -> int:
    """#2426 : les unités des manifestes de paquet, ciblées par leur gel."""
    try:
        report = packet_close.sync(db, args.git_dir, target=args.target,
                                    dry_run=args.dry_run, actor=args.actor)
    except packet_close.PacketError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print("%s%s (%s): %d manifest(s), %d unit(s), %d work item(s) closed" % (
        "[dry run] " if args.dry_run else "", report["git_dir"], report["target"],
        report["manifests"], report["units"], report["merged"]))
    for row in report["results"]:
        print("  work item #%-5s %-11s %-9s %s" % (
            row["work_item"], row["result"], row.get("how") or "—",
            row.get("detail") or ""))
    # #3629 : une table qui cite des lots ouverts sans colonne « commit » ne
    # livre rien ; le relevé le dit au lieu de rendre 0 unité en silence.
    for warning in report.get("warnings") or ():
        print("warning: %s:%s (%s): open work item(s) %s: %s" % (
            warning["manifest"], warning["line_no"], warning["heading"] or "no heading",
            ", ".join("#%d" % lot for lot in warning["lots"]), warning["message"]),
            file=sys.stderr)
    return 0


def _packet_hold(db, args: argparse.Namespace) -> int:
    """#6563 : tenir le bail de composition d'un porteur existant.

    Le processus de composition (`scripts/paquet-auto.py`) lance cette
    commande en enfant, garde son entrée standard ouverte, et la referme à la
    fin : le bail est alors rendu. Un processus tué ferme le tube, le fils
    rend le bail ; un SIGKILL de toute la lignée laisse le TTL l'expirer.
    Le renouvellement est fait ici, sur la connexion déjà ouverte, pour que
    la composition (longue) ne perde pas le bail au bout de `TTL_S`.
    """
    item = work.get(db, int(args.id))
    if item is None:
        print("error: packet carrier #%d not found" % int(args.id), file=sys.stderr)
        return 1
    project = str(args.project or item.get("app") or "")
    if not project:
        print("error: packet carrier #%d has no app; pass --project" % int(args.id),
              file=sys.stderr)
        return 1
    ttl = float(args.ttl)
    if ttl <= 0:
        print("error: --ttl must be positive", file=sys.stderr)
        return 2
    owner = str(args.owner or packet_composition.owner("packet-hold"))
    lease = packet_composition.Lease(db, project, owner=owner, ttl_s=ttl,
                                     carrier=int(args.id))
    try:
        taken = lease.acquire()
    except Exception as exc:  # noqa: BLE001 - bail illisible : aucun geste
        print("error: composition lease unreadable for #%d: %s"
              % (int(args.id), exc), file=sys.stderr)
        return 1
    if not taken:
        try:
            held = lease.describe()
        except Exception as exc:  # noqa: BLE001 - le refus reste un refus
            held = "unreadable holder (%s)" % exc
        data = {"held": True, "busy": True, "owner": held, "epoch": None}
        print(json.dumps(data, ensure_ascii=False) if args.json
              else "composition en cours (%s)" % held, flush=True)
        return 3
    data = {"held": True, "busy": False, "owner": lease.owner,
            "epoch": lease.epoch, "key": lease.key}
    print(json.dumps(data, ensure_ascii=False) if args.json
          else "composition lease held (%s, %s)" % (lease.key, lease.owner),
          flush=True)
    stop = threading.Event()

    def watch_stdin() -> None:
        try:
            while sys.stdin.read(1):
                pass
        except Exception:  # noqa: BLE001 - un tube fermé est le signal attendu
            pass
        stop.set()

    def on_signal(_signum, _frame) -> None:
        stop.set()

    previous: dict[int, object] = {}
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            previous[signum] = signal.signal(signum, on_signal)
        except (ValueError, OSError):
            pass
    threading.Thread(target=watch_stdin, daemon=True).start()
    interval = max(min(ttl / 3.0, 60.0), 0.05)
    lost = False
    try:
        while not stop.wait(interval):
            try:
                ok = lease.renew()
            except Exception:  # noqa: BLE001 - un renouvellement rompu est perdu
                ok = False
            if not ok:
                lost = True
                print("error: composition lease lost for #%d (%s)"
                      % (int(args.id), lease.owner), file=sys.stderr)
                break
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError):
                pass
        try:
            lease.release()
        except Exception:  # noqa: BLE001 - le TTL libère le bail
            pass
    return 1 if lost else 0


def _packet_check(db, args: argparse.Namespace) -> int:
    """#6563 : preuve fraîche, en lecture seule, du bail d'un porteur.

    Le détenteur (`packet hold`) reste seul à renouveler ; ce geste relit la
    base et dit si le bail est encore au propriétaire et à l'époque attendus.
    Un enfant vivant ne prouve rien (suspendu, renouvellement bloqué) : c'est
    ce que `CompositionClaim.require` appelle avant chaque mutation.
    """
    item = work.get(db, int(args.id))
    if item is None:
        print("error: packet carrier #%d not found" % int(args.id), file=sys.stderr)
        return 1
    project = str(args.project or item.get("app") or "")
    if not project:
        print("error: packet carrier #%d has no app; pass --project" % int(args.id),
              file=sys.stderr)
        return 1
    try:
        held = packet_composition.holder(db, project, carrier=int(args.id))
    except Exception as exc:  # noqa: BLE001 - preuve illisible : refus
        print("error: composition lease unreadable for #%d: %s"
              % (int(args.id), exc), file=sys.stderr)
        return 1
    match = held is not None
    if match and args.owner:
        match = str(held.get("owner") or "") == str(args.owner)
    if match and args.epoch is not None:
        match = int(held.get("epoch") or 0) == int(args.epoch)
    data = {"held": held is not None, "match": match,
            "owner": str((held or {}).get("owner") or ""),
            "epoch": int((held or {}).get("epoch") or 0)}
    if args.json:
        print(json.dumps(data, ensure_ascii=False), flush=True)
    elif data["held"]:
        print("composition lease %s (%s, epoch %d)"
              % ("proven" if match else "NOT ours", data["owner"], data["epoch"]),
              flush=True)
    else:
        print("composition lease not held", flush=True)
    return 0 if data["held"] and match else 1


def _env_int(name: str) -> int:
    try:
        return int(os.environ.get(name, "") or 0)
    except ValueError:
        return 0


def _packet_record(db, args: argparse.Namespace, packet_link) -> int:
    """Record membership and, for a leased composer, the durable receipt."""
    try:
        from pathlib import Path
        composition_file = getattr(args, "composition_file", None)
        composition_text = (Path(composition_file).read_text(encoding="utf-8")
                            if composition_file else None)
        report = packet_link.record(
            db, args.id, repo=args.repo, base=args.base, head=args.head,
            branch=args.branch, target=args.target, actor=args.actor,
            expect_pushed=args.expect_pushed,
            composition_owner=args.composition_owner,
            composition_epoch=args.composition_epoch,
            composition_text=composition_text,
            composer=os.environ.get("AMEESH_COMPOSITION_OWNER", ""),
            composer_epoch=_env_int("AMEESH_COMPOSITION_EPOCH"),
            dry_run=args.dry_run, cfg=getattr(db, "cfg", None))
    except (packet_link.PacketLinkError, work.WorkError, plan_git.MergeProbeError,
            GitError, OSError, UnicodeError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print("%slot #%d: %s %d unit(s) %s..%s → %s" % (
        "[dry run] " if report["dry_run"] else "", report["package"],
        "would record" if report["dry_run"] else "packet composition recorded",
        len(report["units"]), report["base"][:12], report["head"][:12],
        report["branch"]))
    for unit in report["units"]:
        print("  #%-5d unit %s source %s freeze %s" % (
            unit["work_item_id"], (unit["unit_sha"] or "")[:12],
            (unit.get("source_sha") or "")[:12],
            (unit.get("frozen_sha") or "")[:12] or "—"))
    if not report["recorded"]:
        print("nothing written (dry run)")
    return 0


def _packet_show(db, args: argparse.Namespace, packet_link) -> int:
    """#2443 : les paquets d'un lot, ou les unités d'un porteur, lus en base."""
    as_unit = packet_link.for_item(db, args.id)
    as_package = packet_link.memberships(db, package_ids=[args.id])
    in_train = _train_plans_of(db, args.id)
    if args.json:
        print(json.dumps({"lot": args.id, "as_unit": as_unit,
                          "as_package": as_package, "in_train": in_train},
                         ensure_ascii=False, indent=2))
        return 0
    if as_package:
        print("package #%d: %d unit(s)%s" % (
            args.id, len(as_package),
            " — %s" % as_package[0]["package_branch"] if as_package else ""))
        for member in as_package:
            print("  unit #%-5d %s source %s freeze %s" % (
                member["work_item_id"], (member["unit_sha"] or "")[:12],
                (member.get("source_sha") or "")[:12],
                (member.get("frozen_sha") or "")[:12] or "—"))
    if as_unit:
        print("unit #%d: %d package(s)" % (args.id, len(as_unit)))
        for member in as_unit:
            print("  package #%-5d %s" % (member["package_id"],
                                          packet_link.describe(member)))
    for plan in in_train:
        print("train %s: %s head %s, phase %s%s" % (
            plan["target"], plan["branch"], plan["head"][:12], plan["phase"],
            ", CI %s" % plan["ci"] if plan["ci"] else ""))
    if not as_package and not as_unit and not in_train:
        print("lot #%d: no recorded package composition" % args.id)
    return 0


def _train_plans_of(db, lot: int) -> list[dict]:
    """#11104 : le plan de train courant qui compose ce lot (le train
    n'écrit pas `packet_link` : sa composition est son document)."""
    from . import storage
    try:
        rows = storage.of(db).work.train_states()
    except Exception:  # noqa: BLE001 - table illisible : rien à montrer
        return []
    out = []
    for row in rows or ():
        document = row.get("document")
        if isinstance(document, str):
            try:
                document = json.loads(document)
            except ValueError:
                continue
        plan = document.get("plan") if isinstance(document, dict) else None
        if not isinstance(plan, dict) or lot not in {
                m.get("work_item_id") for m in plan.get("members") or ()
                if isinstance(m, dict)}:
            continue
        attempts = document.get("attempts") or [{}]
        ci = (attempts[-1] if isinstance(attempts[-1], dict) else {}).get("ci") or {}
        out.append(dict(target=str(row.get("target_key") or ""),
                        branch=str(plan.get("branch") or ""),
                        head=str(plan.get("head") or ""), id=plan.get("id"),
                        phase=str(document.get("phase") or ""),
                        ci=str(ci.get("status") or ""),
                        error=document.get("error")))
    return out


def _sync_merges(db, args: argparse.Namespace) -> int:
    """Le contenu d'abord (git), puis, à défaut et si `--repo`, la PR liée."""
    if getattr(args, "id", None) is not None and args.repo:
        raise work.WorkError("--id cannot be combined with the repository-wide --repo sweep")
    try:
        report = plan_git.sync_merges(db, args.git_dir, target=args.target,
                                      dry_run=args.dry_run,
                                      item_ids=getattr(args, "id", None))
    except plan_git.MergeProbeError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    gh_report = None
    if args.repo:
        try:
            gh_report = plan_github.sync_github(db, plan_github.Gh(), args.repo,
                                                dry_run=args.dry_run)
        except plan_github.GithubError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 1
    refused = bool(gh_report and gh_report["refused"])
    if args.json:
        print(json.dumps({"git": report, "github": gh_report}, ensure_ascii=False, indent=2))
        return 1 if refused else 0
    if report.get("packet_error"):
        print("warning: recorded packet compositions unreadable (%s): falling back to "
              "the declared freeze" % report["packet_error"], file=sys.stderr)
    print("%s%s (%s): %d work item(s) closed by content" % (
        "[dry run] " if args.dry_run else "", report["git_dir"],
        report["target"] or "no default target",
        report["merged"]))
    for row in report["results"]:
        print("  work item #%-5s %-14s %-11s %-9s %s" % (
            row["work_item"], row.get("package") or "—", row["result"],
            row.get("how") or "—", row.get("detail") or ""))
    if gh_report is not None:
        print("%s: %d work item(s) closed by their merged PR" % (gh_report["repo"],
                                                                gh_report["merged"]))
        for row in gh_report["results"]:
            print("  %-22s work item #%-5s %-11s %s" % (row["pr"], row["work_item"],
                                                        row["result"], row.get("detail") or ""))
    return 1 if refused else 0


def _github(db, args: argparse.Namespace) -> int:
    command = args.work_command
    gh = plan_github.Gh()
    if command == "sync-github":
        report = plan_github.sync_github(db, gh, args.repo, limit=args.limit,
                                         dry_run=args.dry_run)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 1 if report["refused"] else 0
        print("%s%s: %d merged PR(s) read, %d work item(s) closed" % (
            "[dry run] " if args.dry_run else "", report["repo"], report["pull_requests"],
            report["merged"]))
        for row in report["results"]:
            print("  %-22s work item #%-5s %-12s %-11s %s" % (
                row["pr"], row["work_item"], row.get("package") or "—", row["result"],
                row.get("detail") or ""))
        for row in report["refused"]:
            print("WARNING: work item #%s closed but its PR %s is merged; no silent "
                  "reopening; decide (ameesh work show %s)"
                  % (row["work_item"], row["pr"], row["work_item"]), file=sys.stderr)
        return 1 if report["refused"] else 0
    if command == "project-github":
        if args.app:
            return _project_lots(db, gh, args)
        if not args.repo:
            print("error: --app <project> (one issue per work item, L126) or --repo owner/repo "
                  "(the plan)", file=sys.stderr)
            return 2
        report = plan_github.project_github(db, gh, args.repo, dry_run=args.dry_run,
                                            canon_url=args.canon_url)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        _print_projection(report)
        return 0
    print("error: unknown subcommand: %s" % command, file=sys.stderr)
    return 2


def _project_lots(db, gh, args: argparse.Namespace) -> int:
    """L126 : une issue par lot du projet `--app`, dans le dépôt configuré."""
    cfg = getattr(db, "cfg", None)
    settings = plan_github.settings_of(cfg)
    project = settings.project_name(args.app) or args.app.strip()
    repo = args.repo or settings.repo_for(args.app)
    if not repo:
        print("error: project %s missing from `github.projects` (host configuration): "
              "add it, or give --repo owner/repo" % args.app, file=sys.stderr)
        return 2
    report = plan_github.project_lots(
        db, gh, project, repo, dry_run=args.dry_run, settings=settings,
        mappings=settings.process_for(project),
        forge_hosts=getattr(cfg, "forge_hosts", None) or (),
        local_host=getattr(cfg, "host", None))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    _print_lot_issues(report)
    return 0


#: libellés des actions sur une issue de lot (essai, réel)
_LOT_ACTIONS = {"create": ("to create", "created"), "update": ("to update", "updated"),
                "close": ("to close", "closed"), "unchanged": ("unchanged", "unchanged"),
                "refused": ("REFUSED", "REFUSED"),
                "refused-projection": ("REFUSED (Process projection)",
                                       "REFUSED (Process projection)"),
                "deferred": ("deferred", "deferred to the next pass")}


def _print_lot_issues(report: dict) -> None:
    dry = report["dry_run"]
    print("%swork item issues of project %s on %s (%s): %d work item(s)" % (
        "[dry run] " if dry else "", report["project"], report["repo"],
        "public repository: title and public summary only" if report["public"]
        else "private repository: work item body published, without secrets",
        len(report["issues"])))
    if report["visibility"] not in ("public", "private"):
        print("  repository visibility: %s; treated as public" % report["visibility"])
    for name in report["labels_created"]:
        print("  label %s %s" % (name, "to create" if dry else "created"))
    quiet = 0
    for row in report["issues"]:
        if row["action"] == "unchanged":
            quiet += 1
            continue
        if row["action"] == "refused-projection":
            continue                    # dit ci-dessous, avec son code
        verb = _LOT_ACTIONS.get(row["action"], (row["action"],) * 2)[0 if dry else 1]
        print("  work item %-5s %-6s %-17s %s%s%s" % (
            row["work_item"], "#%s" % row["number"] if row.get("number") else "", verb,
            row.get("title") or "", " [%s]" % " ".join(row["labels"])
            if row["action"] == "create" else "",
            " (%s)" % ", ".join(row["changes"]) if row.get("changes") else ""))
        if row.get("comment"):
            print("        comment: %s" % row["comment"])
        if row.get("error"):
            print("        ERROR: %s" % row["error"])
    if quiet:
        print("  %d issue(s) unchanged" % quiet)
    for row in report["refused"]:
        print("REFUSED: work item %s, %s: %s; %s until the work item title is fixed" % (
            row["work_item"], row["field"], ", ".join(row["reasons"]),
            "title of #%s kept as is" % row["number"] if row.get("number")
            else "nothing is published"))
    for row in report.get("projection_refused") or []:
        print("REFUSED (Process projection): work item %s pinned on %s@%s (%s); %s until the "
              "admitted mapping covers it" % (
                  row["work_item"], row["ref"] or "(none)", row["version"],
                  ", ".join(row["codes"]),
                  "issue #%s left unchanged" % row["number"] if row.get("number")
                  else "no issue created"))
    for row in report["withheld"]:
        print("  withheld: work item %s, %s not published (%s)" % (
            row["work_item"], row["field"], ", ".join(row["reasons"])))
    for row in report["human_edits"]:
        if row["kept"]:
            print("  edited in GitHub: #%s (work item %s), %s kept as is; never "
                  "imported into ameesh" % (row["number"], row["work_item"],
                                            ", ".join(row["kept"])))
        if row["replaced"]:
            print("  edited in GitHub: #%s (work item %s), %s rewritten: the work item changed" % (
                row["number"], row["work_item"], ", ".join(row["replaced"])))
    for row in report["issue_refs"]:
        if row["result"] != "set":
            print("  issue_ref of work item %s: %s" % (row["work_item"], row.get("detail")))
    for row in report["duplicates"]:
        print("  duplicate: #%s of work item %s (kept: #%s)%s" % (
            row["number"], row["work_item"], row["kept"], "; closed" if row.get("closed")
            else ""))
    for row in report["orphans"]:
        print("  issue(s) %s: %s (work item %s)" % (", ".join("#%s" % n for n in row["numbers"]),
                                               row["detail"], row["work_item"]))
    counts = report["counts"]
    print("%d %s, %d %s, %d %s, %d refused%s%s" % (
        counts["created"], "to create" if dry else "created",
        counts["updated"], "to update" if dry else "updated",
        counts["closed"], "to close" if dry else "closed", counts["refused"],
        ", %d deferred" % counts["deferred"] if counts["deferred"] else "",
        ", %d error(s)" % counts["errors"] if counts["errors"] else ""))


def _print_projection(report: dict) -> None:
    tag = "[dry run] " if report["dry_run"] else ""
    actions = {"create": "to create" if report["dry_run"] else "created",
               "update": "to update" if report["dry_run"] else "updated",
               "unchanged": "unchanged"}
    print("%splan projection on %s: %d issue(s)" % (tag, report["repo"],
                                                   len(report["issues"])))
    for name in report["labels_created"]:
        print("  label %s %s" % (name, "to create" if report["dry_run"] else "created"))
    for row in report["issues"]:
        print("  %-5s %-16s %s%s%s" % (
            row["kind"], row["package"],
            "#%s " % row["number"] if row.get("number") else "",
            actions.get(row["action"], row["action"]),
            " (%s)" % ", ".join(row["changes"]) if row.get("changes") else ""))
    for row in report["sub_issues"]:
        verb = "add" if "add" in row else "remove"
        print("  sub-issue: %s %s %s the epic %s" % (
            verb, row.get("add") or row.get("remove"), "to" if "add" in row else "from",
            row["epic"]))
    if report["sub_issues_api"] is False:
        print("  sub-issues API unavailable: work items listed as tasks in the epic bodies")
    for row in report["proposals"]:
        print("PROPOSAL: issue #%s (%s): %s" % (row["number"], row["package"],
                                                row["detail"]))
    for row in report["orphans"]:
        print("  issue #%s (%s): %s" % (row["number"], row["package"], row["detail"]))
    for row in report["duplicates"]:
        print("  issue #%s: duplicate of #%s for %s (ignored)" % (
            row["number"], row["kept"], row["package"]))
    for note in report.get("notes") or []:
        print("  note: %s" % note)
