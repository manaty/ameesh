# SPDX-License-Identifier: AGPL-3.0-only
"""Direct GitHub evidence for a CI VM transition (#9779).

The caller supplies an uncached, authenticated API reader. Incomplete or
malformed listings are refusals, never evidence of an empty queue.
"""
import re


class Unreadable(RuntimeError):
    pass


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
            if status in BUSY_JOBS:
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
            if status == 'in_progress' or (status != 'completed' and name in runner_names):
                return False
    return True
