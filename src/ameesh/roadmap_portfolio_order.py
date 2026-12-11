# SPDX-License-Identifier: AGPL-3.0-only
"""Ordered, shared portfolios for an authenticated application client.

The SQL connection is a trusted service (or the table owner). Its calling
interface authenticates actor before entering this module. Ordinary mesh SQL
roles have no visibility or write policy on the two portfolio tables.
"""
from __future__ import annotations

from . import agent_names, roadmap_project_lifecycle as lifecycle
from .storage.postgres import roadmap_portfolio_order as store


class Conflict(ValueError):
    """The observed order changed or a decision key was reused."""


class Unavailable(ValueError):
    """The portfolio or the requested project is absent or unreadable."""


class Forbidden(ValueError):
    """The actor can read the portfolio but cannot change its order."""


def _text(value, what):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{what} must be nonempty text")


def _identities(values, what):
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{what} must be a list")
    for value in values:
        _text(value, what)
    if len(set(values)) != len(values):
        raise ValueError(f"{what} must contain distinct IDs")
    return list(values)


def _same_agent(db, recorded, actor):
    """#9655 : a receipt recorded before a rename still belongs to its author."""
    return recorded == actor or (
        agent_names.resolve(recorded, db=db, operation="roadmap.portfolio.replay")
        == agent_names.resolve(actor, db=db, operation="roadmap.portfolio.replay"))


def get(db, name, actor):
    """Read the current shared order and receipts within the reader's project scope."""
    _text(name, "portfolio name")
    _text(actor, "actor")
    view = store.read(db, name, actor)
    if view is None:
        raise Unavailable("portfolio unavailable")
    return view


def create(db, name, project_ids, readers, editors, actor, delegates=()):
    """Create one named portfolio. Its creator is always an editor.

    `delegates` names agents that may move a project with the approval of one
    of the order's human editors (#10190); they also read the order.
    """
    _text(name, "portfolio name")
    _text(actor, "actor")
    members = _identities(project_ids, "project IDs")
    readers = _identities(readers, "readers")
    editors = _identities(editors, "editors")
    delegates = _identities(list(delegates), "delegates")
    if any(delegate.startswith("human:") for delegate in delegates):
        raise ValueError("a delegate is an agent; a human editor moves directly")
    if actor not in editors:
        editors.append(actor)
    with db.transaction() as tx:
        if not store.create(tx, name, members, readers, editors, delegates, actor):
            raise Unavailable("portfolio name or requested project unavailable")
        return get(tx, name, actor)


def move_before(db, name, project, before, expected_version, decision_id, actor,
                approval=None, binding_id=None):
    """Move a project before another member, or to the end when before is null.

    An editor moves without an approval. A bound agent named in the order's
    `delegates` moves with `approval` `{human, at, ref}`, where `human` is an
    editor of the order at the time of the move, and its active L41
    `binding_id` (#10190). Its receipt keeps `actor` = the agent and adds
    `delegated: true` and the approval. A replay must repeat the same approval
    exactly, as for delegated dates; any other human, instant or reference is
    a conflict.
    """
    for value, field in ((name, "portfolio name"), (actor, "actor"), (project, "project"),
                         (decision_id, "decision ID")):
        _text(value, field)
    if before is not None:
        _text(before, "before")
    if project == before:
        raise ValueError("a project cannot be its own anchor")
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("expected_version must be a nonnegative integer")
    if approval is not None:
        if actor.startswith("human:"):
            raise Forbidden("an approval only makes a bound agent delegate's move effective")
        approval = lifecycle.approval_reference(approval)
    elif binding_id is not None:
        raise ValueError("a session binding only makes a delegated move effective")
    with db.transaction() as tx:
        portfolio = store.lock(tx, name, actor, approval and approval["human"])
        if portfolio is None:
            raise Unavailable("portfolio unavailable")
        if approval is None and not portfolio["can_edit"]:
            raise Forbidden("portfolio editor required"
                            + (", or an editor's approval for a delegate"
                               if portfolio["can_delegate"] else ""))
        if approval is not None:
            if not portfolio["can_delegate"]:
                raise Forbidden("portfolio delegate required")
            if (type(binding_id) is not int or binding_id <= 0
                    or not store.active_binding(tx, binding_id, actor)):
                raise Forbidden("a delegated move requires this agent's active L41 session binding")
        prior = store.receipt(tx, name, decision_id)
        if prior is not None:
            if (not _same_agent(tx, prior["actor"], actor)
                    or (prior["project"], prior["before"], prior["version"], prior["approval"])
                    != (project, before, expected_version + 1, approval)):
                raise Conflict("decision ID already used for a different move")
            return store.public(prior)
        # Checked now, not on replay: a receipt stays valid once recorded.
        if approval is not None and not portfolio["approved"]:
            raise Forbidden("the approval must name a human editor of this portfolio")
        if store.used_key(tx, name, decision_id):
            raise Conflict("decision ID is unavailable")
        if expected_version != portfolio["version"]:
            raise Conflict("portfolio order version changed")
        changed = store.apply_move(tx, name, project, before, expected_version)
        if not changed:
            raise Unavailable("portfolio member unavailable")
        return store.public(store.record(tx, name, changed[0]["version"], decision_id, actor,
                                         project, before, approval, binding_id))


def change(db, name, expected_version, decision_id, actor, add_delegates=(), add_projects=(),
           approval=None, binding_id=None):
    """Add delegates and append members to an existing order (#10191).

    Authorized like a move: a human editor without an approval, or a bound
    delegate with an editor's approval and its active L41 binding, so an
    agent never names itself delegate without an editor. An agent listed in
    `editors` (an agent creator) is refused without the delegated path. Projects are
    appended in the given order; existing members keep their positions. A
    project that is inactive, unreadable or already a member, or a delegate
    already named, refuses the whole change. The receipt shares the order's
    version and `history`; a replay repeats the same lists and approval.
    """
    for value, field in ((name, "portfolio name"), (actor, "actor"), (decision_id, "decision ID")):
        _text(value, field)
    delegates = _identities(list(add_delegates), "delegates")
    projects = _identities(list(add_projects), "project IDs")
    if not delegates and not projects:
        raise ValueError("a change adds at least one delegate or project")
    if any(delegate.startswith("human:") for delegate in delegates):
        raise ValueError("a delegate is an agent; a human editor moves directly")
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("expected_version must be a nonnegative integer")
    if approval is not None:
        if actor.startswith("human:"):
            raise Forbidden("an approval only makes a bound agent delegate's change effective")
        approval = lifecycle.approval_reference(approval)
    elif binding_id is not None:
        raise ValueError("a session binding only makes a delegated change effective")
    elif not actor.startswith("human:"):
        # cx1 : `create` inscrit son acteur dans `editors` ; un agent éditeur
        # ne change pas l'ACL sans délégation, liaison L41 ni approbation.
        raise Forbidden("an agent changes a portfolio only as a bound delegate"
                        " with a human editor's approval")
    with db.transaction() as tx:
        portfolio = store.lock(tx, name, actor, approval and approval["human"])
        if portfolio is None:
            raise Unavailable("portfolio unavailable")
        if approval is None and not portfolio["can_edit"]:
            raise Forbidden("portfolio editor required"
                            + (", or an editor's approval for a delegate"
                               if portfolio["can_delegate"] else ""))
        if approval is not None:
            if not portfolio["can_delegate"]:
                raise Forbidden("portfolio delegate required")
            if (type(binding_id) is not int or binding_id <= 0
                    or not store.active_binding(tx, binding_id, actor)):
                raise Forbidden("a delegated change requires this agent's active L41 session binding")
        prior = store.change_receipt(tx, name, decision_id)
        if prior is not None:
            requested = prior.pop("requested_projects")
            if (not _same_agent(tx, prior["actor"], actor)
                    or (prior["add_delegates"], requested, prior["version"], prior["approval"])
                    != (delegates, projects, expected_version + 1, approval)):
                raise Conflict("decision ID already used for a different change")
            return store.public(prior)
        if approval is not None and not portfolio["approved"]:
            raise Forbidden("the approval must name a human editor of this portfolio")
        if store.used_key(tx, name, decision_id):
            raise Conflict("decision ID is unavailable")
        if expected_version != portfolio["version"]:
            raise Conflict("portfolio order version changed")
        refusals = store.change_refusals(tx, name, delegates, projects)
        if refusals["unavailable"]:
            raise Unavailable("requested project unavailable")
        if refusals["members"]:
            raise ValueError("already a member: " + ", ".join(refusals["members"]))
        if refusals["delegates"]:
            raise ValueError("already a delegate: " + ", ".join(refusals["delegates"]))
        changed = store.apply_change(tx, name, delegates, projects, expected_version)
        if not changed:
            raise Conflict("portfolio order version changed")
        return store.public(store.record_change(tx, name, changed[0]["version"], decision_id,
                                                actor, delegates, projects, approval, binding_id))
