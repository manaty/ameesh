# SPDX-License-Identifier: AGPL-3.0-only
"""Classify a completed CI job for the post-halt runner-loss alert (#9779)."""
from datetime import datetime, timedelta


def runner_loss_reason(job, runner_names, quiesce_started, annotations):
    """Return the reason to alert and rerun, or None for a nonmatching job.

    ``annotations`` is None when the annotations could not be read; an empty
    list means they were read successfully and contain no annotations.
    Invalid job data raises ValueError so an incomplete reading cannot silently
    clear the post-halt inspection.
    """
    if not isinstance(job, dict) or not isinstance(runner_names, (set, frozenset)):
        raise ValueError('invalid job or runner names')
    if not isinstance(quiesce_started, datetime) or quiesce_started.utcoffset() is None:
        raise ValueError('quiesce timestamp must be timezone aware')
    name = job.get('runner_name')
    conclusion = job.get('conclusion')
    if not isinstance(name, str) or not isinstance(conclusion, str):
        raise ValueError('missing job identity or conclusion')
    if name not in runner_names or conclusion not in ('failure', 'cancelled'):
        return None
    try:
        completed = datetime.fromisoformat(job['completed_at'].replace('Z', '+00:00'))
        if completed.utcoffset() is None:
            raise ValueError
        steps = job['steps']
        if not isinstance(steps, list) or any(not isinstance(s, dict) or
                                               not isinstance(s.get('status'), str)
                                               for s in steps):
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ValueError('invalid completed job') from None
    # GitHub timestamps have second precision; include the boundary second.
    if completed + timedelta(seconds=1) <= quiesce_started:
        return None
    if annotations is None:
        return 'annotations unreadable'
    if not isinstance(annotations, list) or any(
            not isinstance(a, dict) or not isinstance(a.get('message'), str)
            for a in annotations):
        raise ValueError('invalid annotations')
    for annotation in annotations:
        message = annotation['message'].lower()
        for marker in ('lost communication with the server', 'received a shutdown signal'):
            if marker in message:
                return marker
    if not any(step['status'] == 'completed' for step in steps):
        return 'no completed step'
    return None


def inspect_run(read, repo, run_id, runner_names, quiesce_started, *, run_attempt=None):
    """Return named loss events for a complete run; unreadable jobs fail closed.

    Annotation reads are intentionally different: failure to read them is
    itself a loss criterion, so it produces an event rather than clearing it.
    The caller must persist and deliver these events before marking inspection
    complete. This helper performs no network writes or reruns.
    """
    import re
    if (not isinstance(repo, str)
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or type(run_id) is not int or run_id < 1):
        raise ValueError('invalid repository or run')
    if run_attempt is not None and (type(run_attempt) is not int or run_attempt < 1):
        raise ValueError('invalid run attempt')
    path = ('repos/%s/actions/runs/%d/attempts/%d/jobs?per_page=100' % (repo, run_id, run_attempt)
            if run_attempt is not None else 'repos/%s/actions/runs/%d/jobs?per_page=100' % (repo, run_id))
    jobs, ids, count = [], set(), None
    for page in range(1, 101):
        data = read(path if page == 1 else path + '&page=%d' % page)
        if (not isinstance(data, dict) or type(data.get('total_count')) is not int
                or data['total_count'] < 0 or not isinstance(data.get('jobs'), list)
                or len(data['jobs']) > 100):
            raise ValueError('incomplete job listing')
        if count is None:
            count = data['total_count']
        if count != data['total_count']:
            raise ValueError('job listing changed')
        batch = data['jobs']
        for job in batch:
            if not isinstance(job, dict) or type(job.get('id')) is not int or job['id'] < 1 or job['id'] in ids:
                raise ValueError('invalid or duplicate job')
            ids.add(job['id'])
        jobs.extend(batch)
        if len(jobs) > count or (len(jobs) < count and len(batch) != 100):
            raise ValueError('incomplete job listing')
        if len(jobs) == count:
            break
    else:
        raise ValueError('job page budget exceeded')
    events = []
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError('invalid job')
        # Other jobs need no annotations. Completed jobs must have a known
        # identity even if they do not match, so malformed data is not lost.
        status = job.get('status')
        if status in ('queued', 'in_progress', 'waiting', 'pending', 'requested'):
            continue  # other jobs in the same workflow may still be running
        if status != 'completed':
            raise ValueError('invalid job status')
        job_id = job.get('id')
        if type(job_id) is not int or job_id < 1:
            raise ValueError('invalid job identity')
        name, conclusion = job.get('runner_name'), job.get('conclusion')
        if name is None and conclusion not in ('failure', 'cancelled'):
            continue
        if not isinstance(name, str) or not isinstance(conclusion, str):
            raise ValueError('missing job identity or conclusion')
        if name not in runner_names or conclusion not in ('failure', 'cancelled'):
            continue
        # The service credential has Actions and Administration read access,
        # but no Checks permission. Use the unreadable-annotations fallback.
        reason = runner_loss_reason(job, runner_names, quiesce_started, None)
        if reason:
            events.append({'repo': repo, 'run_id': run_id, 'job_id': job_id,
                           'runner_name': name, 'criterion': reason})
    return events


def inspect_runs(read, repo, runner_names, quiesce_started, *, max_runs=100, max_pages=100):
    """Inspect all live and recently completed runs for named loss events.

    GitHub can retain a run as in progress after one of its jobs finished.
    The run listing is intentionally bounded: a partial response requires a
    retry or manual intervention, never a successful empty inspection.
    """
    import re
    if (not isinstance(repo, str)
            or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or type(max_runs) is not int or max_runs < 1
            or type(max_pages) is not int or max_pages < 1
            or not isinstance(quiesce_started, datetime)
            or quiesce_started.utcoffset() is None):
        raise ValueError('invalid inspection parameters')
    seen = set()
    events = []
    pages_read = 0
    for status in ('queued', 'in_progress', 'requested', 'waiting', 'pending', 'completed'):
        path = 'repos/%s/actions/runs?status=%s&per_page=100' % (repo, status)
        page, count, listed, ids = 1, None, 0, set()
        while True:
            pages_read += 1
            if pages_read > max_pages:
                raise ValueError('workflow page budget exceeded')
            data = read(path if page == 1 else path + '&page=%d' % page)
            if (not isinstance(data, dict) or type(data.get('total_count')) is not int
                    or data['total_count'] < 0 or not isinstance(data.get('workflow_runs'), list)
                    or len(data['workflow_runs']) > 100):
                raise ValueError('incomplete workflow run listing')
            if count is None:
                count = data['total_count']
            if data['total_count'] != count:
                raise ValueError('workflow run listing changed')
            runs = data['workflow_runs']
            listed += len(runs)
            if listed > count or (listed < count and len(runs) != 100):
                raise ValueError('incomplete workflow run listing')
            for run in runs:
                if not isinstance(run, dict) or type(run.get('id')) is not int or run['id'] < 1 or run['id'] in ids:
                    raise ValueError('invalid or duplicate workflow run')
                ids.add(run['id'])
            for run in runs:
                if not isinstance(run, dict) or type(run.get('id')) is not int or run['id'] < 1:
                    raise ValueError('invalid workflow run')
                try:
                    updated = datetime.fromisoformat(run['updated_at'].replace('Z', '+00:00'))
                    if updated.utcoffset() is None:
                        raise ValueError
                except (KeyError, AttributeError, TypeError, ValueError):
                    raise ValueError('invalid workflow update timestamp') from None
                if ((status == 'completed' and updated < quiesce_started.replace(microsecond=0))
                        or run['id'] in seen):
                    continue
                seen.add(run['id'])
                if len(seen) > max_runs:
                    raise ValueError('workflow inspection budget exceeded')
                attempt, head = run.get('run_attempt'), run.get('head_sha')
                if (type(attempt) is not int or attempt < 1 or not isinstance(head, str)
                        or not re.fullmatch(r'[0-9a-f]{40}', head)):
                    raise ValueError('invalid workflow attempt or head')
                losses = inspect_run(read, repo, run['id'], runner_names, quiesce_started,
                                     run_attempt=attempt)
                if losses:
                    for loss in losses:
                        loss.update(run_attempt=attempt, head_sha=head)
                    events.extend(losses)
            if listed == count:
                break
            page += 1
    return events


def inspect_and_record(read, repo, runner_names, quiesce_started, host, queue):
    """Record every detected loss before the caller acknowledges inspection.

    Repeated inspections are safe: the queue deduplicates by repository, run
    attempt and job. An incomplete read or failed write propagates to the caller.
    """
    events = inspect_runs(read, repo, runner_names, quiesce_started)
    for event in events:
        queue.ci_runner_loss_emit(host, event)
    return events


def alerts(db):
    """Expose durable losses to the standard alert collector until resolved."""
    from .exploitation import _alert
    rows = db.query("SELECT repo,run_id,run_attempt,job_id,host,runner_name,state,"
                    "EXTRACT(EPOCH FROM detected_at) AS since FROM ci_vm_runner_loss "
                    "WHERE state IN ('pending','failed')")
    out = [_alert('ci_runner_lost', None, row['since'], None, None,
                   'Runner %s lost job %s for %s run %s attempt %s (%s).' % (
                       row['runner_name'], row['job_id'], row['repo'], row['run_id'],
                       row['run_attempt'], row['state']),
                   host=row['host'], repo=row['repo'], run_id=row['run_id'],
                   run_attempt=row['run_attempt'], job_id=row['job_id']) for row in rows]
    inspections = db.query(
        "SELECT epoch,host,repo,EXTRACT(EPOCH FROM deadline_at) AS since "
        "FROM ci_vm_loss_inspection WHERE state='indeterminate'")
    out.extend(_alert('ci_loss_inspection_indeterminate', None, row['since'], None, None,
                      'Runner loss inspection for %s epoch %s did not conclude.' %
                      (row['host'], row['epoch']), host=row['host'], repo=row['repo'],
                      epoch=row['epoch']) for row in inspections)
    return out
