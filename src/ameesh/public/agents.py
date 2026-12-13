# SPDX-License-Identifier: AGPL-3.0-only
"""In-process read of the batch agent observation (#10428, manaty/ameesh#7539).

:func:`observe` returns the same ``ameesh-agent-observations/1`` document as
``ameesh agent observe --agents A,B --json`` on the same connection, without
a subprocess: one ``REPEATABLE READ, READ ONLY`` transaction, one
``observed_ts``, one document per known agent and one ``unknown_agent`` error
per unknown name. ``db`` is a connection from :func:`ameesh.public.connect`;
the caller owns and closes it. The host configuration is the connection's own,
read and never written. This read confers no authority and changes no state.
"""
from __future__ import annotations

from typing import Any

from .. import agent_observation, config, storage
from .database import UnsupportedStorage as DatabaseUnsupportedStorage

#: schema of the returned document
SCHEMA = agent_observation.BATCH_SCHEMA
#: largest batch accepted, as for the CLI and the HTTP route
MAX_AGENTS = agent_observation.MAX_AGENTS


class ObservationError(RuntimeError):
    """The observation was refused; ``code`` is the closed reason."""

    code = "observation"


class UnsupportedStorage(ObservationError, DatabaseUnsupportedStorage):
    """The connection is outside the public observation surface.

    It is also the ``UnsupportedStorage`` of :mod:`ameesh.public.database`, so
    an ``except ObservationError`` catches every refusal of this surface and a
    caller already catching the database class keeps working.
    """

    code = "unsupported"


class InvalidRequest(ObservationError, ValueError):
    """No name, more than ``MAX_AGENTS`` names, or an invalid agent name."""

    code = "invalid"


class ObservationUnavailable(ObservationError):
    """The read failed: no partial document is returned."""

    code = "unavailable"


def _names(agents: Any) -> list[str]:
    if isinstance(agents, str) or not isinstance(agents, (list, tuple)):
        raise InvalidRequest("agents must be a list of agent names")
    if any(not isinstance(name, str) for name in agents):
        raise InvalidRequest("agents must be a list of agent names")
    try:
        names = agent_observation.batch_names(agents)
    except agent_observation.TooMany as exc:
        raise InvalidRequest(str(exc)) from None
    if any(not config.NAME_RE.match(name) for name in names):
        raise InvalidRequest("invalid agent name")  # the name is not echoed
    return names


def observe(db, agents) -> dict:
    """The ``ameesh-agent-observations/1`` document of *agents*.

    *agents* is a list of names; each may be a comma-separated list, as for
    ``--agents``. Order is kept and duplicates are dropped. Raises
    :class:`InvalidRequest` (code ``invalid``) before any read for an empty or
    oversized batch or an invalid name, :class:`UnsupportedStorage` (code
    ``unsupported``) for a mediated or remote executor connection, and
    :class:`ObservationUnavailable` (code ``unavailable``) when the read
    fails; no message carries the DSN, a path or the database error text.
    """
    names = _names(agents)
    if storage.is_remote(db) or getattr(storage.of(db), "driver", "") == "mediated":
        raise UnsupportedStorage(
            "mediated or remote executor connections are not part of the "
            "public agent observation surface")
    try:
        cfg = getattr(db, "cfg", None) or config.load()
        return agent_observation.observe_many(db, names, cfg=cfg)
    except (SystemExit, Exception):  # no exception text crosses the boundary
        raise ObservationUnavailable("the agent observation could not be read") from None


__all__ = ["MAX_AGENTS", "SCHEMA", "InvalidRequest", "ObservationError",
           "ObservationUnavailable", "UnsupportedStorage", "observe"]
