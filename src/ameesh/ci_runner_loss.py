# SPDX-License-Identifier: AGPL-3.0-only
"""Classify a completed CI job for the post-halt runner-loss alert (#9779)."""
from datetime import datetime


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
    if completed <= quiesce_started:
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
