# SPDX-License-Identifier: AGPL-3.0-only
"""Ordered, shared portfolios for an authenticated application client.

The SQL connection is a trusted service (or the table owner). Its calling
interface authenticates actor before entering this module. Ordinary mesh SQL
roles have no visibility or write policy on the two portfolio tables.
"""
from __future__ import annotations

from . import agent_names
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


def create(db, name, project_ids, readers, editors, actor):
    """Create one named portfolio. Its creator is always an editor."""
    _text(name, "portfolio name")
    _text(actor, "actor")
    members = _identities(project_ids, "project IDs")
    readers = _identities(readers, "readers")
    editors = _identities(editors, "editors")
    if actor not in editors:
        editors.append(actor)
    with db.transaction() as tx:
        if not store.create(tx, name, members, readers, editors, actor):
            raise Unavailable("portfolio name or requested project unavailable")
        return get(tx, name, actor)


def move_before(db, name, project, before, expected_version, decision_id, actor):
    """Move a project before another member, or to the end when before is null."""
    for value, field in ((name, "portfolio name"), (actor, "actor"), (project, "project"),
                         (decision_id, "decision ID")):
        _text(value, field)
    if before is not None:
        _text(before, "before")
    if project == before:
        raise ValueError("a project cannot be its own anchor")
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("expected_version must be a nonnegative integer")
    with db.transaction() as tx:
        portfolio = store.lock(tx, name, actor)
        if portfolio is None:
            raise Unavailable("portfolio unavailable")
        if not portfolio["can_edit"]:
            raise Forbidden("portfolio editor required")
        prior = store.receipt(tx, name, decision_id)
        if prior is not None:
            if (not _same_agent(tx, prior["actor"], actor)
                    or (prior["project"], prior["before"], prior["version"])
                    != (project, before, expected_version + 1)):
                raise Conflict("decision ID already used for a different move")
            return prior
        if store.used_key(tx, name, decision_id):
            raise Conflict("decision ID is unavailable")
        if expected_version != portfolio["version"]:
            raise Conflict("portfolio order version changed")
        changed = store.apply_move(tx, name, project, before, expected_version)
        if not changed:
            raise Unavailable("portfolio member unavailable")
        return store.record(tx, name, changed[0]["version"], decision_id, actor, project, before)
