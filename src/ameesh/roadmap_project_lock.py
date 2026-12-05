# SPDX-License-Identifier: AGPL-3.0-only
"""Serialization of roadmap project writes (#9768).

`change_link`, the link insert guard and canon synchronization take the same
transaction-scoped advisory lock before reading the project revision or
appending to a journal. A limited login only has SELECT on `roadmap_projects`,
so it cannot take the row lock that used to serialize those writers, and its
contract forbids an executable SECURITY DEFINER helper. The advisory lock is
the shared primitive; the literal prefix is repeated in migration 0637, whose
trigger runs under the invoker's rights.
"""
from __future__ import annotations

PREFIX = "ameesh:roadmap-project:"
_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"


def acquire(db, project_id: str) -> None:
    """Take the project's lock until the current transaction ends."""
    db.query(_SQL, (PREFIX + project_id,))
