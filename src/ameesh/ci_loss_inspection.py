# SPDX-License-Identifier: AGPL-3.0-only
"""Restartable inspection of candidates frozen at CI halt authorization.

The caller supplies a GitHub candidate inspector and an autocommit queue.
The inspector returns (terminal, losses). Empty results cannot resolve an
unidentified candidate: the inspector must positively prove terminal status.
"""


def inspect_due(queue, now, inspect_candidate):
    """Advance each due obligation without holding a transaction over I/O."""
    results = []
    for obligation in queue.ci_inspection_due():
        epoch, scans = obligation['epoch'], obligation['scans']
        if now >= obligation['deadline_at']:
            state = queue.ci_inspection_complete_scan(epoch, scans, 'indeterminate')
            if state:
                results.append((epoch, state))
            continue
        candidates = obligation['candidates']
        if not isinstance(candidates, list) or not candidates:
            state = queue.ci_inspection_complete_scan(epoch, scans, 'open')
            if state:
                results.append((epoch, state))
            continue
        terminal = True
        for candidate in candidates:
            try:
                done, losses = inspect_candidate(obligation, candidate)
            except Exception:
                # Unreadable evidence is inconclusive, and observes the same
                # backoff as a readable but unfinished candidate.
                terminal = False
                continue
            if type(done) is not bool or not isinstance(losses, list):
                raise ValueError('invalid candidate inspection result')
            if not done:
                terminal = False
            for loss in losses:
                if not queue.ci_inspection_record_loss(epoch, obligation['host'], loss):
                    terminal = False
        state = 'closed' if terminal else 'open'
        state = queue.ci_inspection_complete_scan(epoch, scans, state)
        if state:
            results.append((epoch, state))
    return results


def github_candidate(read, obligation, candidate):
    """Prove one frozen job or fallback run terminal using read-only GitHub."""
    import re
    from datetime import datetime
    from .ci_runner_loss import inspect_run, runner_loss_reason

    if not isinstance(candidate, dict):
        raise ValueError('invalid candidate')
    repo = obligation['repo']
    run, attempt, head = (candidate.get(k) for k in ('run_id', 'run_attempt', 'head_sha'))
    if (not isinstance(repo, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            or type(run) is not int or run < 1 or type(attempt) is not int or attempt < 1
            or not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head)):
        raise ValueError('invalid candidate run')
    try:
        started = datetime.fromisoformat(candidate['quiesce_started'].replace('Z', '+00:00'))
        if started.utcoffset() is None:
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ValueError('invalid candidate timestamp') from None
    if candidate.get('kind') == 'job':
        job_id, name = candidate.get('job_id'), candidate.get('runner_name')
        if type(job_id) is not int or job_id < 1 or not isinstance(name, str) or not name:
            raise ValueError('invalid candidate job')
        job = read('repos/%s/actions/jobs/%d' % (repo, job_id))
        if (not isinstance(job, dict) or job.get('id') != job_id
                or job.get('run_id') != run):
            raise ValueError('invalid candidate response')
        if job.get('status') != 'completed' or not isinstance(job.get('conclusion'), str):
            return False, []
        if job.get('runner_name') != name:
            raise ValueError('candidate runner changed')
        reason = runner_loss_reason(job, {name}, started, None)
        event = {'repo': repo, 'run_id': run, 'run_attempt': attempt, 'head_sha': head,
                 'job_id': job_id, 'runner_name': name, 'criterion': reason}
        return True, [event] if reason else []
    if candidate.get('kind') == 'run':
        names = candidate.get('runner_names')
        if not isinstance(names, list) or not names or any(not isinstance(n, str) or not n for n in names):
            raise ValueError('invalid candidate runners')
        data = read('repos/%s/actions/runs/%d/attempts/%d' % (repo, run, attempt))
        if (not isinstance(data, dict) or data.get('id') != run
                or data.get('run_attempt') != attempt or data.get('head_sha') != head):
            raise ValueError('invalid candidate run response')
        if data.get('status') != 'completed' or not isinstance(data.get('conclusion'), str):
            return False, []
        losses = inspect_run(read, repo, run, set(names), started, run_attempt=attempt)
        for loss in losses:
            loss.update(run_attempt=attempt, head_sha=head)
        return True, losses
    raise ValueError('invalid candidate kind')
