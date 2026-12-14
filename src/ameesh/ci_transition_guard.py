# SPDX-License-Identifier: AGPL-3.0-only
"""Direct GitHub evidence for a CI VM transition (#9779).

The caller supplies an uncached, authenticated API reader. Incomplete or
malformed listings are refusals, never evidence of an empty queue.
"""
import re


class Unreadable(RuntimeError):
    pass


# GitHub-hosted image labels, explicitly listed families and suffixes only
# (ubuntu-24.04-arm, macos-26-intel, windows-2025…); any other label, even
# shaped alike (`macos-26-gpu-custom`, `ubuntu-99-invented`), is unknown and
# never proof of hosted capacity (B ameesh-cx2 on #10554).
HOSTED_LABEL = re.compile(
    r'ubuntu-(latest|[0-9]{2}\.04)(-arm)?'
    r'|macos-(latest|[0-9]{2})(-(intel|large|xlarge))?'
    r'|windows-(latest|20[0-9]{2})|windows-11-arm')
LIVE = ('in_progress', 'queued', 'requested', 'waiting', 'pending')
BUSY_JOBS = ('queued', 'in_progress')


def _listing(data, key):
    if not isinstance(data, dict):
        raise Unreadable('invalid GitHub listing')
    count, items = data.get('total_count'), data.get(key)
    if (type(count) is not int or count < 0 or not isinstance(items, list)
            or count != len(items) or any(not isinstance(item, dict) for item in items)):
        raise Unreadable('incomplete GitHub listing')
    return items


def _labels(values, what):
    if not isinstance(values, list):
        raise Unreadable('invalid %s labels' % what)
    out = set()
    for value in values:
        name = value.get('name') if isinstance(value, dict) else value
        if not isinstance(name, str):
            raise Unreadable('invalid %s labels' % what)
        if name.strip():
            out.add(name.strip().casefold())
    return out


def _registered(runners):
    """Label sets of every registered runner, or None if any is unreadable."""
    known = []
    for runner in runners:
        if not isinstance(runner.get('labels'), list):
            return None
        known.append(_labels(runner['labels'], 'runner'))
    return known


def _github_hosted(job, known, runner_names):
    """#10554 (as #7935 in ci.py): a job asking only GitHub-hosted image
    labels that no registered self-hosted runner carries waits for GitHub's
    capacity and can never land on a target VM.

    Missing, empty or unknown labels (`gpu-custom`), `self-hosted`, an
    unreadable runner listing or a job already on a registered runner are
    ambiguous: the job still counts.
    """
    if known is None or job.get('labels') is None:
        return False
    labels = _labels(job['labels'], 'job')
    if not labels or not all(HOSTED_LABEL.fullmatch(label) for label in labels):
        return False
    if job.get('runner_name') in runner_names:
        return False
    return not any(labels <= runner for runner in known)


def before_drain(read, repo, runner_names, *, max_calls=100):
    """Return True only for a complete idle queue and exact idle target set.

    A bounded single-page read fails closed if GitHub reports more than 100
    results; it never silently treats a partial page as complete.
    """
    if (not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or not isinstance(runner_names, (set, frozenset)) or not runner_names
            or any(not isinstance(n, str) or not n for n in runner_names)):
        raise ValueError('invalid repository or runner identities')
    calls = 0

    def get(path):
        nonlocal calls
        calls += 1
        if calls > max_calls:
            raise Unreadable('GitHub read budget exceeded')
        try:
            return read(path)
        except Exception:
            raise Unreadable('GitHub read failed') from None

    runners = _listing(get('repos/%s/actions/runners?per_page=100' % repo), 'runners')
    matches = {}
    for runner in runners:
        name = runner.get('name')
        if not isinstance(name, str):
            raise Unreadable('invalid runner name')
        if name in runner_names:
            if name in matches or type(runner.get('busy')) is not bool or runner.get('status') not in ('online', 'offline'):
                raise Unreadable('invalid target runner')
            matches[name] = runner
    if set(matches) != runner_names:
        raise Unreadable('target runners missing')
    if any(r['busy'] or r['status'] != 'online' for r in matches.values()):
        return False
    known = _registered(runners)
    registered = {runner['name'] for runner in runners}

    runs = set()
    for status in LIVE:
        for run in _listing(get('repos/%s/actions/runs?status=%s&per_page=100'
                                % (repo, status)), 'workflow_runs'):
            run_id = run.get('id')
            if type(run_id) is not int or run_id < 1:
                raise Unreadable('invalid workflow run')
            runs.add(run_id)
    for run_id in sorted(runs):
        jobs = _listing(get('repos/%s/actions/runs/%d/jobs?per_page=100'
                            % (repo, run_id)), 'jobs')
        for job in jobs:
            status = job.get('status')
            if not isinstance(status, str) or status not in ('queued', 'in_progress', 'completed', 'waiting', 'pending', 'requested'):
                raise Unreadable('invalid job status')
            if status in BUSY_JOBS and not _github_hosted(job, known, registered):
                return False
    return True


def after_drain(read, repo, runner_names, *, max_calls=100):
    """Refuse halt while any active job runs or is assigned to this VM."""
    if (not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or not isinstance(runner_names, (set, frozenset)) or not runner_names
            or any(not isinstance(n, str) or not n for n in runner_names)):
        raise ValueError('invalid repository or runner identities')
    calls = 0

    def get(path):
        nonlocal calls
        calls += 1
        if calls > max_calls:
            raise Unreadable('GitHub read budget exceeded')
        try:
            return read(path)
        except Exception:
            raise Unreadable('GitHub read failed') from None

    runners = _listing(get('repos/%s/actions/runners?per_page=100' % repo), 'runners')
    if any(not isinstance(runner.get('name'), str) for runner in runners):
        raise Unreadable('invalid runner name')
    known = _registered(runners)
    registered = {runner['name'] for runner in runners}
    runs = set()
    for status in LIVE:
        for run in _listing(get('repos/%s/actions/runs?status=%s&per_page=100'
                                % (repo, status)), 'workflow_runs'):
            run_id = run.get('id')
            if type(run_id) is not int or run_id < 1:
                raise Unreadable('invalid workflow run')
            runs.add(run_id)
    for run_id in sorted(runs):
        for job in _listing(get('repos/%s/actions/runs/%d/jobs?per_page=100'
                                % (repo, run_id)), 'jobs'):
            status, name = job.get('status'), job.get('runner_name')
            if status not in ('queued', 'in_progress', 'completed', 'waiting', 'pending', 'requested'):
                raise Unreadable('invalid job status')
            if name is not None and not isinstance(name, str):
                raise Unreadable('invalid job runner')
            if status == 'in_progress' and not _github_hosted(job, known, registered | runner_names):
                return False
            if status != 'completed' and name in runner_names:
                return False
    return True


def halt_candidates(read, repo, runner_names, quiesce_started):
    """Freeze target runner and job evidence for a durable halt inspection.

    An incomplete API listing refuses authorization. The fallback covers every
    in-progress run when a busy runner has no identifiable job.
    """
    from datetime import datetime
    if (not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or not isinstance(runner_names, (set, frozenset)) or not runner_names
            or any(not isinstance(n, str) or not n for n in runner_names)
            or not isinstance(quiesce_started, datetime) or quiesce_started.utcoffset() is None):
        raise ValueError('invalid halt evidence parameters')
    runners = _listing(read('repos/%s/actions/runners?per_page=100' % repo), 'runners')
    found = {}
    for runner in runners:
        name = runner.get('name')
        if name in runner_names:
            if name in found or type(runner.get('busy')) is not bool:
                raise Unreadable('invalid target runner')
            found[name] = runner['busy']
    if set(found) != runner_names:
        raise Unreadable('target runners missing')
    busy = {name for name, value in found.items() if value}
    if not busy:
        return []
    in_progress = _listing(read('repos/%s/actions/runs?status=in_progress&per_page=100' % repo),
                           'workflow_runs')
    queued = _listing(read('repos/%s/actions/runs?status=queued&per_page=100' % repo),
                      'workflow_runs')
    runs = in_progress + queued
    candidates, matched, seen = [], set(), set()
    stamp = quiesce_started.isoformat()
    for run in runs:
        run_id, attempt, head = (run.get(k) for k in ('id', 'run_attempt', 'head_sha'))
        if (type(run_id) is not int or run_id < 1 or run_id in seen
                or type(attempt) is not int or attempt < 1 or not isinstance(head, str)
                or not re.fullmatch(r'[0-9a-f]{40}', head)):
            raise Unreadable('invalid run evidence')
        seen.add(run_id)
        jobs = _listing(read('repos/%s/actions/runs/%d/attempts/%d/jobs?per_page=100'
                             % (repo, run_id, attempt)), 'jobs')
        for job in jobs:
            status, name, job_id = job.get('status'), job.get('runner_name'), job.get('id')
            if status not in ('queued', 'in_progress', 'completed', 'waiting', 'pending', 'requested'):
                raise Unreadable('invalid job status')
            if status not in ('queued', 'in_progress') or name not in runner_names:
                continue
            if type(job_id) is not int or job_id < 1:
                raise Unreadable('invalid job evidence')
            timeout = job.get('timeout_minutes')
            if timeout is not None and (type(timeout) is not int or timeout < 1):
                raise Unreadable('invalid job timeout')
            candidates.append(dict(kind='job', run_id=run_id, run_attempt=attempt,
                                   head_sha=head, job_id=job_id, runner_name=name,
                                   timeout_minutes=timeout, quiesce_started=stamp))
            matched.add(name)
    if busy - matched:
        for run in in_progress:
            candidates.append(dict(kind='run', run_id=run['id'], run_attempt=run['run_attempt'],
                                   head_sha=run['head_sha'], runner_names=sorted(runner_names),
                                   quiesce_started=stamp))
        if not in_progress:
            raise Unreadable('busy runner has no in-progress runs to inspect')
    return candidates


def runners_online(read, repo, runner_names):
    """Prove every enrolled runner is online after an epoch-fenced resume."""
    if (not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or not isinstance(runner_names, (set, frozenset)) or not runner_names
            or any(not isinstance(n, str) or not n for n in runner_names)):
        raise ValueError('invalid runner identities')
    runners = _listing(read('repos/%s/actions/runners?per_page=100' % repo), 'runners')
    found = {}
    for runner in runners:
        name = runner.get('name')
        if name in runner_names:
            if name in found or runner.get('status') not in ('online', 'offline'):
                raise Unreadable('invalid target runner')
            found[name] = runner['status']
    if set(found) != runner_names:
        raise Unreadable('target runners missing')
    return all(status == 'online' for status in found.values())
