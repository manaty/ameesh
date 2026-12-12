# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only resolution of a human's canon avatar and registry admission."""
from __future__ import annotations

import re

from .. import avatars, canon, config, registry

_HUMAN = re.compile(r"human:[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


def avatar_for(human: str, db) -> dict:
    """Resolve *human* against configured canons and the connected registry.

    ``db`` is a connection from :func:`ameesh.public.connect`. No authority is
    conferred by this result. Failures are returned as closed reason codes.
    """
    result = {"schema": "ameesh-avatar/1", "human": None, "avatar": None,
              "admitted": None, "reason": None}
    if not isinstance(human, str) or not _HUMAN.fullmatch(human):
        result["reason"] = "invalid_human"
        return result
    result["human"] = human
    try:
        canons = canon.from_config_all(config.load())
        if not canons or any(not c.readable for c in canons):
            raise ValueError("unreadable canon")
    except (SystemExit, Exception):  # no exception text or configuration crosses the boundary
        result["reason"] = "canon_unreadable"
        return result
    known = False
    for card_canon in canons:
        if card_canon.resolve_human(human) is not None:
            known = True
        names = {str(a.title) for a in card_canon.agents
                 if avatars._section(a) is not None
                 and avatars._responsible(a, card_canon) == human
                 and getattr(a, "title", None)}
        if len(names) > 1:
            result["reason"] = "duplicate_avatar"
            return result
        if names:
            name = next(iter(names))
            if not _NAME.fullmatch(name):
                result["reason"] = "canon_unreadable"
                return result
            result["avatar"] = name
            try:
                admitted = avatars.is_admitted(name, registry.overview(db))
            except Exception:
                result["reason"] = "registry_unreadable"
                return result
            result["admitted"] = admitted
            result["reason"] = "ok" if admitted else "avatar_not_admitted"
            return result
    result["reason"] = "no_avatar" if known else "invalid_human"
    return result
