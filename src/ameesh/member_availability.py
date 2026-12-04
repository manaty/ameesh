# SPDX-License-Identifier: AGPL-3.0-only
"""Validation and local-time evaluation of Member availability calendars."""
from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
_WINDOW = re.compile(r'^(\d\d):(\d\d)-(\d\d):(\d\d)$')


def working_hours(value):
    """Return normalized daily intervals; absent days mean closed.

    Intervals are local, half-open, and cannot span midnight; split those at
    midnight between two days. None means the legacy schedule was not declared.
    """
    if value is None:
        return None
    if not isinstance(value, dict) or any(day not in DAYS for day in value):
        raise ValueError('working_hours must map English weekdays to lists of HH:MM-HH:MM intervals')
    out = {}
    for day, windows in value.items():
        if not isinstance(windows, list):
            raise ValueError('working_hours weekday values must be lists')
        parsed = []
        for window in windows:
            match = _WINDOW.fullmatch(window) if isinstance(window, str) else None
            if not match:
                raise ValueError('working_hours intervals must be HH:MM-HH:MM')
            sh, sm, eh, em = map(int, match.groups())
            if sh > 23 or sm > 59 or eh > 24 or em > 59 or (eh == 24 and em):
                raise ValueError('working_hours interval has an invalid time')
            start, end = sh * 60 + sm, eh * 60 + em
            if start >= end:
                raise ValueError('working_hours intervals must end after they start on the same day')
            parsed.append((start, end))
        parsed.sort()
        if any(a[1] > b[0] for a, b in zip(parsed, parsed[1:])):
            raise ValueError('working_hours intervals must not overlap')
        out[day] = parsed
    return out


def capacity(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise ValueError('capacity must be a percentage from 0 to 100')
    return value


def absences(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError('absences must be a list of dated intervals')
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) - {'start', 'end', 'reason'}:
            raise ValueError('each absence must contain start, end and optionally reason')
        start, end = item.get('start'), item.get('end')
        try:
            if not isinstance(start, str) or not isinstance(end, str):
                raise ValueError()
            a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
            if a.isoformat() != start or b.isoformat() != end or a > b:
                raise ValueError()
        except ValueError:
            raise ValueError('absence start and end must be ordered ISO dates') from None
        if 'reason' in item and not isinstance(item['reason'], str):
            raise ValueError('absence reason must be text')
        result.append(dict(item))
    return result


def available(timezone, now, hours, dates):
    """Local calendar check. Dates are inclusive; no reason is returned."""
    try:
        local = now.astimezone(ZoneInfo(timezone))
    except Exception:
        # Match the legacy `in_usual_hours` fail-safe: an unreadable zone or an
        # out-of-range instant is no availability, never a crash.
        return False
    today = local.date().isoformat()
    if any(item['start'] <= today <= item['end'] for item in dates):
        return False
    if hours is None:
        return 8 <= local.hour < 20
    minute = local.hour * 60 + local.minute
    return any(start <= minute < end for start, end in hours.get(DAYS[local.weekday()], []))
