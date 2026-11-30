# SPDX-License-Identifier: AGPL-3.0-only
"""Declared intervals in which numeric references cannot identify restored objects.

The declaration belongs to an installation, not to the software: it lives in
``<state_dir>/incident-references.json``. Intervals are inclusive. Missing
files mean there is no declared incident; invalid declarations raise instead
of silently allowing a potentially false association.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Interval:
    event_first: int
    event_last: int
    time_first: float
    time_last: float
    lots: tuple[int, ...] = ()

    def contains_event(self, event_id: int) -> bool:
        return self.event_first <= event_id <= self.event_last

    def contains_time(self, timestamp: float) -> bool:
        return self.time_first <= timestamp <= self.time_last

    def contains_lot_event(self, lot: int, timestamp: float) -> bool:
        return int(lot) in self.lots and self.contains_time(timestamp)


def contains_time(intervals: tuple[Interval, ...], timestamp: float) -> bool:
    return any(interval.contains_time(timestamp) for interval in intervals)


def detach_event(event: dict, intervals: tuple[Interval, ...]) -> dict:
    """Expose an affected event as history, without structured object references.

    Keep its cursor and project for stream ordering and visibility.  The original
    payload is text: consumers must not mistake its identifiers for current IDs.
    """
    if not any(interval.contains_event(int(event['id'])) for interval in intervals):
        return event
    detached = dict(event)
    historical = {key: event.get(key) for key in ('type', 'object', 'data')}
    detached.update(type='incident.detached', object='incident:unattached',
                    data={'status': 'post-incident, non rattaché',
                          'historical': json.dumps(historical, ensure_ascii=False,
                                                   sort_keys=True, default=str)})
    return detached


def _timestamp(value: str) -> float:
    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('incident timestamps must include a timezone')
    return date.timestamp()


def load(state_dir: str) -> tuple[Interval, ...]:
    path = os.path.join(state_dir, 'incident-references.json')
    try:
        with open(path, encoding='utf-8') as stream:
            declaration = json.load(stream)
    except FileNotFoundError:
        return ()
    if declaration.get('schema') != 'ameesh-incident-references/1':
        raise ValueError('unsupported incident reference declaration')
    intervals = []
    for item in declaration['intervals']:
        first, last = int(item['event_first']), int(item['event_last'])
        start, end = _timestamp(item['time_first']), _timestamp(item['time_last'])
        if first < 1 or first > last or start > end:
            raise ValueError('invalid incident reference interval')
        lots = tuple(int(lot) for lot in item.get('lots', ()))
        if any(lot < 1 for lot in lots):
            raise ValueError('invalid incident lot identifier')
        intervals.append(Interval(first, last, start, end, lots))
    return tuple(intervals)
