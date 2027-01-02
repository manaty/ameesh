# SPDX-License-Identifier: AGPL-3.0-only
"""Decisions and observations about a roadmap Project.

The caller supplies the authenticated actor. The project row serializes canon
sync and decisions. Each event contains the accepted changes and is itself the
durable state, so no separate projection can diverge on failure or retry.
"""
from __future__ import annotations

from datetime import date as calendar_date, datetime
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
#: Operations that validate a milestone or the acceptance criterion and are
#: refused while an attached link quotes a changed contract field.
_VALIDATIONS = {"observe", "deliver"}
#: Operations a declared date delegate may record for its responsible. A human
#: date delegate still needs an owner-signed decision for the two date changes;
#: a bound agent delegate records them with an approval reference and an
#: active L41 session binding (#9802). `designate` is reserved to the bound
#: agent delegate and only names a milestone it created itself (#9896).
DELEGATED_OPERATIONS = {"milestone", "designate", "accept-target", "revise-forecast"}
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


def _agent_name(actor):
    """The registry spelling of a decision actor, without the `agent:` prefix."""
    if actor.startswith("human:"):
        return None
    return actor[len("agent:"):] if actor.startswith("agent:") else actor


def approval_reference(value):
    """The approval reference an agent delegate attaches to its decision.

    It names the approving human, the approval instant and the external
    reference kept by the client. The caller checks that the named human is the
    one the card authorizes: the project's responsible for a date delegate
    (#9802), the responsible or a human link delegate for a link verification
    (#9898). This helper only checks the shape.
    """
    _fields(value, ["human", "at", "ref"])
    human = _text(value["human"], "approval human")
    if not human.startswith("human:"):
        raise LifecycleError("approval human must be a human principal")
    at = _text(value["at"], "approval instant")
    if len(at) > 64:
        raise LifecycleError("approval instant is too long")
    try:
        instant = datetime.fromisoformat(at[:-1] + "+00:00" if at.endswith("Z") else at)
    except ValueError as exc:
        raise LifecycleError("approval instant must be an ISO 8601 instant") from exc
    if instant.tzinfo is None:
        raise LifecycleError("approval instant must carry a timezone")
    ref = _text(value["ref"], "approval reference")
    if len(ref) > 500:
        raise LifecycleError("approval reference is too long")
    return {"human": human, "at": at, "ref": ref}


def _binding(tx, binding_id, agent):
    if type(binding_id) is not int or binding_id <= 0:
        raise LifecycleError("a delegated agent decision requires an active L41 session binding")
    rows = tx.query("SELECT agent, revoked_at FROM session_bindings WHERE id=%s", (binding_id,))
    if not rows or rows[0]["agent"] != agent or rows[0]["revoked_at"] is not None:
        raise LifecycleError("a delegated agent decision requires an active L41 session binding")


def _agent_delegate(db, definition, actor):
    agent = _agent_name(actor)
    if not agent:
        return False
    return any(
        delegate.startswith("agent:") and _same_agent(db, delegate[len("agent:"):], agent)
        for delegate in definition.get("delegates", {}).get("dates", []))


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


def document_matches(document, documents):
    """The card `documents` entries a milestone reference names (#10194).

    An entry matches on `type` and `ref`, and on `revision` when the reference
    pins one. A reference without `revision` names every revision of that
    document the card lists: one distinct revision (pinned or not) is accepted,
    several are ambiguous. Identical duplicate entries count once.
    """
    return {entry.get("revision") for entry in documents
            if entry.get("type") == document["type"] and entry.get("ref") == document["ref"]
            and ("revision" not in document or entry.get("revision") == document["revision"])}


def _document(value, definition):
    _fields(value, ["type", "ref"], ["revision"])
    for key, text in value.items():
        _text(text, "document " + key)
    matches = document_matches(value, definition.get("documents", []))
    if not matches:
        raise LifecycleError("milestone document is not a document of this card revision")
    if len(matches) > 1:
        raise LifecycleError(
            "milestone document matches several revisions on the card, name its revision")
    return value


def read(db, project_id):
    """Read the journal and its projection from one database snapshot.

    A milestone whose `document` the current card revision no longer lists
    carries `document_missing: true` (#10194); the journal is unchanged.
    """
    status = _View(store.history(db, project_id)).as_dict()
    if any("document" in item for item in status["milestones"]):
        rows = db.query("SELECT definition FROM roadmap_projects WHERE id=%s", (project_id,))
        documents = rows[0]["definition"].get("documents", []) if rows else []
        status["milestones"] = [
            dict(item, document_missing=True)
            if "document" in item and not document_matches(item["document"], documents)
            else item for item in status["milestones"]]
    return status


def _milestone_change(view, data, definition):
    _fields(data, ["id", "title", "kind"], ["scope", "document"])
    for key, value in data.items():
        if key != "document":
            _text(value, key)
    if "document" in data:
        _document(data["document"], definition)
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
        return _milestone_change(view, data, definition)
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
    if recorded == actor:
        return True
    recorded = recorded[len("agent:"):] if recorded.startswith("agent:") else recorded
    actor = actor[len("agent:"):] if actor.startswith("agent:") else actor
    return (agent_names.resolve(recorded, db=db, operation="roadmap.project.replay")
            == agent_names.resolve(actor, db=db, operation="roadmap.project.replay"))


def _delegate_milestone(db, history, ident, actor):
    """True when this delegate created the milestone (alias-aware, #9896)."""
    return any(event.get("operation") == "milestone"
               and event.get("data", {}).get("id") == ident
               and _same_agent(db, event["actor"], actor)
               for event in history)


def apply(db, project_id, *, actor, revision, expected_version, decision_id, operation, data,
          source, reason=None, signed_decision=None, approval=None, binding_id=None):
    """Append one decision, or return the original receipt on identical retry.

    A date delegate (`delegates.dates`) other than the responsible human makes
    `accept-target` or `revise-forecast` effective only with `signed_decision`:
    an owner-signed decision naming the clause `roadmap_signed.date_scope` of
    this exact event (#9747). The signed decision is recorded with the event.

    A bound agent date delegate records `milestone`, `accept-target` or
    `revise-forecast` with an `approval` reference and its active L41
    `binding_id` (#9802). The approval names the responsible human, the
    approval instant and the client's external reference; the event is
    journaled with `delegated: true`. It may also `designate` the next and/or
    delivery milestone, but only to a milestone it created itself and never to
    null (#9896); a human date delegate keeps no `designate` authority.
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
    if approval is not None:
        approval = approval_reference(approval)
    if binding_id is not None and (type(binding_id) is not int or binding_id <= 0):
        raise LifecycleError("binding_id must be a positive integer")
    decision = dict(operation=operation, actor=actor, revision=revision, data=data,
                    expected_version=expected_version, source=_ref(source), reason=reason)
    if signed_decision is not None:
        if type(signed_decision) is not int or signed_decision <= 0:
            raise LifecycleError("signed_decision must be a positive decision ID")
        # Absent otherwise: receipts written before #9747 carry no such key.
        decision["signed_decision"] = signed_decision
    if approval is not None:
        decision["approval"] = approval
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
        human = actor.startswith("human:")
        date_delegate = (
            actor in definition.get("delegates", {}).get("dates", [])
            if human else _agent_delegate(tx, definition, actor))
        delegated = (date_delegate and actor != definition["responsible"]
                     and operation in DELEGATED_OPERATIONS)
        agent_delegated = delegated and not human
        if agent_delegated:
            if approval is None:
                raise LifecycleError("an agent date delegate requires an approval reference")
            if approval["human"] != definition["responsible"]:
                raise LifecycleError(
                    "the approval reference must name the project's responsible human")
            if signed_decision is not None:
                raise LifecycleError(
                    "an agent date delegate records an approval reference, not a signed decision")
            _binding(tx, binding_id, _agent_name(actor))
            decision["delegated"] = True
        elif approval is not None:
            raise LifecycleError(
                "an approval reference only makes a delegated agent decision effective")
        if binding_id is not None and not agent_delegated:
            raise LifecycleError(
                "a session binding only makes a delegated agent decision effective")
        if delegated and human and operation == "milestone":
            raise LifecycleError(
                "a milestone is recorded by the responsible human or a bound agent delegate")
        if delegated and human and operation == "designate":
            raise LifecycleError(
                "designate is reserved to the responsible human or a bound agent date delegate")
        if signed_decision is not None and not delegated:
            raise LifecycleError("a signed decision only makes a delegated date effective")
        if operation not in _OBSERVATIONS and actor != definition["responsible"] and not delegated:
            raise LifecycleError("this decision requires the project's responsible human or an authorized date delegate")
        if len(events) != expected_version:
            raise LifecycleError("project decisions changed, read the project again")
        if operation in _VALIDATIONS:
            from . import roadmap_project_links as links_mod
            gaps = links_mod.blocking_scope_gaps(tx, project_id, project["revision"], definition)
            if gaps:
                detail = "; ".join(
                    "%s %s (%s: %s)" % (gap["target_kind"], gap["target_id"], gap["relation"],
                                        ", ".join(gap["scope_gap"]))
                    for gap in gaps)
                raise LifecycleError(
                    "project scope changed since an attachment revision; re-attach the affected "
                    "link to %s with a reason before validating a milestone (%s)"
                    % (project["revision"], detail))
        if delegated and human:
            try:
                roadmap_signed.check(tx, signed_decision,
                                     roadmap_signed.date_scope(project_id, len(events) + 1, decision))
            except roadmap_signed.SignedDecisionError as exc:
                raise LifecycleError(str(exc)) from exc
        before, after = _changes(_View(events), operation, data, revision, project["definition"], reason)
        if agent_delegated and operation == "designate":
            for ident in data.values():
                if ident is None or not _delegate_milestone(tx, events, ident, actor):
                    raise LifecycleError(
                        "a bound agent date delegate designates a milestone it created, "
                        "never a cleared or foreign one")
        return store.append(tx, project_id, len(events) + 1, decision_id, decision, before, after,
                            binding_id=binding_id)
