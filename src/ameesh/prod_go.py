# SPDX-License-Identifier: AGPL-3.0-only
"""#7726: signed, bounded production authorization; no prose heuristics."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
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


def _configured_location(cfg, project, *, repo=""):
    """The local checkout and remote of `project`, or None when unknown.

    An explicit `repo` is a checkout or a configured GitHub slug
    (`migrations.checkout_for`). Otherwise the project's release declaration
    is authoritative, then a radar checkout. A path that is not a local
    directory is never guessed."""
    from . import migrations, radar, release_cutoff
    if repo:
        if os.path.isdir(repo):
            return os.path.abspath(repo), "origin"
        checkout = migrations.checkout_for(repo, cfg)
        if checkout:
            return checkout, "origin"
    if cfg is None:
        return None
    try:
        entry = release_cutoff.projects(cfg).get(project)
    except Exception:  # noqa: BLE001 — no release block is not a repo error here
        entry = None
    if entry is not None and os.path.isdir(getattr(entry, "repo", "")):
        return entry.repo, getattr(entry, "remote", "origin") or "origin"
    try:
        entry = radar.settings_of(cfg).projects.get(project)
    except Exception:  # noqa: BLE001 — no radar block is not an error here
        entry = None
    if entry is not None:
        path = str(getattr(entry, "repo", "") or "")
        if path and os.path.isdir(path):
            return path, "origin"
    return None


def _production_branch(cfg, project):
    """The compiled production branch of `project`, or "" when none."""
    document = mechanics.configured(cfg)
    getter = getattr(document, "production_branch", None)
    if not callable(getter):
        return ""
    return getter(project) or ""


def production_commit(repo, remote, branch, *, fetch=False):
    """The published commit of the production branch, never a guessed ref."""
    from . import release_cutoff as rc
    if fetch:
        try:
            rc.fetch(repo, remote, branch)
        except Exception:  # noqa: BLE001 — a tracking ref may already be current
            pass
    for ref in ("refs/remotes/%s/%s" % (remote, branch),
                "refs/heads/%s" % branch, branch):
        proc = rc._git(repo, "rev-parse", "--verify", "%s^{commit}" % ref)
        if proc.returncode == 0 and (proc.stdout or "").strip():
            return proc.stdout.strip()
    raise ProdGoError("production branch %s is unreadable in %s" % (branch, repo))


def check_production_ancestor(repo, remote, branch, sha, *, fetch=False):
    """Refuse a production head that does not contain the production branch."""
    from . import release_cutoff as rc
    prod = production_commit(repo, remote, branch, fetch=fetch)
    if not rc.is_ancestor(repo, prod, sha):
        raise ProdGoError(
            "production branch %s (%s) is not an ancestor of release head %s"
            % (branch, prod[:12], str(sha)[:12]))
    return prod


def require_release_ancestry(cfg, project, sha, *, repo="", fetch=True):
    """#11806: check the production branch before any prod-go is deposited.

    Projects without a production branch (or without a configured local
    checkout) are left untouched; a configured checkout must prove ancestry."""
    location = _configured_location(cfg, project, repo=repo)
    if location is None:
        return None
    branch = _production_branch(cfg, project)
    if not branch:
        return None
    path, remote = location
    return check_production_ancestor(path, remote, branch, sha, fetch=fetch)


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
    require_release_ancestry(cfg, rule["project"], rule["sha"])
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


def require_unlocked(view, *, now=None):
    """Called under the supersession row locks too; no replacement in-window."""
    rule = (parse(view.get("question"), view.get("options") or ())
            or parse_op(view.get("question")))
    now = time.time() if now is None else now
    if rule and view.get("state") == "answered" and now < rule["until"]:
        raise ProdGoError("prod-go/1 decision #%s cannot be withdrawn or replaced before until; cancel the production run and hold prod-deploy" % view.get("id"))


def export_proof(cfg, db, decision_id, *, now=None):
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


def authorize(cfg, db, decision_id, *, project, sha, operation, now=None,
              repo=""):
    proof = export_proof(cfg, db, decision_id, now=now)
    view = proof["decision"]
    rule = parse(view["question"], view["options"])
    if rule["project"] != project:
        raise ProdGoError("production decision project/SHA differs from target")
    # #11806: every production operation, migrations included, starts only on
    # a head that contains the production branch; the release merge would
    # otherwise be refused after the migrations ran.
    require_release_ancestry(cfg, project, sha, repo=repo)
    if rule["sha"] != sha:
        # #11806: a pinned-main merge can move the release head without
        # changing the signed tree (release-pr-proof compares trees too).
        location = _configured_location(cfg, project, repo=repo)
        if location is None:
            raise ProdGoError("production decision project/SHA differs from target")
        from . import release_cutoff as rc
        if not rc.same_tree(location[0], rule["sha"], sha):
            raise ProdGoError("production decision target tree differs from the signed SHA")
    if operation not in rule["allowed"] or view["answer"].get("option") not in rule["allowed"][operation]:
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
