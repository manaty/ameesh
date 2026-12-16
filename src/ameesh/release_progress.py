# SPDX-License-Identifier: AGPL-3.0-only
"""Shared release coverage for the clone-free VM controller.

Only mesh-side observers inspect Git. Unknown coverage is represented by NULL;
no consumer should infer ancestry from two SHA strings.
"""
from __future__ import annotations

import os
import re
import subprocess

_SHA = re.compile(r"^[0-9a-f]{40}$")


def _sha(value):
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def _fetch_target(project):
    """Fetch the target with the project's release model tag convention.

    #10669: the cutoff reconciles the tags its release model may move (the
    module provider owns the prefix, e.g. `release-` for Nexlink); the
    coverage observer must fetch the same way or a moved tag makes it fail.
    """
    from . import release_cutoff
    release_cutoff.fetch(project.repo, project.remote, project.target,
                         tag_prefix=release_cutoff.project_tag_prefix(project))


def record_cutoff(db, project, role, target, head, base, landing, cutoff_at):
    """Replace coverage for a slot, invalidating any earlier observation.

    A cutoff without a certified base (base=None) records the observed target
    head but leaves the last certified published head and its landing
    unchanged; NULL coverage is only stored when none was certified before.
    """
    if not project or not role or not target or not _sha(head):
        raise ValueError("project, role, target and full target head required")
    if base is not None and not _sha(base):
        raise ValueError("invalid covered base")
    if landing is not None and not _sha(landing):
        raise ValueError("invalid landing")
    db.execute(
        "INSERT INTO release_progress(project,role,target,cutoff_head,published_head,landing_sha,cutoff_at,coverage_changed_at) "
        "VALUES (%s,%s,%s,%s,%s,%s,to_timestamp(%s),clock_timestamp()) ON CONFLICT(project,target) DO UPDATE SET "
        "role=EXCLUDED.role,cutoff_head=EXCLUDED.cutoff_head,"
        "published_head=COALESCE(EXCLUDED.published_head,release_progress.published_head), "
        "landing_sha=CASE WHEN EXCLUDED.published_head IS NULL "
        "THEN release_progress.landing_sha ELSE EXCLUDED.landing_sha END,"
        "cutoff_at=EXCLUDED.cutoff_at,unpublished=NULL,observe_error=NULL,"
        "observe_error_at=NULL, "
        "observed_at=NULL,coverage_changed_at=clock_timestamp(),updated_at=clock_timestamp() WHERE release_progress.cutoff_at IS NULL "
        "OR release_progress.cutoff_at <= EXCLUDED.cutoff_at",
        (project, role, target, head, base, landing, cutoff_at))


def record_report(cfg, db, project, report):
    """Persist a cutoff using the role resolved by the elected wrapper."""
    if db is None:
        return False
    from . import role_run
    role = os.environ.get(role_run.ENV_ROLE, '').strip()
    if not role or os.environ.get(role_run.ENV_PASS) != 'release':
        return False
    result = report.get('result')
    if result in ('already-recorded', 'not-due', 'waiting-quota'):
        return False
    # #9867: a packet-merge wait consumes no slot and publishes nothing; read
    # as a cutoff, it would reset the coverage (published_head NULL) each tick.
    from .release import PACKET_WAITS
    if report.get('trigger') == 'packet-merge' and result in PACKET_WAITS + ('waiting-ci',):
        return False
    head = report.get('target_head') or report.get('head')
    if report.get('cutoff_at') is None:
        return False
    if not _sha(head):
        from . import release_cutoff
        db.execute('UPDATE release_progress SET unpublished=NULL,observed_at=clock_timestamp() '
                   'WHERE project=%s AND target=%s', (project.name, project.target))
        _fetch_target(project)
        head = release_cutoff.commit_of(project.repo, '%s/%s' % (project.remote, project.target))
    base = report.get('base')
    # Refusals and reconciliations cannot certify that their base was published.
    if result not in ('released', 'nothing-new', 'skipped', 'empty'):
        base = None
    landing = report.get('landing_sha') if base and base == head else None
    record_cutoff(db, project.name, role, project.target, head, base,
                  landing, report['cutoff_at'])
    return True


def unpublished(db, project, target):
    """Return None when the latest observation cannot prove coverage."""
    rows = db.query("SELECT unpublished FROM release_progress WHERE project=%s AND target=%s",
                    (project, target))
    value = rows[0].get('unpublished') if rows else None
    return value if isinstance(value, bool) else None


def _coverage_reason(db, project, target):
    """Why `unpublished()` returned None, for the alert detail.

    The NULL fact has distinct causes (never observed, invalidated by a
    cutoff, target observation failure, target or published head unreadable,
    Git comparison impossible). A failed observation records its Git error in
    `observe_error`; the other causes are named from what the row holds. Best
    effort: an unreadable row is itself a reason, never an exception.
    """
    try:
        rows = db.query(
            "SELECT observed_at,target_head,published_head,observe_error,"
            "observe_error_at FROM release_progress WHERE project=%s AND target=%s",
            (project, target))
    except Exception as exc:
        return 'coverage row unreadable: %s: %s' % (type(exc).__name__, exc)
    if not rows:
        return 'no coverage row: the target has never been observed'
    row = rows[0]
    if row.get('observed_at') is None:
        return ('coverage invalidated by a cutoff and not re-observed '
                '(unpublished is NULL)')
    error = row.get('observe_error')
    error_at = row.get('observe_error_at')
    if error and (error_at is None or error_at == row.get('observed_at')):
        return ('target observation failed: %s (unpublished is NULL)' % error)
    if not _sha(row.get('target_head')):
        return 'target head unreadable (unpublished is NULL)'
    if not _sha(row.get('published_head')):
        return 'no certified published head (unpublished is NULL)'
    return ('coverage comparison unreadable (shallow repository or Git failure; '
            'unpublished is NULL)')


def git_ahead(repo, head, base, landing=None):
    """Whether head contains commits outside certified coverage; None if unreadable."""
    if not _sha(head) or not _sha(base) or (landing is not None and not _sha(landing)):
        return None
    args = ['git', '-C', repo, 'rev-list', '--max-count=1', head, '^' + base]
    if landing:
        args.append('^' + landing)
    try:
        shallow = subprocess.run(['git', '-C', repo, 'rev-parse', '--is-shallow-repository'],
                                 capture_output=True, text=True, timeout=20, check=False)
        if shallow.returncode or shallow.stdout.strip() != 'false':
            return None
        result = subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return bool(result.stdout.strip()) if result.returncode == 0 else None


def observe(db, project):
    """Fetch the target and atomically compare it to the current coverage.

    The database timestamp is taken before the fetch, so an older observation
    cannot overwrite a newer one. A cutoff locks the same row and invalidates
    the observation; if it wins first, this observer compares with its base.
    A failed fetch or commit read keeps the previous target head and records
    the error for the coverage alert, with `unpublished` left unknown.
    """
    from . import release_cutoff
    started = db.query('SELECT extract(epoch FROM clock_timestamp()) AS ts')[0]['ts']
    # Invalidate before contacting Git: a failed or interrupted fetch must not
    # leave a stale "nothing to publish" verdict behind.
    db.execute('INSERT INTO release_progress(project,target,observed_at) '
               'VALUES (%s,%s,to_timestamp(%s)) ON CONFLICT(project,target) '
               'DO UPDATE SET unpublished=NULL,observed_at=EXCLUDED.observed_at '
               'WHERE release_progress.observed_at IS NULL OR '
               'release_progress.observed_at <= EXCLUDED.observed_at',
               (project.name, project.target, started))
    error = None
    head = None
    try:
        _fetch_target(project)
        head = release_cutoff.commit_of(project.repo, '%s/%s' % (project.remote, project.target))
        if not _sha(head):
            error = 'invalid target head: %r' % (head,)
            head = None
    except Exception as exc:
        error = '%s: %s' % (type(exc).__name__, exc)
    with db.transaction() as tx:
        tx.execute('INSERT INTO release_progress(project,target) VALUES (%s,%s) '
                   'ON CONFLICT(project,target) DO NOTHING', (project.name, project.target))
        rows = tx.query('SELECT target_head,published_head,landing_sha,'
                        'extract(epoch FROM observed_at) AS observed_ts, '
                        'extract(epoch FROM coverage_changed_at) AS coverage_ts '
                        'FROM release_progress WHERE project=%s AND target=%s FOR UPDATE',
                        (project.name, project.target))
        row = rows[0]
        if row.get('coverage_ts') is not None and float(row['coverage_ts']) > float(started):
            return None
        if row.get('observed_ts') is not None and float(row['observed_ts']) > float(started):
            return False
        if error is not None:
            # Keep the last observed target head: a transient Git failure makes
            # coverage unknown, not the target head. Record the error so the
            # alert names it instead of a bare "target head unreadable".
            previous = row.get('target_head')
            tx.execute('UPDATE release_progress SET target_head=%s,unpublished=NULL, '
                       'observe_error=%s,observe_error_at=to_timestamp(%s),'
                       'observed_at=to_timestamp(%s),updated_at=clock_timestamp() '
                       'WHERE project=%s AND target=%s',
                       (previous if _sha(previous) else None, error, started,
                        started, project.name, project.target))
            return None
        pending = git_ahead(project.repo, head, row.get('published_head'), row.get('landing_sha'))
        tx.execute('UPDATE release_progress SET target_head=%s,unpublished=%s, '
                   'observe_error=NULL,observe_error_at=NULL,'
                   'observed_at=to_timestamp(%s),updated_at=clock_timestamp() '
                   'WHERE project=%s AND target=%s',
                   (head if _sha(head) else None, pending, started, project.name, project.target))
        return pending


def due_roles(cfg, db, *, now, horizon):
    """Roles needed for imminent canonical cutoffs and unreadable projects.

    A missing or unreadable coverage fact wakes the role at the cutoff too.
    `unknown` holds `(project, reason)` pairs: the alert carries the reason,
    so the cause is readable without the elected host's journal.
    """
    from . import release_cutoff
    block = getattr(cfg, 'release', None) or {}
    role = block.get('role')
    if not role:
        return set(), []
    due, unknown = set(), []
    try:
        projects = release_cutoff.projects(cfg)
    except Exception as exc:
        return {role}, [('release configuration',
                         'release configuration unreadable: %s: %s'
                         % (type(exc).__name__, exc))]
    for name, project in projects.items():
        try:
            rules, _ = release_cutoff.compiled_rules(cfg, name)
            # #9861: under packet-merge, unpublished content is due now
            imminent = (getattr(rules, 'on_packet_merge', False)
                        or rules.next_cutoff(now - 0.001) <= now + horizon)
        except Exception as exc:
            due.add(role)
            unknown.append((name, 'release rules unreadable: %s: %s'
                            % (type(exc).__name__, exc)))
            continue
        try:
            pending = unpublished(db, name, project.target)
        except Exception as exc:
            pending = None
            reason = ('coverage read failed: %s: %s'
                      % (type(exc).__name__, exc))
        else:
            reason = None
        if pending is None:
            unknown.append((name, reason or _coverage_reason(
                db, name, project.target)))
        if pending is not False and imminent:
            due.add(role)
    return due, unknown


def refresh_matching(cfg, db, slug, target):
    """Refresh matching configured targets after an external merge gesture."""
    from . import release_cutoff
    for project in release_cutoff.projects(cfg).values():
        if project.target != target or (project.github or '').lower() != slug.lower():
            continue
        db.execute('UPDATE release_progress SET unpublished=NULL,observed_at=clock_timestamp() '
                   'WHERE project=%s AND target=%s', (project.name, project.target))
        observe(db, project)
