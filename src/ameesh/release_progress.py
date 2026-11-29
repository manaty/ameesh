# SPDX-License-Identifier: AGPL-3.0-only
"""Durable release progress shared with the clone-free VM controller."""
from __future__ import annotations

import re

_SHA = re.compile(r"^[0-9a-f]{40}$")


def _validate(project, head):
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project is required")
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        raise ValueError("a full commit SHA is required")


def record_target(db, project, head):
    _validate(project, head)
    db.execute("INSERT INTO release_progress(project, target_head) VALUES (%s,%s) "
               "ON CONFLICT(project) DO UPDATE SET target_head=EXCLUDED.target_head, "
               "updated_at=clock_timestamp()", (project, head))


def record_published(db, project, head):
    _validate(project, head)
    db.execute("INSERT INTO release_progress(project, published_head) VALUES (%s,%s) "
               "ON CONFLICT(project) DO UPDATE SET published_head=EXCLUDED.published_head, "
               "updated_at=clock_timestamp()", (project, head))


def unpublished(db, project):
    """Return None for an absent or incomplete fact, otherwise a boolean."""
    rows = db.query("SELECT target_head, published_head FROM release_progress "
                    "WHERE project=%s", (project,))
    if not rows:
        return None
    target, published = rows[0].get('target_head'), rows[0].get('published_head')
    if not isinstance(target, str) or not _SHA.fullmatch(target):
        return None
    if not isinstance(published, str) or not _SHA.fullmatch(published):
        return None
    return target != published
