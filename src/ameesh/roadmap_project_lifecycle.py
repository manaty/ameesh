# SPDX-License-Identifier: AGPL-3.0-only
"""Decisions and observations about a roadmap Project.

The caller supplies the authenticated actor. The project row serializes canon
sync and decisions. Each event contains the accepted changes and is itself the
durable state, so no separate projection can diverge on failure or retry.
"""
from __future__ import annotations

from datetime import date as calendar_date
import re

from . import agent_names, roadmap_signed
from .storage.postgres import roadmap_project_lifecycle as store


class LifecycleError(ValueError):
    """A malformed, unauthorized or conflicting project operation."""


_TRANSITIONS = {
    "engage": ({"proposed"}, "engaged"),
    "suspend": ({"engaged"}, "suspended"),
    "resume": ({"suspended"}, "engaged"),
    "abandon": ({"proposed", "engaged", "suspended"}, "abandoned"),
    "deliver": ({"engaged"}, "delivered"),
    "reopen": ({"delivered"}, "engaged"),
}
_DATE_OPERATIONS = {"propose-target", "accept-target", "revise-forecast"}
_OBSERVATIONS = {"observe", "distribute", "propose-target"}
_VERSION_ROLES = {"target-version": "targeted", "distribute": "distributed",
                  "deliver": "accepted"}


def _fields(data, required=(), optional=()):
    if not isinstance(data, dict):
        raise LifecycleError("expected a JSON object")
    missing = set(required) - data.keys()
    extra = data.keys() - set(required) - set(optional)
    if missing or extra:
        raise LifecycleError("missing fields %s, unexpected fields %s" %
                             (sorted(missing), sorted(extra)))


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise LifecycleError("%s must be a nonempty string" % name)
    return value


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise LifecycleError("expected a calendar day (YYYY-MM-DD)")
    try:
        calendar_date.fromisoformat(value)
    except ValueError as exc:
        raise LifecycleError("invalid calendar day") from exc
    return value


def _period(value):
    if not isinstance(value, dict):
        raise LifecycleError("target or forecast requires a date precision")
    precision = value.get("precision")
    if precision == "unknown":
        _fields(value, ["precision"])
    elif precision == "window":
        _fields(value, ["precision", "start", "end"])
        if _day(value["end"]) < _day(value["start"]):
            raise LifecycleError("window ends before it starts")
    elif precision in ("month", "day"):
        _fields(value, ["precision", "value"])
        text = _text(value["value"], "date value")
        _day(text + "-01" if precision == "month" else text)
    else:
        raise LifecycleError("date precision must be day, month, window or unknown")
    return value


def _ref(value):
    _fields(value, ["kind", "ref"], ["revision"])
    if value["kind"] not in ("document", "issue", "decision", "evidence"):
        raise LifecycleError("unknown project reference kind")
    _text(value["ref"], "reference")
    if "revision" in value:
        _text(value["revision"], "reference revision")
    return value


def _reason(reason):
    return _text(reason, "reason for change")


class _View:
    """Fold only recorded changes. The journal remains the source of truth."""

    def __init__(self, history):
        self.history = history
        self.state = "proposed"
        self.next_milestone = None
        self.delivery_milestone = None
        self.delivery = None
        self.last_verified = None
        self.milestones = {}
        self.versions = {role: {} for role in _VERSION_ROLES.values()}
        self.proposals = {}
        for event in history:
            if event["operation"] == "propose-target":
                self.proposals[event["decision_id"]] = event
            change = event["after"]
            for key in ("state", "next_milestone", "delivery_milestone", "delivery"):
                if key in change:
                    setattr(self, key, change[key])
            if "milestone" in change:
                milestone = change["milestone"]
                self.milestones[milestone["id"]] = milestone
            if "observation" in change:
                ident = event["data"]["milestone"]
                self.milestones[ident] = dict(self.milestones[ident], actual=change["observation"])
            if "product_version" in change:
                record = change["product_version"]
                role = _VERSION_ROLES[event["operation"]]
                self.versions[role][(record["product"], record.get("platform"))] = record
            if event["operation"] in ("observe", "deliver", "distribute"):
                day = event["data"]["date"]
                if self.last_verified is None or day > self.last_verified:
                    self.last_verified = day

    def as_dict(self):
        return {"state": self.state, "version": len(self.history),
                "milestones": list(self.milestones.values()),
                "next_milestone": self.next_milestone, "delivery_milestone": self.delivery_milestone,
                "delivery": self.delivery, "last_verified": self.last_verified,
                "versions": {role: list(rows.values()) for role, rows in self.versions.items()},
                "history": self.history}

    def milestone(self, ident):
        _text(ident, "milestone ID")
        if ident not in self.milestones:
            raise LifecycleError("unknown milestone %s" % ident)
        return self.milestones[ident]


def read(db, project_id):
    """Read the journal and its projection from one database snapshot."""
    return _View(store.history(db, project_id)).as_dict()


def _milestone_change(view, data):
    _fields(data, ["id", "title", "kind"], ["scope"])
    for key, value in data.items():
        _text(value, key)
    if data["id"] in view.milestones:
        raise LifecycleError("milestone ID is already defined")
    return ({"milestone": None},
            {"milestone": dict(data, scope=data.get("scope"), initial_target=None, forecast=None, actual=None)})


def _designate(view, data, reason):
    _fields(data, optional=["next_milestone", "delivery_milestone"])
    if not data:
        raise LifecycleError("choose the next or the delivery milestone")
    before = {field: getattr(view, field) for field in data}
    for field, ident in data.items():
        if ident is not None:
            view.milestone(ident)
        if before[field] is not None and before[field] != ident:
            _reason(reason)
    return before, data


def _schedule(view, operation, data, revision, reason):
    _fields(data, ["milestone"], ["date", "proposal"])
    previous = view.milestone(data["milestone"])
    if ("date" in data) == ("proposal" in data):
        raise LifecycleError("provide either a date or the ID of a proposal")
    if "proposal" in data:
        proposal = view.proposals.get(_text(data["proposal"], "proposal ID"))
        if (operation == "propose-target" or proposal is None or proposal["revision"] != revision
                or proposal["data"]["milestone"] != previous["id"]):
            raise LifecycleError("expected a proposal for this milestone and revision")
        period = _period(proposal["data"]["date"])
    else:
        period = _period(data["date"])
    if operation == "propose-target":
        return {}, {}
    updated = dict(previous)
    if operation == "accept-target":
        if previous["initial_target"] is not None:
            raise LifecycleError("initial target already accepted, use revise-forecast")
        updated["initial_target"] = period
        if previous["forecast"] is None:
            updated["forecast"] = period
    else:
        _reason(reason)
        updated["forecast"] = period
    return {"milestone": previous}, {"milestone": updated}


def _observed(data):
    return {"date": _day(data["date"]), "proof": _ref(data["proof"])}


def _version(view, operation, data, reason):
    record = {key: _text(data[key], key) for key in ("product", "version", "platform") if key in data}
    if "date" in data:
        record.update(_observed(data))
    key = (record["product"], record.get("platform"))
    previous = view.versions[_VERSION_ROLES[operation]].get(key)
    if operation == "target-version" and previous and previous["version"] != record["version"]:
        _reason(reason)
    before = {} if operation == "distribute" else {"product_version": previous}
    return before, {"product_version": record}


def _transition(view, operation, data, definition, reason):
    origins, target = _TRANSITIONS[operation]
    if view.state not in origins:
        raise LifecycleError("cannot %s project in state %s" % (operation, view.state))
    before, after = {"state": view.state}, {"state": target}
    if operation in ("suspend", "resume", "abandon", "reopen"):
        _reason(reason)
    if operation != "deliver":
        _fields(data)
        return before, after
    _fields(data, ["date", "proof"], ["product", "version", "platform"])
    observed = _observed(data)
    before["delivery"] = view.delivery
    after["delivery"] = dict(observed, criterion=definition["acceptance_criterion"])
    if view.delivery_milestone:
        previous = view.milestone(view.delivery_milestone)
        before["milestone"] = previous
        after["milestone"] = dict(previous, actual=observed)
    if {"product", "platform", "version"} & data.keys():
        if not {"product", "version"} <= data.keys():
            raise LifecycleError("an accepted product version needs product and version")
        old, new = _version(view, operation, data, reason)
        before.update(old)
        after.update(new)
    return before, after


def _changes(view, operation, data, revision, definition, reason):
    if operation in _TRANSITIONS:
        return _transition(view, operation, data, definition, reason)
    if operation == "milestone":
        return _milestone_change(view, data)
    if operation == "designate":
        return _designate(view, data, reason)
    if operation in _DATE_OPERATIONS:
        return _schedule(view, operation, data, revision, reason)
    if operation == "observe":
        _fields(data, ["milestone", "date", "proof"], ["outcome"])
        view.milestone(data["milestone"])
        actual = _observed(data)
        if "outcome" in data:
            actual["outcome"] = _text(data["outcome"], "outcome")
        return {}, {"observation": actual}
    if operation == "target-version":
        _fields(data, ["product", "version"], ["platform"])
        return _version(view, operation, data, reason)
    if operation == "distribute":
        _fields(data, ["product", "version", "platform", "date", "proof"])
        return _version(view, operation, data, reason)
    raise LifecycleError("unknown project operation %s" % operation)


def _same_agent(db, recorded, actor):
    """#9655 : the journal keeps the spelling of its time; a rename keeps the author."""
    return recorded == actor or (
        agent_names.resolve(recorded, db=db, operation="roadmap.project.replay")
        == agent_names.resolve(actor, db=db, operation="roadmap.project.replay"))


def apply(db, project_id, *, actor, revision, expected_version, decision_id, operation, data,
          source, reason=None, signed_decision=None):
    """Append one decision, or return the original receipt on identical retry.

    A date delegate (`delegates.dates`) other than the responsible human makes
    `accept-target` or `revise-forecast` effective only with `signed_decision`:
    an owner-signed decision naming the clause `roadmap_signed.date_scope` of
    this exact event (#9747). The signed decision is recorded with the event.
    """
    for field, value in (("actor", actor), ("revision", revision),
                         ("decision ID", decision_id), ("operation", operation)):
        _text(value, field)
    if type(expected_version) is not int or expected_version < 0:
        raise LifecycleError("expected_version must be a nonnegative integer")
    if reason is not None:
        _text(reason, "reason")
    if not isinstance(data, dict):
        raise LifecycleError("operation data must be a JSON object")
    decision = dict(operation=operation, actor=actor, revision=revision, data=data,
                    expected_version=expected_version, source=_ref(source), reason=reason)
    if signed_decision is not None:
        if type(signed_decision) is not int or signed_decision <= 0:
            raise LifecycleError("signed_decision must be a positive decision ID")
        # Absent otherwise: receipts written before #9747 carry no such key.
        decision["signed_decision"] = signed_decision
    with db.transaction() as tx:
        project = store.lock_project(tx, project_id)
        if project is None:
            raise LifecycleError("unknown project")
        events = store.history(tx, project_id)
        for event in events:
            if event["decision_id"] == decision_id:
                if (not _same_agent(tx, event["actor"], actor)
                        or any(event.get(key) != value for key, value in decision.items()
                               if key != "actor")
                        or event.get("signed_decision") != signed_decision):
                    raise LifecycleError("decision ID already used for a different request")
                return event
        if not project["active"] or revision != project["revision"]:
            raise LifecycleError("project is retired or its canonical revision has changed")
        definition = project["definition"]
        date_delegate = (operation in {"accept-target", "revise-forecast"}
                         and actor.startswith("human:")
                         and actor in definition.get("delegates", {}).get("dates", []))
        delegated = date_delegate and actor != definition["responsible"]
        if signed_decision is not None and not delegated:
            raise LifecycleError("a signed decision only makes a delegated date effective")
        if operation not in _OBSERVATIONS and actor != definition["responsible"] and not delegated:
            raise LifecycleError("this decision requires the project's responsible human or an authorized date delegate")
        if len(events) != expected_version:
            raise LifecycleError("project decisions changed, read the project again")
        if delegated:
            try:
                roadmap_signed.check(tx, signed_decision,
                                     roadmap_signed.date_scope(project_id, len(events) + 1, decision))
            except roadmap_signed.SignedDecisionError as exc:
                raise LifecycleError(str(exc)) from exc
        before, after = _changes(_View(events), operation, data, revision, project["definition"], reason)
        return store.append(tx, project_id, len(events) + 1, decision_id, decision, before, after)
