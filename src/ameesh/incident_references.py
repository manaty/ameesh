# SPDX-License-Identifier: AGPL-3.0-only
"""Declared intervals in which numeric references cannot identify restored objects.

The declaration belongs to an installation, not to the software: it lives in
the shared mechanics canon. Intervals are inclusive.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo
import time


@dataclass(frozen=True)
class Interval:
    event_first: int
    event_last: int | None
    time_first: float
    time_last: float | None
    lots: tuple[int, ...] = ()
    mail_ranges: tuple[tuple[int, int], ...] = ()
    decisions: tuple[int, ...] = ()
    source: str = ""
    expire: date = date.max

    def contains_event(self, event_id: int) -> bool:
        return self.event_first <= event_id and (self.event_last is None or event_id <= self.event_last)

    def contains_time(self, timestamp: float) -> bool:
        return self.time_first <= timestamp and (self.time_last is None or timestamp <= self.time_last)

    def contains_lot_event(self, lot: int, timestamp: float) -> bool:
        return int(lot) in self.lots and self.contains_time(timestamp)


def contains_time(intervals: tuple[Interval, ...], timestamp: float) -> bool:
    return any(interval.contains_time(timestamp) for interval in intervals)


def attached_lot_events(lot: int, events, intervals):
    """Only history that can be attributed to this restored lot."""
    return [event for event in events if not any(
        interval.contains_lot_event(lot, float(event.get('created_ts') or 0))
        for interval in intervals)]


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


def compile_bounds(value, where: str) -> Interval:
    """Validate every field at canon compilation time, including expired blocks."""
    from .mechanics import MechanicsError
    keys = {'event_first', 'event_last', 'time_first', 'time_last', 'lots',
            'mail_ranges', 'decisions', 'source', 'expire'}
    def bad(message):
        raise MechanicsError(where + ': ' + message)
    if not isinstance(value, dict) or set(value) != keys:
        bad('all declared keys are required; unknown keys are forbidden')
    def number(item):
        if type(item) is not int or item < 1:
            bad('identifiers must be positive integers')
        return item
    def stamp(item):
        if not isinstance(item, str):
            bad('timestamp must be an ISO string with timezone')
        try:
            result = datetime.fromisoformat(item.replace('Z', '+00:00'))
            if result.tzinfo is None or result.utcoffset() is None:
                raise ValueError()
            return result.timestamp()
        except (ValueError, OverflowError):
            bad('timestamp must be an ISO string with timezone')
    def numbers(item):
        if not isinstance(item, list) or len(item) != len(set(map(str, item))):
            bad('identifiers must be a list without duplicates')
        return tuple(number(x) for x in item)
    first = number(value['event_first'])
    last = number(value['event_last']) if value['event_last'] is not None else None
    start = stamp(value['time_first'])
    end = stamp(value['time_last']) if value['time_last'] is not None else None
    if (last is not None and first > last) or (end is not None and start > end):
        bad('interval endpoints are reversed')
    ranges = value['mail_ranges']
    if not isinstance(ranges, list):
        bad('mail_ranges must be a list')
    parsed_ranges = []
    for pair in ranges:
        if not isinstance(pair, list) or len(pair) != 2:
            bad('mail range must be a pair')
        lo, hi = map(number, pair)
        if lo > hi or any(lo <= b and a <= hi for a, b in parsed_ranges):
            bad('mail ranges must be ordered and disjoint')
        parsed_ranges.append((lo, hi))
    expiry = value['expire']
    try:
        if not isinstance(expiry, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', expiry):
            raise ValueError()
        expiry = date.fromisoformat(expiry)
    except ValueError:
        bad('expire must be an ISO date')
    source = value['source']
    if not isinstance(source, str) or not source.strip():
        bad('source must be nonempty text')
    return Interval(first, last, start, end, numbers(value['lots']),
                    tuple(parsed_ranges), numbers(value['decisions']), source, expiry)


def as_dict(interval: Interval) -> dict:
    def stamp(value):
        from datetime import timezone
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z')
    return {'event_first': interval.event_first, 'event_last': interval.event_last,
            'time_first': stamp(interval.time_first),
            'time_last': stamp(interval.time_last) if interval.time_last is not None else None,
            'lots': list(interval.lots), 'mail_ranges': [list(x) for x in interval.mail_ranges],
            'decisions': list(interval.decisions), 'source': interval.source,
            'expire': interval.expire.isoformat()}


def load(cfg, *, now: float | None = None) -> tuple[Interval, ...]:
    from . import canon, mechanics
    if cfg is not None and not canon.configured(cfg):
        return ()
    try:
        document = mechanics.configured(cfg)
    except mechanics.MechanicsError as exc:
        print('warning: post-incident reference bounds unavailable: %s' % exc,
              file=sys.stderr)
        return ()
    bounds = document.post_incident_bounds
    if bounds is None:
        return ()
    today = datetime.fromtimestamp(time.time() if now is None else now,
                                   ZoneInfo(document.timezone)).date()
    return (bounds,) if today <= bounds.expire else ()
