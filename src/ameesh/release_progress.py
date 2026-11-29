# SPDX-License-Identifier: AGPL-3.0-only
"""Durable release progress shared with the clone-free VM controller."""
from __future__ import annotations

import re
import os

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


def record_cutoff(db, project, role, target, head, landing, cutoff_at):
    """Record the target seen at a completed cutoff, never regress a slot."""
    _validate(project, head)
    if not role or not target:
        raise ValueError("role and target are required")
    if landing:
        _validate(project, landing)
    db.execute(
        "INSERT INTO release_progress(project,role,target,published_head,landing_sha,cutoff_at) "
        "VALUES (%s,%s,%s,%s,%s,to_timestamp(%s)) ON CONFLICT(project) DO UPDATE SET "
        "role=EXCLUDED.role,target=EXCLUDED.target,published_head=EXCLUDED.published_head, "
        "landing_sha=EXCLUDED.landing_sha,cutoff_at=EXCLUDED.cutoff_at, "
        "updated_at=clock_timestamp() WHERE release_progress.cutoff_at IS NULL "
        "OR release_progress.cutoff_at <= EXCLUDED.cutoff_at",
        (project, role, target, head, landing or None, cutoff_at))


def record_report(cfg, db, project, report):
    """Persist a cutoff using the role name resolved by the elected wrapper."""
    if db is None:
        return False
    from . import role_run
    role = os.environ.get(role_run.ENV_ROLE, '').strip()
    if not role or os.environ.get(role_run.ENV_PASS) != 'release':
        return False
    # A failed cutoff has not published anything.  In particular the target
    # can be red while the release contains only its last green ancestor.
    if report.get('result') not in ('released', 'nothing-new'):
        return False
    head = report.get('base')
    target_head = report.get('target_head')
    landing = report.get('landing_sha') if head == target_head else None
    record_cutoff(db, project.name, role, project.target, head,
                  landing, report['cutoff_at'])
    return True


def unpublished(db, project):
    """Return None for an absent or incomplete fact, otherwise a boolean."""
    rows = db.query("SELECT target_head, published_head, landing_sha FROM release_progress "
                    "WHERE project=%s", (project,))
    if not rows:
        return None
    target, published = rows[0].get('target_head'), rows[0].get('published_head')
    if not isinstance(target, str) or not _SHA.fullmatch(target):
        return None
    if not isinstance(published, str) or not _SHA.fullmatch(published):
        return None
    landing = rows[0].get('landing_sha')
    return target != published and target != landing
