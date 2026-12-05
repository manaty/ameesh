# SPDX-License-Identifier: AGPL-3.0-only
"""Classify a completed CI job for the post-halt runner-loss alert (#9779) and
consume the persisted losses from the CI watcher (#9818)."""
from datetime import datetime, timedelta
import re

_REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')

#: States the CI watcher still decides on (#9818). `rerun_requested` is the
#: durable marker spent before the GitHub request; `failed` and `superseded`
#: are terminal for the consumer (the alert collector keeps `failed` visible).
CONSUMER_STATES = ('pending', 'rerun_requested')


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
                   run_attempt=row['run_attempt'], job_id=row['job_id'],
                   # #9818: a refused rerun is a new episode, not the pending
                   # loss already acknowledged (see exploitation.alert_key).
                   state=row['state']) for row in rows]
    inspections = db.query(
        "SELECT epoch,host,repo,EXTRACT(EPOCH FROM deadline_at) AS since "
        "FROM ci_vm_loss_inspection WHERE state='indeterminate'")
    out.extend(_alert('ci_loss_inspection_indeterminate', None, row['since'], None, None,
                      'Runner loss inspection for %s epoch %s did not conclude.' %
                      (row['host'], row['epoch']), host=row['host'], repo=row['repo'],
                      epoch=row['epoch']) for row in inspections)
    return out


def _repos(repos):
    """Valid, de-duplicated repository slugs of the CI watcher's perimeter."""
    return sorted({repo for repo in repos or ()
                   if isinstance(repo, str) and _REPO.fullmatch(repo)})


def due(db, repos):
    """Open losses of the watched repositories, grouped per run attempt (#9818).

    A group is ``(repo, run_id, run_attempt)``: GitHub's
    ``rerun-failed-jobs`` reruns the whole attempt, so one request covers every
    lost job of that attempt. Terminal rows of the attempt are returned with
    the group: a `failed` request already spent the one request, and a late
    loss must not replay it. Rows of an unwatched repository stay pending and
    remain visible through :func:`alerts`.
    """
    repos = _repos(repos)
    if not repos:
        return []
    rows = db.query(
        "SELECT l.repo,l.run_id,l.run_attempt,l.head_sha,l.state,l.job_id,l.host,"
        "l.runner_name,l.criterion FROM ci_vm_runner_loss l "
        "WHERE l.repo = ANY(%s) AND EXISTS ("
        "SELECT 1 FROM ci_vm_runner_loss o WHERE o.repo=l.repo "
        "AND o.run_id=l.run_id AND o.run_attempt=l.run_attempt "
        "AND o.state IN ('pending','rerun_requested')) "
        "ORDER BY l.detected_at, l.repo, l.run_id, l.run_attempt, l.job_id", (repos,))
    groups: dict = {}
    for row in rows:
        key = (row['repo'], int(row['run_id']), int(row['run_attempt']))
        groups.setdefault(key, []).append(row)
    return list(groups.values())


def _transition(db, repo, run_id, run_attempt, state, expected):
    """CAS one attempt's loss states; returns the changed rows (job ids)."""
    return db.query(
        "UPDATE ci_vm_runner_loss SET state=%s "
        "WHERE repo=%s AND run_id=%s AND run_attempt=%s AND state=ANY(%s) "
        "RETURNING job_id", (state, repo, run_id, run_attempt, list(expected)))


def _run_step(run, run_id, run_attempt, head_sha):
    """Decide one attempt group from the current GitHub run (#9818).

    ``settle`` when the following attempt already covers the demand, or the
    head moved; ``wait`` while the run cannot answer (still running, or an
    older attempt); ``rerun`` only for a completed run on the loss's own
    attempt and head. An incomplete reading raises ValueError: it must never
    authorize a rerun.
    """
    if not isinstance(run, dict) or run.get('id') != run_id:
        raise ValueError('invalid run response')
    current, status, head = run.get('run_attempt'), run.get('status'), run.get('head_sha')
    if (type(current) is not int or current < 1 or not isinstance(status, str)
            or not isinstance(head, str) or not head):
        raise ValueError('invalid run response')
    if current > run_attempt:
        return 'settle'          # the following attempt was observed
    if head != head_sha:
        return 'settle'          # the head moved: this loss cannot be re-run here
    if current < run_attempt or status != 'completed':
        return 'wait'
    return 'rerun'


def _claim(db, repo, run_id, run_attempt):
    """Atomically claim the one request of a (run, attempt) (#9818).

    The per-attempt advisory lock serializes concurrent watchers; under it the
    durable ``rerun_requested`` rows are the marker. The marker is committed
    before the caller sends the request. A loss inserted late is never a second
    claim: the next claimant reads the marker. Returns the claimed rows, or an
    empty list when a request was already spent (or the attempt is terminal).
    """
    key = 'ci-runner-rerun:%s:%s:%d' % (repo, run_id, run_attempt)
    with db.transaction() as tx:
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
        rows = tx.query(
            "SELECT state FROM ci_vm_runner_loss "
            "WHERE repo=%s AND run_id=%s AND run_attempt=%s FOR UPDATE",
            (repo, run_id, run_attempt))
        states = {row['state'] for row in rows}
        if not rows or states & {'rerun_requested', 'failed', 'superseded'}:
            return []
        return tx.query(
            "UPDATE ci_vm_runner_loss SET state='rerun_requested' "
            "WHERE repo=%s AND run_id=%s AND run_attempt=%s AND state='pending' "
            "RETURNING job_id", (repo, run_id, run_attempt))


def consume(db, repos, *, read, rerun, log=None, dry_run=False):
    """Consume #9779's persisted runner losses from the CI watcher (#9818).

    At most one ``rerun-failed-jobs`` request per (run, attempt): the
    ``pending -> rerun_requested`` transition is committed before the request,
    so a watcher restart, or a second watcher, never replays it. A refused or
    failed request moves the demand to ``failed`` -- the standard alert
    collector keeps exposing it, and no automatic replay is attempted. The
    demand is settled (``superseded``) by the following attempt observed, or by
    a run whose head has moved. Only a completed run on the loss's own attempt
    and head is rerun; every other reading waits or settles.

    ``read`` is the watcher's GitHub read function (``path -> JSON``) and
    ``rerun`` the Actions-write channel ``(repo, run_id)``. Both belong to the
    mesh's gh identity; the VM adapter token stays read-only. Returns the
    actions taken, for the caller's log.
    """
    if dry_run:
        return []
    log = log or (lambda _text: None)
    records = []
    for losses in due(db, repos):
        repo = losses[0]['repo']
        run_id = int(losses[0]['run_id'])
        attempt = int(losses[0]['run_attempt'])
        heads = {row['head_sha'] for row in losses}
        states = {row['state'] for row in losses}
        if len(heads) != 1:
            _transition(db, repo, run_id, attempt, 'failed', CONSUMER_STATES)
            log('runner loss %s run %s attempt %s: inconsistent heads; demand kept'
                % (repo, run_id, attempt))
            continue
        if 'failed' in states:
            # The one request of this (run, attempt) was already attempted and
            # refused: a late loss is kept as an alert, never a second request.
            if _transition(db, repo, run_id, attempt, 'failed', CONSUMER_STATES):
                log('runner loss %s run %s attempt %s: request already failed; '
                    'late loss kept' % (repo, run_id, attempt))
            continue
        try:
            run = read('repos/%s/actions/runs/%d' % (repo, run_id))
        except Exception as exc:  # noqa: BLE001 - une lecture ratée ne relance rien
            from . import plan_github
            if isinstance(exc, plan_github.GithubRateLimited):
                log('runner loss consumer: GitHub quota exhausted; losses kept')
                break
            if getattr(exc, 'status', None) in (404, 410):
                _transition(db, repo, run_id, attempt, 'failed', CONSUMER_STATES)
                log('runner loss %s run %s attempt %s: run disappeared; demand kept'
                    % (repo, run_id, attempt))
            else:
                log('runner loss %s run %s attempt %s: unreadable (%s); kept'
                    % (repo, run_id, attempt, type(exc).__name__))
            continue
        try:
            step = _run_step(run, run_id, attempt, next(iter(heads)))
        except ValueError:
            log('runner loss %s run %s attempt %s: invalid run response; kept'
                % (repo, run_id, attempt))
            continue
        if step == 'settle':
            if _transition(db, repo, run_id, attempt, 'superseded', CONSUMER_STATES):
                log('runner loss %s run %s attempt %s: settled by the following '
                    'attempt or a moved head' % (repo, run_id, attempt))
            continue
        if step == 'wait':
            continue
        if 'rerun_requested' in states:
            # One request per (run, attempt): a loss recorded after the request
            # is covered by it, never a second rerun.
            if _transition(db, repo, run_id, attempt, 'rerun_requested', ('pending',)):
                log('runner loss %s run %s attempt %s: covered by the request '
                    'already sent' % (repo, run_id, attempt))
            continue
        claimed = _claim(db, repo, run_id, attempt)
        if not claimed:
            # Another watcher spent the attempt's one request (or a terminal
            # row appeared): never send a second POST, even for a loss that
            # joined the group after this pass read it.
            continue
        try:
            rerun(repo, run_id)
        except Exception as exc:  # noqa: BLE001 - refus : demande gardée, alerte
            _transition(db, repo, run_id, attempt, 'failed', CONSUMER_STATES)
            log('runner loss %s run %s attempt %s: rerun refused (%s); demand kept'
                % (repo, run_id, attempt, ' '.join(str(exc).split())[:200]))
            records.append({'action': 'rerun_refused', 'repo': repo, 'run_id': run_id,
                            'run_attempt': attempt,
                            'jobs': [int(row['job_id']) for row in claimed]})
            continue
        log('runner loss %s run %s attempt %s: %d lost job(s), one rerun requested'
            % (repo, run_id, attempt, len(claimed)))
        records.append({'action': 'rerun', 'repo': repo, 'run_id': run_id,
                        'run_attempt': attempt,
                        'jobs': [int(row['job_id']) for row in claimed]})
    return records
