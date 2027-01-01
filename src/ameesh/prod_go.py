# SPDX-License-Identifier: AGPL-3.0-only
"""#7726: signed, bounded production authorization; no prose heuristics."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import time

from . import mechanics, storage

LINE = re.compile(
    r"^prod-go/1 project=([a-z][a-z0-9-]*) sha=([0-9a-f]{40}) "
    r"version=(release-[A-Za-z0-9.-]+) deploy=([a-z0-9,-]+) "
    r"migrations=([a-z0-9,-]+) merge=([a-z0-9,-]+) "
    r"until=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$", re.M)
OP_LINE = re.compile(
    r"^prod-op/1 project=([a-z][a-z0-9-]*) lot=([1-9][0-9]*) "
    r"sha=([0-9a-f]{40}) until=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$", re.M)
#: #11164 : titre d'un lot de go prod (gabarit #11109/#11157).
GO_LOT_TITLE = re.compile(r"^\s*prod\s+([a-z][a-z0-9-]*)\s+(\S+)\s*:\s*go owner\b", re.I)
#: #11164 : provenance d'un lot de go prod (`source` release, nue ou qualifiée).
RELEASE_SOURCE = re.compile(r"^\s*release(?:\s*$|[:/ ])", re.I)
TEMPLATE = ("prod-go/1 project=<project> sha=<40 hex> version=release-<version> "
            "deploy=<options|-> migrations=<options|-> merge=<options|-> "
            "until=<YYYY-MM-DDTHH:MM:SSZ> and rollback=<service>:<revision>,...")


class ProdGoError(RuntimeError):
    pass


def parse_op(question):
    """Parse one explicit production data operation, never prose."""
    text = str(question or "")
    if "prod-op/" not in text:
        return None
    matches = list(OP_LINE.finditer(text))
    if len(matches) != 1 or text.count("prod-op/") != 1:
        raise ProdGoError("one exact prod-op/1 declaration required")
    project, lot, sha, until = matches[0].groups()
    try:
        expiry = datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError as exc:
        raise ProdGoError("prod-op/1 until is not a UTC date") from exc
    return {"project": project, "lot": int(lot), "sha": sha, "until": expiry}


def validate_op_request(cfg, question, project, lot, *, now=None):
    rule = parse_op(question)
    if rule is None:
        return None
    if rule["project"] != project or str(rule["lot"]) != str(lot):
        raise ProdGoError("prod-op/1 project or lot differs from the decision")
    now = time.time() if now is None else now
    if not now < rule["until"] <= now + max_hours(cfg) * 3600:
        raise ProdGoError("prod-op/1 until is expired or exceeds canon prod_go_max_hours")
    return rule


def parse(question, options=()):
    text = str(question or "")
    if "prod-go/" not in text:
        return None
    matches = list(LINE.finditer(text))
    if len(matches) != 1 or text.count("prod-go/") != 1:
        raise ProdGoError("one exact prod-go/1 declaration required")
    project, sha, version, deploy, migrations, merge, until = matches[0].groups()
    try:
        expiry = datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError as exc:
        raise ProdGoError("prod-go/1 until is not a UTC date") from exc
    keys = {o["key"] for o in options}
    allowed = {}
    for operation, value in (("deploy", deploy), ("migrate", migrations), ("release", merge)):
        selected = [] if value == "-" else value.split(",")
        if not selected and value != "-" or len(set(selected)) != len(selected) or any(k not in keys for k in selected):
            raise ProdGoError("prod-go/1 %s names an unknown or repeated option" % operation)
        allowed[operation] = tuple(selected)
    return {"project": project, "sha": sha, "version": version, "until": expiry, "allowed": allowed}


def max_hours(cfg):
    value = mechanics.configured(cfg).prod_go_max_hours
    if type(value) is not int or value <= 0:
        raise ProdGoError("canon prod_go_max_hours is not compiled")
    return value


def validate_request(cfg, question, options, project, *, now=None):
    rule = parse(question, options)
    if rule is None:
        return None
    if not re.search(r"(?:^|\s)rollback=([^\s.,;][^\s]*)", str(question), re.I):
        raise ProdGoError("add rollback=<service>:<revision>,... to the prod-go/1 request")
    now = time.time() if now is None else now
    if rule["project"] != project:
        raise ProdGoError("prod-go/1 project differs from the decision's project")
    if not now < rule["until"] <= now + max_hours(cfg) * 3600:
        raise ProdGoError("prod-go/1 until is expired or exceeds canon prod_go_max_hours")
    return rule


def is_go_lot(item) -> bool:
    """#11164 : lot de go prod, par son titre (« prod <projet> <version> :
    go owner », gabarit #11109/#11157) ou par sa provenance release."""
    item = item or {}
    if GO_LOT_TITLE.match(str(item.get("title") or "")):
        return True
    return bool(RELEASE_SOURCE.match(str(item.get("source") or "")))


def require_for_go_lot(item, rule):
    """#11164 : une demande sur un lot de go prod porte une déclaration
    prod-go/1 (déjà validée en `rule`) ; la version du titre, s'il en cite
    une au gabarit, est celle de la déclaration."""
    if not is_go_lot(item):
        return
    title = " ".join(str(item.get("title") or "").split())
    if rule is None:
        raise ProdGoError("work item %r is a production go: the request needs one line %s"
                          % (title, TEMPLATE))
    match = GO_LOT_TITLE.match(title)
    if match is None:
        return
    version = match.group(2)
    if rule["version"] not in (version, "release-" + version):
        raise ProdGoError("prod-go/1 version %s differs from the work item's version %s"
                          % (rule["version"], version))


def _newer_for_operation(db, view, rule, operation, *, exclude_id=None):
    """Find a later proven answer for the same production operation and target."""
    from . import decisions
    target = rule["version"] if operation == "release" else rule["sha"]
    try:
        order = (float((view.get("answer") or {}).get("ts")), int(view["id"]))
    except (TypeError, ValueError, KeyError):
        raise ProdGoError("production answer has no reliable ordering")
    for row in storage.of(db).decisions.answered_prod_go(rule["project"]):
        other = decisions.view_of(row)
        if other["id"] in (view["id"], exclude_id) or other.get("state") != "answered":
            continue
        try:
            other_rule = parse(other.get("question"), other.get("options") or ())
            other_order = (float((other.get("answer") or {}).get("ts")), int(other["id"]))
        except (ProdGoError, TypeError, ValueError, KeyError):
            continue
        if (not other_rule or other_rule["project"] != rule["project"]
                or not other_rule["allowed"].get(operation)
                or (other_rule["version"] if operation == "release" else other_rule["sha"]) != target
                or other_order <= order):
            continue
        if decisions.verify_proof(db, other)[0]:
            return other["id"]
    return None


def require_unlocked(view, *, now=None, db=None, exclude_id=None):
    """Called under the supersession row locks too; no replacement in-window."""
    rule = (parse(view.get("question"), view.get("options") or ())
            or parse_op(view.get("question")))
    now = time.time() if now is None else now
    answer = view.get("answer") or {}
    if rule and "allowed" in rule:
        from .review_provenance import option_of_signed_answer
        selected = answer.get("option") or option_of_signed_answer(view)
        operations = [op for op, keys in rule["allowed"].items() if selected in keys]
        if db is not None:
            operations = [op for op in operations if not _newer_for_operation(
                db, view, rule, op, exclude_id=exclude_id)]
        if not operations:
            return
    if rule and view.get("state") == "answered" and now < rule["until"]:
        raise ProdGoError("prod-go/1 decision #%s cannot be withdrawn or replaced before until; cancel the production run and hold prod-deploy" % view.get("id"))


def export_proof(cfg, db, decision_id, *, now=None, operation=None):
    from . import authority, decisions
    now = time.time() if now is None else now
    view = decisions.get(db, int(decision_id), now)
    if not view or view.get("state") != "answered":
        raise ProdGoError("production decision is not answered")
    decisions.require_current(db, view)
    ok, reason = decisions.verify_proof(db, view)
    if not ok:
        raise ProdGoError("production owner signature is not VALID: " + reason)
    rule = parse(view.get("question"), view.get("options") or ())
    if not rule or rule["project"] != view.get("project") or now >= rule["until"]:
        raise ProdGoError("missing, mismatched or expired prod-go/1")
    from .review_provenance import option_of_signed_answer
    selected = (view.get("answer") or {}).get("option") or option_of_signed_answer(view)
    for candidate, keys in rule["allowed"].items():
        if selected in keys and (operation is None or candidate == operation):
            newer = _newer_for_operation(db, view, rule, candidate)
            if newer:
                raise ProdGoError("production %s decision #%s replaced by later decision #%s"
                                  % (candidate, view["id"], newer))
    proof = view["answer"]["proof"]
    rows = storage.of(db).approvals.recent(action=decisions.APPROVAL_ACTION,
        artifact_hash=proof["digest"], limit=20)
    row = next((r for r in rows if r["id"] == proof["approval_id"]), None)
    if row is None:
        raise ProdGoError("signed approval is unavailable")
    signed = json.loads(row["signed_payload"].split("|", 2)[2])
    if signed.get("artifact_kind") != decisions.APPROVAL_KIND or signed.get("decision") != "approved":
        raise ProdGoError("approval does not authorize this decision")
    if type(signed.get("ts")) is not int or not signed["ts"] / 1e6 < rule["until"] <= signed["ts"] / 1e6 + max_hours(cfg) * 3600:
        raise ProdGoError("production window exceeds signed timestamp plus canon prod_go_max_hours")
    if type(signed.get("expires")) is not int or not now * 1e6 < signed["expires"] or rule["until"] * 1e6 > signed["expires"]:
        raise ProdGoError("production window exceeds signed approval expiry")
    info = authority.key_info(db, row["approver"])
    answer = view["answer"]
    # #7631 : la signature d'avatar entre dans le document signé (`signer`) ;
    # le document exporté doit donc le porter pour que l'empreinte concorde.
    return {"schema": "ameesh-prod-go-proof/1", "decision": view,
            "answer_document": decisions.answer_document(
                view, answer["text"], answer.get("option"), answer["by"],
                answer.get("signer")),
            "signed_payload": row["signed_payload"], "signature": row["signature"],
            "public_key": info["public_key"], "public_key_fingerprint": info["public_key_fingerprint"]}


def authorize(cfg, db, decision_id, *, project, sha, operation, now=None):
    proof = export_proof(cfg, db, decision_id, now=now, operation=operation)
    view = proof["decision"]
    rule = parse(view["question"], view["options"])
    if rule["project"] != project or rule["sha"] != sha:
        raise ProdGoError("production decision project/SHA differs from target")
    from .review_provenance import option_of_signed_answer
    selected = view["answer"].get("option") or option_of_signed_answer(view)
    if operation not in rule["allowed"] or selected not in rule["allowed"][operation]:
        raise ProdGoError("chosen option does not authorize production " + operation)
    return proof


def check_release_merge(cfg, db, lot, source, target, sha, *, repo="", gh=None):
    """Shared by packet_guard: queue, composer, fire, land and merge-pr."""
    if not source.startswith("release/"):
        return
    if db is None:
        raise ProdGoError("release authorization requires the decision database")
    from . import land, work, merge_queue, migrations, radar
    item = work.get(db, int(lot))
    if not repo:
        raise ProdGoError("release requires the repository being merged")
    try:
        # Callers pass either a checkout or the configured GitHub repository.
        key = migrations.repo_key(repo)
        matches = [p for p in radar.settings_of(cfg).projects.values()
                   if key and migrations.repo_key(p.github) == key]
        if len(matches) > 1:
            raise ProdGoError("release repository has ambiguous radar projects")
        project_view = matches[0] if matches else merge_queue.radar_project(cfg, repo)
    except (radar.SettingsError, merge_queue.QueueError) as exc:
        raise ProdGoError("cannot resolve release repository project") from exc
    if project_view is None or (item or {}).get("app") != project_view.name:
        raise ProdGoError("release lot project differs from repository radar project")
    project = project_view.name
    document = mechanics.configured(cfg)
    override = document.override(project)
    if override is None:
        raise ProdGoError("compiled canon missing projects.%s.production.branch" % project)
    production = override.production_branch
    if production == "":
        if project_view.production_branch:
            raise ProdGoError("radar projects.%s.production_branch conflicts with compiled canon production: none" % project)
        return
    if not production:
        raise ProdGoError("compiled canon missing projects.%s.production.branch" % project)
    if project_view.production_branch and project_view.production_branch != production:
        raise ProdGoError("radar projects.%s.production_branch differs from compiled canon projects.%s.production.branch" % (project, project))
    if target != production:
        return
    slug = migrations.repo_key(project_view.github)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        raise ProdGoError("release repository has no GitHub identity")
    # pr_ref is written at closure, so it cannot identify an open release.
    proc = (gh or land._gh)(["pr", "list", "--repo", slug, "--head", source,
                             "--base", target, "--state", "open", "--limit", "2",
                             "--json", "body,headRefOid,headRefName,baseRefName"], timeout=60)
    if proc.returncode:
        raise ProdGoError("cannot read release PR decision")
    views = json.loads(proc.stdout)
    if not isinstance(views, list) or len(views) != 1:
        raise ProdGoError("release requires exactly one open GitHub PR")
    view = views[0]
    if view.get("headRefOid") != sha or view.get("headRefName") != source or view.get("baseRefName") != target:
        raise ProdGoError("release PR head/base changed")
    ids = re.findall(r"^Production decision:\s*#?([1-9][0-9]*)\s*$", view.get("body") or "", re.M)
    if len(ids) != 1:
        raise ProdGoError("release PR requires one Production decision: #<id> line")
    authorize(cfg, db, ids[0], project=project, sha=sha, operation="release")
