# SPDX-License-Identifier: AGPL-3.0-only
"""#4256/#9833: validation routes, deadlines, external evidence and private facts.

The mailbox remains the decision's single-winner register. Audit data never
enters work notes, threads, runner logs or the mediated executor contract.

#9833 adds two capabilities on top of the one-step escalation of #4256:

* an ordered route of N steps, each with its own deadline (the ``after``
  duration of a configured entry, or one business day);
* a strict, read-only external predicate (GitHub label or approval comment)
  evaluated by the runner sweep, which can close a pending decision once with
  its evidence URL. A late contradictory proof becomes a typed follow-up,
  never a silent replacement.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
import time
from zoneinfo import ZoneInfo

from . import storage

LOGGER = logging.getLogger(__name__)

#: #9833: a route is a bounded ordered list; a step cannot wait longer than this.
MAX_ROUTE_STEPS = 10
MAX_STEP_AFTER_S = 30 * 86400.0
#: #9833: after a human closure, contradictory external evidence is watched for
#: this long; past it, the evidence is not polled and a new decision is needed.
EXTERNAL_LATE_WINDOW_S = 30 * 86400.0
#: #9833: a comment predicate inspects at most this many pages of 100 comments.
MAX_COMMENT_PAGES = 5

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
EXTERNAL_KEYS = frozenset({"connector", "kind", "repo", "issue", "label",
                           "author", "marker", "option"})
EXTERNAL_LABEL_KEYS = frozenset({"connector", "kind", "repo", "issue", "label", "option"})
EXTERNAL_COMMENT_KEYS = frozenset({"connector", "kind", "repo", "issue", "author",
                                   "marker", "option"})


def business_due(now, timezone):
    """One business day at the same local wall time, skipping weekends."""
    local = dt.datetime.fromtimestamp(float(now), ZoneInfo(timezone))
    due = local + dt.timedelta(days=1)
    while due.weekday() >= 5:
        due += dt.timedelta(days=1)
    return due.timestamp()


def _after_seconds(node, index):
    """A configured step's own delay; the first step's deadline is ``--by``."""
    value = node.get("after")
    if value is None:
        return None
    if index == 0:
        raise ValueError("the first validation route step's deadline comes from --by, "
                         "not from after")
    from . import stagnation
    try:
        seconds = float(stagnation.parse_duration(value))
    except stagnation.StaleError as exc:
        raise ValueError("validation route step %d: %s" % (index + 1, exc)) from exc
    if not 0 < seconds <= MAX_STEP_AFTER_S:
        raise ValueError("validation route step %d: after must be a positive duration "
                         "of at most 30 days" % (index + 1))
    return seconds


def routing(cfg, project, domain, owner):
    """Snapshot only declared authority; an absent substitute goes to owner.

    #9833: each entry may declare ``after`` (a duration after the previous
    step's deadline); without it the step gets one business day. A route of
    one step keeps the #4256 behaviour (owner fallback); a route of N >= 2 is
    exactly those N steps.
    """
    entry = getattr(cfg, "project_planning", {}).get(project, {})
    if not isinstance(entry, dict):
        raise ValueError("invalid project_planning entry")
    settings = entry.get("validations", {})
    if not isinstance(settings, dict) or not isinstance(settings.get("domains", {}), dict):
        raise ValueError("invalid validation authority configuration")
    if settings.get("domains") and not settings.get("owner"):
        raise ValueError("validation domain routes require an explicit mesh owner")
    ZoneInfo(settings.get("owner_timezone", settings.get("timezone", "UTC")))
    recipient = owner
    owner = settings.get("owner") or owner
    if not owner:
        raise ValueError("validation needs an explicit owner in project_planning")
    domain_route = settings.get("domains", {}).get(domain, [])
    if not isinstance(domain_route, list):
        raise ValueError("validation domain route must be an ordered list")
    if len(domain_route) > MAX_ROUTE_STEPS:
        raise ValueError("validation domain route has at most %d steps" % MAX_ROUTE_STEPS)
    nodes = []
    for index, node in enumerate(domain_route):
        if not isinstance(node, dict) or not str(node.get("human", "")).startswith("human:"):
            raise ValueError("validation route needs human identities")
        zone = node.get("timezone") or (
            settings.get("owner_timezone", settings.get("timezone", "UTC"))
            if node["human"] == owner else settings.get("timezone", "UTC"))
        ZoneInfo(zone)
        if node["human"] in {n["human"] for n in nodes}:
            raise ValueError("duplicate validation authority")
        parsed = {"human": node["human"], "timezone": zone}
        after_s = _after_seconds(node, index)
        if after_s is not None:
            parsed["after_s"] = after_s
        nodes.append(parsed)
    if not nodes:
        zone = (settings.get("owner_timezone", settings.get("timezone", "UTC"))
                if recipient == owner else settings.get("timezone", "UTC"))
        nodes = [{"human": recipient, "timezone": zone}]
    ZoneInfo(nodes[0]["timezone"])
    if not str(owner).startswith("human:"):
        raise ValueError("validation owner must be a human identity")
    # A route of one step keeps the historical owner fallback/reminder
    # (#4256, amended: the owner is reminded to name a substitute when they
    # already are the validator). A route of N >= 2 is exactly those steps and
    # stops after the last one.
    total = len(nodes) if len(nodes) > 1 else 2
    return {"domain": domain, "nodes": nodes, "owner": owner,
            "owner_timezone": settings.get("owner_timezone", settings.get("timezone", "UTC")),
            "step": 0, "total": total,
            "solicited": [nodes[0]["human"]], "current": nodes[0]["human"]}


def _route_state(route):
    """Read a new (#9833) or legacy (#4256) routing snapshot.

    Legacy rows carry only ``nodes``/``owner`` and an optional
    ``escalated_to``; they are read as one escalation, exactly as before.
    """
    nodes = [n for n in (route.get("nodes") or [])
             if isinstance(n, dict) and str(n.get("human", "")).startswith("human:")]
    owner = route.get("owner")
    owner_tz = route.get("owner_timezone") or (nodes[0]["timezone"] if nodes else "UTC")
    escalated = route.get("escalated_to")
    step = route.get("step")
    legacy = step is None
    if legacy:
        step = 1 if escalated else 0
        if len(nodes) > 1:
            total = len(nodes)
        else:
            total = 2
        solicited = [n["human"] for n in nodes[:1]]
        if escalated and escalated not in solicited:
            solicited.append(escalated)
    else:
        try:
            step = int(step)
        except (TypeError, ValueError):
            step = 0
        try:
            total = int(route.get("total"))
        except (TypeError, ValueError):
            total = len(nodes) if len(nodes) > 1 else 2
        solicited = [str(p) for p in (route.get("solicited") or []) if p]
        if not solicited and nodes:
            solicited = [nodes[0]["human"]]
        if escalated and escalated not in solicited:
            solicited = solicited[:max(1, step)] + [escalated]
    dues = []
    for value in route.get("dues") or []:
        try:
            dues.append(float(value))
        except (TypeError, ValueError):
            dues.append(None)
    dues = (dues + [None] * len(solicited))[:len(solicited)]
    steps = list(nodes)
    if total > len(steps) and owner:
        # The historical fallback: the configured owner names a substitute,
        # or is reminded to name one when they already are the validator.
        steps.append({"human": owner, "timezone": owner_tz, "substitute": True})
    total = max(1, min(total, len(steps))) if steps else 1
    return {"nodes": nodes, "owner": owner, "owner_timezone": owner_tz,
            "steps": steps, "step": max(0, min(step, total - 1)), "total": total,
            "solicited": solicited, "dues": dues}


def _step_due(state, human, view_due):
    """The deadline of the step ``human`` was solicited for, or the view's."""
    try:
        index = state["solicited"].index(human)
    except ValueError:
        return None
    dues = state.get("dues") or []
    if index < len(dues) and dues[index] is not None:
        return float(dues[index])
    return float(view_due)


def stamp(ts, timezone):
    return dt.datetime.fromtimestamp(float(ts), ZoneInfo(timezone)).isoformat()


def metadata(route, *, due, defaulted, links):
    zone = route["nodes"][0]["timezone"]
    return {"domain": route["domain"], "timezone": zone, "due_local": stamp(due, zone),
            "defaulted": defaulted, "links": list(dict.fromkeys(links)),
            "step": 0, "steps": route.get("total", 1)}


def register(db, decision_id, route, *, now, due, defaulted, links):
    store = storage.of(db).decisions
    snapshot = dict(route)
    snapshot["dues"] = [round(float(due), 3)]
    store.validation_register(decision_id, routing=snapshot)
    store.validation_event(decision_id, person=route["nodes"][0]["human"],
                           kind="requested", now=now,
                           facts={"due_ts": due, "defaulted": defaulted, "links": links},
                           event_key="requested")


def can_answer(db, decision_id, human):
    route = storage.of(db).decisions.validation_route(decision_id)
    if not route:
        return False
    # Only a step actually solicited can answer; a route node that was never
    # reached is not an authority.
    state = _route_state(route)
    return human in state["solicited"]


def _next_step(state, due):
    """The next route step and its deadline, or ``(None, None)`` at the end.

    A configured step's deadline is the previous deadline plus its ``after``
    duration, or one business day in its timezone. The owner fallback/reminder
    of a one-step route keeps the historical deadline (the request is already
    overdue when it reaches them) and asks them to name a substitute.
    """
    index = state["step"] + 1
    if index >= len(state["steps"]):
        return None, None
    target = state["steps"][index]
    if target.get("substitute"):
        target = dict(target)
        target["needs_substitute"] = True
        return target, float(due)
    after_s = target.get("after_s")
    next_due = (float(due) + float(after_s) if after_s
                else business_due(due, target["timezone"]))
    return target, next_due


def sweep(cfg, db, *, now=None):
    """Atomic row-lock transitions; racing hosts or answers cannot duplicate."""
    from . import decisions
    now = time.time() if now is None else float(now)
    if storage.is_remote(db):
        return []
    changed = _sweep_routes(decisions, db, now=now)
    changed.extend(_sweep_external(cfg, decisions, db, now=now))
    return changed


def _sweep_routes(decisions, db, *, now):
    changed = []
    for view in storage.of(db).decisions.validation_due(now=now):
        try:
            with db.transaction() as tx:
                store = storage.of(tx).decisions
                row = store.validation_lock(view["id"])
                if not row or row.get("closed_ts") is not None:
                    continue
                decision = decisions._payload(row)
                if not decision.get("due_ts"):
                    continue
                if float(decision["due_ts"]) > now:
                    continue
                route = store.validation_route(view["id"])
                if not route:
                    continue
                state = _route_state(route)
                current = state["steps"][state["step"]] if state["steps"] else None
                old_due = float(decision["due_ts"])
                target, next_due = _next_step(state, old_due)
                if target is None:
                    # Last step: nothing follows. The route never skips a step
                    # to reach the owner when it has N >= 2 configured steps.
                    continue
                step = state["step"] + 1
                same_person = target["human"] == (current or {}).get("human")
                status = ("needs_substitute" if target.get("substitute") and same_person
                          else "escalated")
                decision["validation"]["timezone"] = target["timezone"]
                decision["validation"]["due_local"] = stamp(next_due, target["timezone"])
                decision["validation"]["status"] = status
                decision["validation"]["step"] = step
                decision["validation"]["steps"] = state["total"]
                decision["due_ts"] = round(float(next_due), 3)
                if target.get("needs_substitute"):
                    decision["question"] += "\nPlease name an authorized substitute."
                body = decisions.request_text(decision, requester=row["sender"],
                                              owner=target["human"], decision_id=view["id"])
                solicited = list(dict.fromkeys(state["solicited"] + [target["human"]]))
                dues = list(state.get("dues") or [])
                previous_due = float(state["dues"][state["step"]]
                                     if state["step"] < len(state.get("dues") or [])
                                     and state["dues"][state["step"]] is not None
                                     else old_due)
                while len(dues) < len(state["solicited"]):
                    dues.append(previous_due)
                dues = dues[:len(state["solicited"])] + [round(float(next_due), 3)]
                store.validation_escalate(
                    view["id"], recipient=target["human"], decision=decision, body=body,
                    now=now,
                    routing_update={"step": step, "total": state["total"],
                                    "current": target["human"],
                                    "solicited": solicited, "dues": dues,
                                    "escalated_to": target["human"]})
                store.validation_event(
                    view["id"], person=target["human"], kind="requested", now=now,
                    facts={"due_ts": decision["due_ts"],
                           "escalated_from": (current or {}).get("human"),
                           "requested_ts": now, "step": step},
                    event_key="escalation_requested:%d" % step)
                store.validation_event(
                    view["id"], person=(current or {}).get("human") or state["owner"],
                    kind="missed", now=now, event_key="missed:%d" % state["step"],
                    facts={"requested_ts": row["created_ts"],
                           "due_ts": decision["due_ts"],
                           "escalated_to": target["human"],
                           "needs_substitute": bool(target.get("needs_substitute")),
                           "step": state["step"]})
                changed.append({"id": view["id"], "status": status})
        except Exception as exc:
            # Keep this decision retryable; isolate its rollback and continue.
            # Exception strings can contain private payload/routing details.
            LOGGER.warning("validation decision #%s could not escalate (%s)",
                           view["id"], type(exc).__name__)
    return changed


def response(db, view, *, human, text, now):
    """Record factual replies; idempotent even on a retried CLI command."""
    route = storage.of(db).decisions.validation_route(view["id"])
    if not route:
        return
    state = _route_state(route)
    step_due = _step_due(state, human, view["due_ts"])
    # A validator answers late on their OWN step, even when a later step is
    # still within its own deadline.
    late = step_due is not None and float(now) >= float(step_due)
    kind = "late_response" if late else "response"
    digest = hashlib.sha256((human + "\0" + text).encode()).hexdigest()
    storage.of(db).decisions.validation_event(
        view["id"], person=human, kind=kind, now=now,
        facts={"text": text, "due_ts": step_due if step_due is not None else view["due_ts"]},
        event_key="response:" + digest)
    if human != state["solicited"][0] and (view.get("answer") or {}).get("by") == human:
        storage.of(db).decisions.validation_event(
            view["id"], person=state["solicited"][0], kind="resolved", now=now,
            facts={"answered_by": human}, event_key="resolved")


def withdrawn(db, view, *, by, now):
    """#4542: a withdrawal is the outcome of every journalled request."""
    route = storage.of(db).decisions.validation_route(view["id"])
    if not route:
        return
    state = _route_state(route)
    people = list(state["solicited"])
    for person in dict.fromkeys(p for p in people if p):
        storage.of(db).decisions.validation_event(
            view["id"], person=person, kind="withdrawn", now=now,
            facts={"requested_ts": view["created_ts"], "due_ts": view["due_ts"],
                   "withdrawn_by": by}, event_key="withdrawn:" + person)


def history(cfg, db, *, person, key_path, signer):
    """Owner key possession and a non-agent session are both required."""
    from . import authority, decisions, signing
    decisions.answering_human(cfg, db)
    if storage.is_remote(db):
        raise decisions.DecisionError("validation history is owner-only")
    info = authority.key_info(db, signer)
    if not info or info.get("key_role") != "owner" or info.get("key_revoked_ts"):
        raise decisions.DecisionError("validation history requires a live owner key")
    try:
        seed = signing.read_private(key_path)
        public = signing.check_public_key(authority.unb64(info["public_key"]))
    except (OSError, ValueError) as exc:
        raise decisions.DecisionError("cannot read validation history owner key") from exc
    challenge = authority.canonical("validation-history", {"person": person, "signer": signer})
    if not signing.verify(public, challenge, signing.sign(seed, challenge)):
        raise decisions.DecisionError("validation history requires the owner's key")
    return storage.of(db).decisions.validation_history(person=person)


# --------------------------------------------------------------------------
# #9833: external evidence (a strict, read-only GitHub predicate)
# --------------------------------------------------------------------------

def external_policy(cfg, project):
    """The project's opt-in for external evidence, and its optional repo list.

    Absent or false means refused. ``true`` enables every repository; an
    object enables it and may restrict the admitted ``owner/name`` repos.
    """
    entry = getattr(cfg, "project_planning", {}).get(project, {})
    if not isinstance(entry, dict):
        return {"enabled": False, "repos": []}
    settings = entry.get("validations", {})
    if not isinstance(settings, dict):
        return {"enabled": False, "repos": []}
    raw = settings.get("external_evidence", False)
    if raw is True:
        return {"enabled": True, "repos": []}
    if raw is False or raw is None:
        return {"enabled": False, "repos": []}
    if not isinstance(raw, dict):
        raise ValueError("external_evidence must be true or an object")
    unknown = set(raw) - {"enabled", "repos"}
    if unknown:
        raise ValueError("external_evidence carries unknown field(s): %s"
                         % ", ".join(sorted(unknown)))
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("external_evidence.enabled must be a boolean")
    repos = raw.get("repos", [])
    if not isinstance(repos, list) or any(
            not isinstance(repo, str) or not REPO_RE.match(repo) for repo in repos):
        raise ValueError("external_evidence.repos must be a list of owner/name repositories")
    if len(repos) > 20:
        raise ValueError("external_evidence.repos has at most 20 repositories")
    return {"enabled": enabled, "repos": [repo.lower() for repo in repos]}


def _clean_text(value, *, what, limit, allow_space=True):
    if not isinstance(value, str):
        raise ValueError("%s must be a string" % what)
    text = value.strip()
    if not text:
        raise ValueError("%s must not be empty" % what)
    if len(text) > limit:
        raise ValueError("%s is too long (%d characters at most)" % (what, limit))
    if any(ord(ch) < 32 or 0x7f <= ord(ch) <= 0x9f for ch in text):
        raise ValueError("%s carries a control character" % what)
    if not allow_space and any(ch.isspace() for ch in text):
        raise ValueError("%s carries whitespace" % what)
    return text


def parse_external(spec, *, option_keys=(), policy=None):
    """Validate and normalise one external predicate; ``ValueError`` if refused.

    Only the fixed GitHub connector and the two read-only kinds are admitted;
    the predicate has no field for a URL, a command, a regular expression or
    a credential. Unknown keys are refused, not ignored.
    """
    if not isinstance(spec, dict):
        raise ValueError("external evidence must be a JSON object")
    unknown = set(spec) - EXTERNAL_KEYS
    if unknown:
        raise ValueError("external evidence carries unknown field(s): %s"
                         % ", ".join(sorted(unknown)))
    if policy is None or not policy.get("enabled"):
        raise ValueError("external evidence is not enabled for this project")
    connector = str(spec.get("connector") or "").strip().lower()
    if connector != "github":
        raise ValueError("external evidence connector must be github")
    kind = str(spec.get("kind") or "").strip().lower()
    if kind not in ("label", "comment"):
        raise ValueError("external evidence kind must be label or comment")
    allowed = EXTERNAL_LABEL_KEYS if kind == "label" else EXTERNAL_COMMENT_KEYS
    unknown = set(spec) - allowed
    if unknown:
        raise ValueError("external evidence %s carries field(s) not admitted for that "
                         "kind: %s" % (kind, ", ".join(sorted(unknown))))
    repo = _clean_text(spec.get("repo"), what="repo", limit=200, allow_space=False)
    if not REPO_RE.match(repo):
        raise ValueError("repo must be owner/name")
    if policy.get("repos") and repo.lower() not in policy["repos"]:
        raise ValueError("repo %s is not admitted by external_evidence.repos" % repo)
    issue = spec.get("issue")
    if type(issue) is not int or not 0 < issue <= 10 ** 12:
        raise ValueError("issue must be a positive integer")
    option = spec.get("option")
    if option is not None:
        option = _clean_text(option, what="option", limit=64, allow_space=False)
        if option not in option_keys:
            raise ValueError("option %s is not one of the request's options" % option)
    clean = {"connector": "github", "kind": kind, "repo": repo, "issue": int(issue)}
    if kind == "label":
        clean["label"] = _clean_text(spec.get("label"), what="label", limit=200)
    else:
        author = _clean_text(spec.get("author"), what="author", limit=39,
                             allow_space=False)
        if not GITHUB_LOGIN_RE.match(author):
            raise ValueError("author must be a GitHub login")
        marker = _clean_text(spec.get("marker"), what="marker", limit=120)
        if "\n" in marker or "\r" in marker:
            raise ValueError("marker must be a single line")
        clean["author"] = author
        clean["marker"] = marker
    if option is not None:
        clean["option"] = option
    return clean


def external_digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def external_text(spec):
    """The public description of a predicate, shown in the request and the view."""
    try:
        url = "https://github.com/%s/issues/%d" % (spec["repo"], int(spec["issue"]))
    except (KeyError, TypeError, ValueError):
        return "external evidence (unreadable predicate)"
    if spec.get("kind") == "label":
        what = "label `%s` present on %s" % (spec.get("label") or "?", url)
    elif spec.get("kind") == "comment":
        what = "approval comment by `%s` (line \"%s\") on %s" % (
            spec.get("author") or "?", spec.get("marker") or "?", url)
    else:
        return "external evidence on %s" % url
    if spec.get("option"):
        what += " — closes as option %s" % spec["option"]
    return what


def _evidence_result(*, true, url="", actor="", detail="", payload_digest="",
                     unavailable=""):
    return {"true": bool(true), "url": url, "actor": actor, "detail": detail,
            "payload_digest": payload_digest, "unavailable": unavailable}


def _github_payload_digest(value):
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False)
    except (TypeError, ValueError):
        encoded = str(value)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def evaluate_external(cfg, spec):
    """Read the predicate through the host's shared GitHub cache (#848/#860).

    Never raises: an unavailable provider is a factual result. The predicate
    is read-only and the caller journals only public identifiers and a digest
    of the evidence object, never a comment body.
    """
    from . import github_cli, plan_github
    repo, issue = spec["repo"], int(spec["issue"])
    try:
        if spec["kind"] == "label":
            data = github_cli.read_path(cfg, "/repos/%s/issues/%d" % (repo, issue))
            if not isinstance(data, dict) or not isinstance(data.get("labels", []), list):
                return _evidence_result(true=False, unavailable="invalid-response")
            label = str(spec["label"]).casefold()
            for item in data.get("labels") or []:
                name = str((item or {}).get("name") or "")
                if name.casefold() == label:
                    return _evidence_result(
                        true=True,
                        url=data.get("html_url") or
                        "https://github.com/%s/issues/%d" % (repo, issue),
                        actor="external:github:label:%s" % name,
                        detail="label `%s`" % name,
                        payload_digest=_github_payload_digest(item))
            return _evidence_result(true=False)
        author = str(spec["author"]).casefold()
        marker = str(spec["marker"]).casefold()
        for page in range(1, MAX_COMMENT_PAGES + 1):
            data = github_cli.read_path(
                cfg, "/repos/%s/issues/%d/comments?per_page=100&page=%d"
                % (repo, issue, page))
            if not isinstance(data, list):
                return _evidence_result(true=False, unavailable="invalid-response")
            for comment in data:
                if not isinstance(comment, dict):
                    continue
                login = str(((comment.get("user") or {}).get("login")) or "")
                if login.casefold() != author:
                    continue
                body = str(comment.get("body") or "")
                if any(line.strip().casefold() == marker for line in body.splitlines()):
                    return _evidence_result(
                        true=True,
                        url=comment.get("html_url") or
                        "https://github.com/%s/issues/%d" % (repo, issue),
                        actor="external:github:%s" % login,
                        detail="comment by `%s`" % login,
                        payload_digest=_github_payload_digest(comment))
            if len(data) < 100:
                break
        return _evidence_result(true=False)
    except plan_github.GithubRateLimited:
        return _evidence_result(true=False, unavailable="rate-limited")
    except plan_github.GithubError:
        return _evidence_result(true=False, unavailable="github-error")
    except (ValueError, TypeError, KeyError):
        return _evidence_result(true=False, unavailable="invalid-response")


def _checked_facts(spec, result, digest):
    facts = {"connector": "github", "kind": spec["kind"], "repo": spec["repo"],
             "issue": spec["issue"], "predicate_sha256": digest,
             "result": ("true" if result["true"] else
                        ("unavailable:%s" % result["unavailable"]
                         if result["unavailable"] else "false"))}
    if result["url"]:
        facts["evidence_url"] = result["url"]
    if result["detail"]:
        facts["detail"] = result["detail"]
    if result["payload_digest"]:
        facts["evidence_sha256"] = result["payload_digest"]
    return facts


def _journal_external(db, decision_id, spec, result, digest, now, *, kind, key_prefix,
                      daily=True):
    """One bounded audit row; never a work note, thread entry or log payload."""
    day = dt.datetime.fromtimestamp(float(now), dt.timezone.utc).strftime("%Y-%m-%d")
    key = ("%s:%s:%s" % (key_prefix, digest, day) if daily
           else "%s:%s" % (key_prefix, digest))
    try:
        return storage.of(db).decisions.validation_event(
            decision_id, person=result["actor"] or "external:github",
            kind=kind, now=now, facts=_checked_facts(spec, result, digest),
            event_key=key)
    except Exception as exc:  # noqa: BLE001 - the closure is not lost to a journal
        LOGGER.warning("external evidence audit for decision #%s failed (%s)",
                       decision_id, type(exc).__name__)
        return False


def _external_record(decision, spec, result, now, host):
    option = spec.get("option")
    label = next((o.get("label") for o in decision.get("options") or []
                  if o.get("key") == option), None)
    if spec["kind"] == "label":
        text = "External evidence: label `%s` present on %s" % (
            spec["label"], result["url"])
    else:
        text = "External evidence: approval comment by `%s` on %s" % (
            spec["author"], result["url"])
    return {"state": "answered", "answer": {
        "by": result["actor"], "channel": "external", "text": text,
        "option": option, "option_label": label, "ts": round(float(now), 3),
        "host": host,
        "evidence": {"connector": "github", "kind": spec["kind"],
                     "repo": spec["repo"], "issue": spec["issue"],
                     "url": result["url"], "detail": result["detail"],
                     "predicate_sha256": external_digest(spec),
                     "evidence_sha256": result["payload_digest"]}}}


def _sweep_external(cfg, decisions, db, *, now):
    changed = []
    store = storage.of(db).decisions
    for row in store.validation_external_pending():
        decision_id = int(row["id"])
        try:
            view = decisions.view_of(row, now)
            spec = view.get("external")
            if not isinstance(spec, dict):
                continue
            digest = external_digest(spec)
            result = evaluate_external(cfg, spec)
            _journal_external(db, decision_id, spec, result, digest, now,
                              kind="external_checked", key_prefix="external_checked")
            if not result["true"]:
                continue
            late_view = None
            after: list = []
            with db.transaction() as tx:
                tx_store = storage.of(tx).decisions
                locked = tx_store.validation_lock(decision_id)
                if not locked:
                    continue
                if locked.get("closed_ts") is not None:
                    late_view = decisions.view_of(locked, now)
                else:
                    current = decisions._payload(locked)
                    if current.get("state") != "pending":
                        continue
                    record = _external_record(current, spec, result, now, cfg.host)
                    closed = tx_store.close(decision_id, status="answered", record=record)
                    if closed is None:
                        continue
                    tx_store.validation_event(
                        decision_id, person=result["actor"], kind="external_closed",
                        now=now,
                        facts=_checked_facts(spec, result, digest),
                        event_key="external_closed:%s" % digest)
                    closed_view = decisions.view_of(closed, now)
                    decisions._release_lot(
                        tx, closed_view, actor="ameesh",
                        note="decision #%d closed by external evidence (%s): %s"
                             % (decision_id, result["actor"], result["url"]))
                    _message_id, warning = decisions.external_mail(
                        cfg, tx, closed_view, after=after)
                    if warning:
                        # The closure stands; the warning itself may quote a
                        # private payload, so the log keeps only the fact.
                        LOGGER.warning("decision #%s closed by external evidence; "
                                       "the reply mail was not delivered", decision_id)
                    changed.append({"id": decision_id, "status": "external"})
            for record in after:
                record(cfg, db)
            if late_view is not None and result["true"]:
                late_external(cfg, decisions, db, late_view, result=result, now=now)
        except Exception as exc:
            LOGGER.warning("external evidence for decision #%s failed (%s)",
                           decision_id, type(exc).__name__)
    # A contradictory proof can arrive after a human closed the decision; the
    # question is watched for a bounded window, one probe per day, and the
    # winner is never rewritten. Once the typed follow-up exists, there is
    # nothing left to probe.
    for row in store.validation_external_recent(
            since=now - EXTERNAL_LATE_WINDOW_S):
        decision_id = int(row["id"])
        try:
            view = decisions.view_of(row, now)
            spec = view.get("external")
            if not isinstance(spec, dict) or not spec.get("option"):
                continue
            digest = external_digest(spec)
            if store.validation_followup_id(
                    decision_id, response_key="external:" + digest):
                continue
            result = evaluate_external(cfg, spec)
            _journal_external(db, decision_id, spec, result, digest, now,
                              kind="external_probe", key_prefix="external_probe")
            if result["true"]:
                late_external(cfg, decisions, db, view, result=result, now=now)
        except Exception as exc:
            LOGGER.warning("late external evidence for decision #%s failed (%s)",
                           decision_id, type(exc).__name__)
    return changed


def late_external(cfg, decisions, db, view, *, result, now):
    """A proof observed after closure: journal it, or open one typed follow-up."""
    if not view.get("external"):
        return None
    spec = view["external"]
    digest = external_digest(spec)
    option = spec.get("option")
    answer = view.get("answer") or {}
    same = option is None or answer.get("option") == option
    if same:
        _journal_external(db, view["id"], spec, result, digest, now,
                          kind="external_agree", key_prefix="external_agree",
                          daily=False)
        return {"decision": view, "late_recorded": True, "relation": "agrees"}
    with db.transaction() as tx:
        store = storage.of(tx).decisions
        locked = store.validation_lock(view["id"])
        if not locked:
            return None
        response_key = "external:" + digest
        existing = store.validation_followup_id(view["id"], response_key=response_key)
        if existing:
            return {"decision": decisions.get(tx, view["id"], now),
                    "followup": existing, "relation": "contradicts", "replayed": True}
        try:
            with tx.transaction() as followup_tx:
                followup = decisions.ask(
                    cfg, followup_tx, requester=view["requester"], lot=str(view["lot"]),
                    question=("Conflicting late external evidence for decision #%s: "
                              "%s at %s" % (view["id"], external_text(spec),
                                            result["url"]))[:decisions.MAX_QUESTION],
                    options=["keep=Keep the recorded decision",
                             "revise=Reconsider the decision"],
                    needs_signature=view["needs_signature"],
                    domain=(view.get("validation") or {}).get("domain", "decision"),
                    issue_links=(view.get("validation") or {}).get("links") or (),
                    now=now)
        except decisions.DecisionError:
            store.validation_event(
                view["id"], person=result["actor"], kind="external_followup_pending",
                now=now,
                facts={"response_key": response_key, "relation": "contradicts",
                       "predicate_sha256": digest, "evidence_url": result["url"]},
                event_key="external_followup_pending:" + digest)
            return {"decision": decisions.get(tx, view["id"], now),
                    "late_recorded": True, "followup_pending": True,
                    "relation": "contradicts", "replayed": False}
        store.validation_followup(view["id"], followup_id=followup["id"],
                                  response_key=response_key)
        return {"decision": decisions.get(tx, view["id"], now),
                "followup": followup["id"], "relation": "contradicts", "replayed": False}


def main(cfg, argv):
    from . import decisions
    parser = argparse.ArgumentParser(prog="ameesh decide validation-history")
    parser.add_argument("--person", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--as", dest="signer", required=True)
    args = parser.parse_args(argv)
    db = decisions._open(cfg)
    try:
        print(json.dumps(history(cfg, db, person=args.person, key_path=args.key,
                                 signer=args.signer), ensure_ascii=False))
    finally:
        db.close()
    return 0


def late_response(cfg, db, view, *, human, text, option, now):
    """A closed winner is immutable. One typed follow-up carries a contradiction."""
    from . import decisions
    if view["state"] != "answered" or not view.get("validation"):
        return None
    route = storage.of(db).decisions.validation_route(view["id"])
    if not route:
        return None
    state = _route_state(route)
    step_due = _step_due(state, human, view["due_ts"])
    # Late means late on the answerer's own step, even when the next step's
    # deadline has not passed yet.
    if step_due is None or now < step_due:
        return None
    answer = view.get("answer") or {}
    same = (answer.get("option") == option if option is not None
            else answer.get("text") == text)
    # The factual reply must survive a refused follow-up (closed lot,
    # invalid routing, etc.). Retrying remains safe through the event key.
    with db.transaction() as tx:
        storage.of(tx).decisions.validation_lock(view["id"])
        response(tx, view, human=human, text=text, now=now)
    with db.transaction() as tx:
        store = storage.of(tx).decisions
        store.validation_lock(view["id"])
        if same:
            if answer.get("by") != human:
                return {"decision": view, "late_recorded": True, "replayed": False}
            return None
        response_key = hashlib.sha256((human + "\0" + text).encode()).hexdigest()
        existing = store.validation_followup_id(view["id"], response_key=response_key)
        if existing:
            return {"decision": decisions.get(tx, view["id"], now),
                    "followup": existing, "relation": "contradicts", "replayed": True}
        try:
            # ask may write before refusing: isolate those writes as well.
            with tx.transaction() as followup_tx:
                followup = decisions.ask(
                    cfg, followup_tx, requester=view["requester"], lot=str(view["lot"]),
                    question=("Conflicting late response to decision #%s: %s" %
                              (view["id"], text))[:decisions.MAX_QUESTION],
                    options=["keep=Keep the recorded decision", "revise=Reconsider the decision"],
                    needs_signature=view["needs_signature"],
                    domain=view["validation"]["domain"],
                    issue_links=view["validation"]["links"], now=now)
        except decisions.DecisionError:
            store.validation_event(
                view["id"], person=human, kind="followup_pending", now=now,
                facts={"response_key": response_key, "relation": "contradicts"},
                event_key="followup_pending:" + response_key)
            return {"decision": decisions.get(tx, view["id"], now),
                    "late_recorded": True, "followup_pending": True,
                    "relation": "contradicts", "replayed": False}
        store.validation_followup(view["id"], followup_id=followup["id"], response_key=response_key)
        return {"decision": decisions.get(tx, view["id"], now),
                "followup": followup["id"], "relation": "contradicts", "replayed": False}
