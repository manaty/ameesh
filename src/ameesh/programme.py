# SPDX-License-Identifier: AGPL-3.0-only
"""#11408 — la signature de programme : une décision owner couvre un périmètre.

Une décision **signée** de l'owner (`ameesh decide`) dont la question porte la
ligne exacte

    programme/1 project=<projet> programme=<nom> features=<f1,f2,…> grant=<options> until=<YYYY-MM-DDTHH:MM:SSZ>

couvre, jusqu'à `until`, le périmètre des lots rattachés à l'une des
fonctionnalités nommées (`ameesh work subject`, slug du sujet dans le projet),
leurs déploiements en staging et leurs migrations additives. Canon §17.5
(manaty/home#388) : la porte de staging (`staging_migrations`) admet déjà une
migration additive sans décision propre ; une migration seulement réversible
(NOT NULL ou contrainte validée sur une table existante, colonne renommée)
n'est pas couverte et garde sa décision propre avec ses sommes. Elle n'est **jamais** un go de prod (`prod_go`), ne
change aucun avis du §2 et ne s'applique qu'à un projet qui l'active par sa
configuration (`project_planning.<projet>.programme: true`) : sans réglage,
le comportement reste celui d'avant.

Sur un lot couvert, une demande à l'owner porte une catégorie parmi
`CATEGORIES` ; toute autre question revient au pilote, qui tranche et consigne
son choix sur le lot (`record`, ligne réservée `pilot-choice:` avec sa preuve).
Un suivi de contradiction tardive d'une décision demandée avant la couverture
(decision sans catégorie) garde le régime d'origine : `decisions.ask` le
dépose par la voie explicite `historical_followup_of`, sans catégorie, même si
le lot est couvert au moment du suivi.

Un doute vaut non couvert : projet non activé ou réglage illisible, lot sans
sujet ou hors liste, signature absente, non signée, remplacée, preuve
invalide, option hors `grant`, échéance passée. Élargir la liste demande une
nouvelle signature.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Mapping, Optional

from ameesh import work_lifecycle as lifecycle

from . import storage, work

DECLARATION = "programme/1"
SCHEMA = "ameesh-programme-coverage/1"
#: la ligne de journal d'un choix tranché par le pilote, et sa preuve
PREFIX = "pilot-choice:"
EVIDENCE_SCHEMA = "ameesh-pilot-choice/1"
REPORT_SCHEMA = "ameesh-programme-report/1"

#: les catégories qui restent à l'owner sur un lot couvert (canon §17)
CATEGORIES = ("prod", "depense", "publication", "donnees", "securite", "vie-privee")

_SLUG = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
LINE = re.compile(
    r"(?m)^\s*programme/1 project=(%s) programme=(%s) features=(%s(?:,%s)*) "
    r"grant=([A-Za-z0-9_,-]+) until=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s*$"
    % (_SLUG, _SLUG, _SLUG, _SLUG))


class ProgrammeError(ValueError):
    """Déclaration ou geste refusé, avec sa cause."""


def enabled(cfg, project) -> bool:
    """Le projet active-t-il la signature de programme ? Seul `true` compte."""
    planning = getattr(cfg, "project_planning", None)
    entry = planning.get(str(project or "")) if isinstance(planning, Mapping) else None
    return isinstance(entry, Mapping) and entry.get("programme") is True


def _until(text: str) -> float:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError as exc:
        raise ProgrammeError("%s until is not a UTC date" % DECLARATION) from exc


def parse_declaration(question, options=()) -> Optional[dict]:
    """La déclaration d'une question, None sans déclaration ; lève si elle est
    présente mais inexacte (une seule ligne, options connues et uniques,
    fonctionnalités uniques)."""
    text = str(question or "")
    if DECLARATION not in text:
        return None
    matches = list(LINE.finditer(text))
    if len(matches) != 1 or text.count(DECLARATION) != 1:
        raise ProgrammeError(
            "one exact `%s project=<p> programme=<name> features=<f1,f2> "
            "grant=<options> until=<YYYY-MM-DDTHH:MM:SSZ>` line required" % DECLARATION)
    project, name, features, grant, until = matches[0].groups()
    listed = features.split(",")
    if len(set(listed)) != len(listed):
        raise ProgrammeError("%s features names a feature twice" % DECLARATION)
    keys = {str((option or {}).get("key")) for option in options or ()}
    granted = grant.split(",")
    if len(set(granted)) != len(granted) or any(k not in keys for k in granted):
        raise ProgrammeError("%s grant names an unknown or repeated option" % DECLARATION)
    return {"project": project, "programme": name, "features": tuple(listed),
            "grant": tuple(granted), "until": _until(until)}


def validate_request(cfg, question, options, project, *, now: float) -> Optional[dict]:
    """À la demande (`decide ask`) : déclaration exacte, dans la question, du
    projet de la décision, projet activé, échéance future ; rendue, elle
    exige la signature de la réponse."""
    for option in options or ():
        texts = [v for v in (option or {}).values() if isinstance(v, str)]
        if any(DECLARATION in t for t in texts):
            raise ProgrammeError(
                "%s declaration found in option %r: it is read from the question "
                "only" % (DECLARATION, (option or {}).get("key")))
    rule = parse_declaration(question, options)
    if rule is None:
        return None
    if rule["project"] != str(project or ""):
        raise ProgrammeError("%s project differs from the decision's project (%s)"
                             % (DECLARATION, project or "none"))
    if not enabled(cfg, rule["project"]):
        raise ProgrammeError(
            "%s refused: project %s does not enable programme signatures "
            "(project_planning.%s.programme: true)"
            % (DECLARATION, rule["project"], rule["project"]))
    if not rule["until"] > now:
        raise ProgrammeError("%s until is already passed" % DECLARATION)
    return rule


def _project_rows(db, project: str) -> list:
    reader = getattr(storage.of(db).decisions, "answered_with_marker", None)
    if reader is None:
        return []
    return list(reader(project, DECLARATION) or ())


def signatures(db, project: str, *, now: float) -> list[dict]:
    """Les signatures de programme valides du projet à l'instant `now`, de la
    plus récente à la plus ancienne. Toute ligne douteuse est écartée sans
    masquer une autre."""
    from . import decisions
    out = []
    for row in _project_rows(db, project):
        view = decisions.view_of(row, now)
        try:
            rule = parse_declaration(view.get("question"), view.get("options") or ())
        except ProgrammeError:
            continue
        if rule is None or rule["project"] != project or view.get("project") != project:
            continue
        if view.get("state") != "answered" or not view.get("needs_signature"):
            continue
        if not now < rule["until"]:
            continue
        option = (view.get("answer") or {}).get("option")
        if option not in rule["grant"]:
            continue
        try:
            decisions.require_current(db, view)
        except decisions.DecisionError:
            continue
        valid, _why = decisions.verify_proof(db, view)
        if not valid:
            continue
        out.append({"decision": int(view["id"]), "option": option,
                    "programme": rule["programme"], "features": list(rule["features"]),
                    "until": rule["until"]})
    return sorted(out, key=lambda s: -s["decision"])


def _features_of(db, item: Mapping, project: str, features) -> list[str]:
    """Les fonctionnalités de la liste auxquelles le lot est rattaché."""
    from . import work_subjects
    store = storage.of(db).work
    found = []
    for slug in features:
        subject = work_subjects.find(db, slug, project=project)
        if not subject or subject.get("project") != project:
            continue
        rows = store.subject_items(subject_id=int(subject["id"]))
        if any(int(r.get("id") or 0) == int(item["id"]) for r in rows or ()):
            found.append(slug)
    return found


def coverage(cfg, db, item: Optional[Mapping], *, now: float) -> dict:
    """La couverture d'un lot (`ameesh-programme-coverage/1`) : `covered` vrai
    seulement sans aucun doute, avec la signature et la fonctionnalité ;
    sinon `reason` nomme le premier doute."""
    def out(covered, reason, **extra):
        return {"schema": SCHEMA, "covered": covered, "reason": reason, **extra}

    if not isinstance(item, Mapping) or item.get("id") is None:
        return out(False, "lot unknown")
    from . import work_subjects
    project = work_subjects.lot_project(dict(item))
    if not project or not enabled(cfg, project):
        return out(False, "project does not enable programme signatures", project=project)
    try:
        found = signatures(db, project, now=now)
        if not found:
            return out(False, "no valid signed programme for %s" % project,
                       project=project)
        for sign in found:
            features = _features_of(db, item, project, sign["features"])
            if features:
                return out(True, "lot is in feature %s of programme %s (decision #%d)"
                           % (features[0], sign["programme"], sign["decision"]),
                           project=project, feature=features[0], **sign)
    except Exception as exc:  # noqa: BLE001 - lecture impossible : doute, non couvert
        return out(False, "coverage unreadable: %s" % exc, project=project)
    return out(False, "lot is not attached to a listed feature (a new signature widens "
               "the list)", project=project)


# --- porte de staging (#11463) --------------------------------------------------

def gate_verdict(cfg, db, project, lot, *, now: float, require_reviews: bool = True) -> dict:
    """#11463 (§11 bis, §17) : le lot porteur d'une migration est-il couvert,
    pour la porte de staging, par un programme/1 signé du projet de la porte ?

    `covered` vrai seulement sans aucun doute : lot connu, couvert
    (`coverage`), du projet de la porte, et, avec `require_reviews`, porte
    des avis verte sur son dernier gel (`merge_queue.review_gate_for_item`).
    La forme de la migration (additive, écritures d'avant acceptées, retour
    arrière) est jugée par la porte elle-même ; ce verdict ne couvre jamais
    une migration réversible seule ni la prod."""
    def out(covered, reason, **extra):
        return {"schema": SCHEMA, "covered": covered, "reason": reason, **extra}

    try:
        item = work.get(db, int(lot))
    except Exception as exc:  # noqa: BLE001 - lecture impossible : non couvert
        return out(False, "lot #%s unreadable: %s" % (lot, exc))
    if item is None:
        return out(False, "lot #%s unknown" % lot)
    cover = coverage(cfg, db, item, now=now)
    if not cover.get("covered"):
        return out(False, cover.get("reason") or "lot not covered")
    if str(cover.get("project") or "") != str(project or ""):
        return out(False, "programme of %s, staging gate of %s"
                   % (cover.get("project"), project or "?"))
    reason = "carrier lot #%s covered by programme/1 %s (decision #%s, feature %s)" % (
        lot, cover.get("programme"), cover.get("decision"), cover.get("feature"))
    if require_reviews:
        from . import merge_queue
        try:
            gate = merge_queue.review_gate_for_item(
                db, cfg, item, work.milestones(db, int(lot)), refresh_target=False)
        except Exception as exc:  # noqa: BLE001 - porte illisible : non couvert
            return out(False, "review gate of #%s unreadable: %s" % (lot, exc))
        if not gate or gate.get("ok") is not True:
            return out(False, "required reviews of #%s not rendered on its frozen head" % lot)
        from . import freeze_gate
        frozen = freeze_gate.frozen_head(db, int(lot))
        if not frozen:
            return out(False, "#%s has no frozen head" % lot)
        reason += ", required reviews rendered"
        # The staging gate binds each file to this reviewed head.
        return out(True, reason, decision=cover.get("decision"), frozen=frozen)
    return out(True, reason, decision=cover.get("decision"))


# --- catégorie d'une question à l'owner ----------------------------------------

def check_category(category) -> Optional[str]:
    """La catégorie normalisée, None si absente ; lève si inconnue."""
    value = str(category or "").strip().lower()
    if not value:
        return None
    if value not in CATEGORIES + ("courante",):
        raise ProgrammeError("category %s: one of %s" % (value, ", ".join(CATEGORIES + ("courante",))))
    return value


def require_category(cover: Mapping, category, *, lot) -> None:
    """Sur un lot couvert, une question à l'owner porte une catégorie ; sans
    elle, la question revient au pilote, qui tranche sur le lot."""
    if cover.get("covered") and category not in CATEGORIES:
        raise ProgrammeError(
            "lot #%s is covered by programme %s (decision #%s): an owner question "
            "needs --category %s; any other question goes to the pilot, who decides "
            "and records it (ameesh programme choose %s --reason …)"
            % (lot, cover.get("programme"), cover.get("decision"),
               "|".join(CATEGORIES), lot))


# --- choix tranché par le pilote -----------------------------------------------

def line(reason: str) -> str:
    return "%s %s" % (PREFIX, " ".join(str(reason or "").split()))


def record(cfg, db, lot: int, *, reason: str, actor: Optional[str] = None,
           now: float) -> dict:
    """Le choix du pilote sur un lot couvert : ligne réservée et preuve
    (`ameesh-pilot-choice/1`) ; une note libre du même préfixe ne compte pas."""
    why = " ".join(str(reason or "").split())
    if not why:
        raise work.WorkError("pilot choice refused: --reason is required")
    who = work.corrector(cfg, db, actor, what="pilot choice", history=False)
    item = work.get(db, int(lot))
    if item is None:
        raise work.WorkError("lot %s not found" % lot)
    if item["state"] in lifecycle.COMPLETED:
        raise work.WorkError("lot %s is %s: no choice to record" % (lot, item["state"]))
    if storage.is_remote(db):
        raise work.WorkError("pilot choice refused: a mediated session cannot write it")
    cover = coverage(cfg, db, item, now=now)
    if not cover["covered"]:
        raise work.WorkError("pilot choice refused: lot #%s is not covered (%s); the "
                             "question goes to the owner" % (lot, cover["reason"]))
    evidence = {"schema": EVIDENCE_SCHEMA, "actor": who, "reason": why,
                "programme": cover["programme"], "decision": cover["decision"],
                "feature": cover["feature"]}
    with db.transaction() as tx:
        tx.execute("INSERT INTO work_item_events (work_item_id, state, note,"
                   " actor, evidence) VALUES (%s, %s, %s, %s, %s::jsonb)",
                   (int(lot), lifecycle.phase(item), line(why), who,
                    json.dumps(evidence)))
        tx.execute("UPDATE work_items SET updated_at = now() WHERE id = %s", (int(lot),))
    return {"lot": int(lot), "actor": who, "reason": why,
            "programme": cover["programme"], "decision": cover["decision"]}


# --- bilan ---------------------------------------------------------------------

def _week(ts: float) -> str:
    year, week, _ = datetime.fromtimestamp(float(ts), timezone.utc).isocalendar()
    return "%04d-W%02d" % (year, week)


def report(db, *, project: Optional[str] = None, since_ts: float, now: float,
           limit: int = 5000) -> dict:
    """Décisions owner par semaine ISO et par catégorie (`none` sans
    catégorie), et choix tranchés par le pilote, depuis `since_ts`."""
    from . import decisions
    store = storage.of(db).decisions
    weeks: dict = {}
    rows = list(store.pending(limit=limit) or ()) + list(store.history(limit=limit) or ())
    for row in rows:
        view = decisions.view_of(row, now)
        if view["created_ts"] < since_ts or (project and view.get("project") != project):
            continue
        week = weeks.setdefault(_week(view["created_ts"]),
                                {"owner": {}, "pilot_choices": []})
        key = view.get("category") or "none"
        week["owner"][key] = week["owner"].get(key, 0) + 1
    for event in storage.of(db).work.events_noted(PREFIX, since_ts) or ():
        evidence = event.get("evidence") or {}
        if isinstance(evidence, str):
            try:
                evidence = json.loads(evidence)
            except ValueError:
                continue
        if not isinstance(evidence, Mapping) or evidence.get("schema") != EVIDENCE_SCHEMA:
            continue
        if project:
            item = work.get(db, int(event["work_item_id"]))
            from . import work_subjects
            if not item or work_subjects.lot_project(item) != project:
                continue
        week = weeks.setdefault(_week(event["created_ts"]),
                                {"owner": {}, "pilot_choices": []})
        week["pilot_choices"].append({"lot": int(event["work_item_id"]),
                                      "actor": event.get("actor"),
                                      "reason": evidence.get("reason"),
                                      "programme": evidence.get("programme")})
    return {"schema": REPORT_SCHEMA, "project": project,
            "since_ts": since_ts, "weeks": dict(sorted(weeks.items()))}


# --- CLI : ameesh programme ----------------------------------------------------

USAGE = """\
usage: ameesh programme coverage <lot> [--json]
       ameesh programme choose <lot> --reason "…" [--as <actor>]
       ameesh programme report [--project P] [--since 30d] [--json]
       ameesh programme open <decision> [--depends F=P[,P…]]… [--as <actor>] [--json]
       ameesh programme holds [--project P] [--since 30d] [--json]
       ameesh programme lift-answered [--json]"""


def main(argv=None) -> int:
    import argparse
    import sys
    import time
    from . import config, db as db_mod
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="ameesh programme", description=__doc__ + "\n" + USAGE,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    cover = sub.add_parser("coverage", help="is this lot covered by a signed programme")
    cover.add_argument("lot", type=int)
    cover.add_argument("--json", action="store_true")
    choose = sub.add_parser("choose", help="the pilot records its choice on a covered lot")
    choose.add_argument("lot", type=int)
    choose.add_argument("--reason", required=True)
    choose.add_argument("--as", dest="actor", default=None)
    rep = sub.add_parser("report", help="owner decisions per week and category, pilot choices")
    rep.add_argument("--project", default=None)
    rep.add_argument("--since", default="30d", help="window, in days (30d)")
    rep.add_argument("--json", action="store_true")
    # #11411 : tout le périmètre en une fois, holds typés et leur bilan
    opened = sub.add_parser("open", help="create every lot of a signed programme at once")
    opened.add_argument("decision", type=int)
    opened.add_argument("--depends", action="append", default=[],
                        help="<feature>=<prerequisite>[,…] (repeatable)")
    opened.add_argument("--as", dest="actor", default=None)
    opened.add_argument("--json", action="store_true")
    held = sub.add_parser("holds", help="hold hours per project and cause")
    held.add_argument("--project", default=None)
    held.add_argument("--since", default="30d", help="window, in days (30d)")
    held.add_argument("--json", action="store_true")
    lift = sub.add_parser("lift-answered",
                          help="lift the typed holds whose decision is no longer pending")
    lift.add_argument("--json", action="store_true")
    if not argv or argv[0] == "help":
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    cfg = config.load()
    now = time.time()
    try:
        db = db_mod.open_db(cfg)
        if args.command == "coverage":
            out = coverage(cfg, db, work.get(db, args.lot), now=now)
            print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True)
                  if args.json else ("covered: " if out["covered"] else "not covered: ")
                  + out["reason"])
            return 0
        if args.command == "choose":
            out = record(cfg, db, args.lot, reason=args.reason, actor=args.actor, now=now)
            print("pilot choice recorded on #%d (programme %s, decision #%s)"
                  % (out["lot"], out["programme"], out["decision"]))
            return 0
        if args.command in ("open", "holds", "lift-answered"):
            from . import programme_holds
            return _holds_command(cfg, db, args, now, programme_holds)
        days = str(args.since).strip().rstrip("dD")
        if not days.isdigit() or int(days) <= 0:
            print("refused: --since is a number of days (e.g. 30d)", file=sys.stderr)
            return 2
        out = report(db, project=args.project, since_ts=now - int(days) * 86400, now=now)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        for week, row in out["weeks"].items():
            owner = ", ".join("%s %d" % kv for kv in sorted(row["owner"].items())) or "—"
            print("%s  owner: %s  ·  pilot choices: %d" % (week, owner,
                                                          len(row["pilot_choices"])))
            for choice in row["pilot_choices"]:
                print("    #%d %s — %s" % (choice["lot"], choice["actor"], choice["reason"]))
        return 0
    except (work.WorkError, ProgrammeError) as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 1
    except db_mod.DbError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


def _holds_command(cfg, db, args, now, holds) -> int:
    """#11411 : `open`, `holds` et `lift-answered`."""
    import sys
    if args.command == "open":
        actor = work.corrector(cfg, db, args.actor, what="programme open", history=False)
        out = holds.open_programme(cfg, db, args.decision, depends=args.depends,
                                   actor=actor, now=now)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        print("programme %s (%s, decision #%d), part of #%d:"
              % (out["programme"], out["project"], out["decision"], out["carrier"]))
        for entry in out["lots"]:
            print("  %-24s #%d %s%s" % (entry["feature"], entry["lot"],
                                       "created" if entry["created"] else "existing",
                                       " · depends on %s" % ", ".join(entry["depends"])
                                       if entry["depends"] else ""))
        return 0
    if args.command == "lift-answered":
        out = holds.lift_answered(cfg, db, now=now)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
        for entry in [] if args.json else out:
            print("#%d: hold lifted, decision #%d %s"
                  % (entry["lot"], entry["decision"], entry["state"]))
        return 0
    days = str(args.since).strip().rstrip("dD")
    if not days.isdigit() or int(days) <= 0:
        print("refused: --since is a number of days (e.g. 30d)", file=sys.stderr)
        return 2
    out = holds.report(cfg, db, project=args.project,
                       since_ts=now - int(days) * 86400, now=now)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    for name, row in out["projects"].items():
        print("%s  %.1f h" % (name, row["hours"]))
        for cause, entry in sorted(row["causes"].items(), key=lambda kv: -kv[1]["hours"]):
            print("    %-10s %7.1f h  %3d hold(s)  %3d lot(s)"
                  % (cause, entry["hours"], entry["holds"], len(entry["lots"])))
    return 0
