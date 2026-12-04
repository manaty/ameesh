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


#: Legacy "usual hours" of a Member that declares no `working_hours`: every
#: day, 08:00-20:00 local. It is the same fail-safe as :func:`available` and
#: keeps forecasts readable while the availability cards are filled (#9787).
LEGACY_HOURS = {day: [(8 * 60, 20 * 60)] for day in DAYS}


def normalized_hours(value):
    """Normalized intervals from canonical tuples or `HH:MM-HH:MM` strings."""
    if value is None:
        return LEGACY_HOURS
    if not isinstance(value, dict):
        raise ValueError('working_hours must map weekdays to intervals')
    out = {}
    for day, windows in value.items():
        if day not in DAYS:
            raise ValueError('working_hours has an unknown weekday')
        if not isinstance(windows, (list, tuple)):
            raise ValueError('working_hours weekday values must be lists')
        parsed = []
        for window in windows:
            if isinstance(window, str):
                match = _WINDOW.fullmatch(window)
                if not match:
                    raise ValueError('working_hours intervals must be HH:MM-HH:MM')
                start, end = (int(match.group(1)) * 60 + int(match.group(2)),
                              int(match.group(3)) * 60 + int(match.group(4)))
            elif isinstance(window, (list, tuple)) and len(window) == 2:
                if any(isinstance(part, bool) or not isinstance(part, int)
                       for part in window):
                    raise ValueError('working_hours intervals must be integer minutes')
                start, end = int(window[0]), int(window[1])
            else:
                raise ValueError('working_hours intervals must be HH:MM-HH:MM '
                                 'or [start_minute, end_minute]')
            if not 0 <= start < end <= 24 * 60:
                raise ValueError('working_hours intervals must be nonempty and within a day')
            parsed.append((start, end))
        parsed.sort()
        if any(a[1] > b[0] for a, b in zip(parsed, parsed[1:])):
            raise ValueError('working_hours intervals must not overlap')
        out[day] = parsed
    return out


def _absent(day, dates):
    text = day.isoformat()
    return any(item['start'] <= text <= item['end'] for item in dates or ())


def availability_intervals(timezone, start_ts, hours=None, dates=(), *,
                           end_ts=None, days=3660):
    """Yield the local working intervals of a Member from `start_ts`.

    Each interval is a pair of UTC epoch seconds. A Member without
    `working_hours` uses the legacy 08:00-20:00 schedule. Absences remove
    whole local days. The generator is bounded to `days` local days; with
    `end_ts`, it stops once the next interval starts after it. An unreadable
    time zone raises ValueError: a caller that cannot date a human wait must
    say so rather than invent a delay.
    """
    try:
        zone = ZoneInfo(timezone)
    except Exception as exc:  # bad/absent zone, or no tz database
        raise ValueError('unreadable timezone %r' % (timezone,)) from exc
    calendar = normalized_hours(hours)
    cursor = dt.datetime.fromtimestamp(float(start_ts), zone)
    day = cursor.date()
    limit = int(days)
    if end_ts is not None:
        local_end = dt.datetime.fromtimestamp(float(end_ts), zone).date()
        limit = min(limit, max(1, (local_end - day).days + 2))
    for _ in range(limit):
        if not _absent(day, dates):
            midnight = dt.datetime.combine(day, dt.time(0), tzinfo=zone)
            for start_minute, end_minute in calendar.get(DAYS[day.weekday()], []):
                begin = midnight + dt.timedelta(minutes=start_minute)
                finish = midnight + dt.timedelta(minutes=end_minute)
                if end_ts is not None and begin.timestamp() >= float(end_ts):
                    return
                if finish.timestamp() > cursor.timestamp():
                    begin_ts = max(begin.timestamp(), cursor.timestamp())
                    if finish.timestamp() > begin_ts:
                        yield begin_ts, finish.timestamp()
        day += dt.timedelta(days=1)


def next_start(timezone, start_ts, hours=None, dates=()):
    """First working instant at or after `start_ts` (epoch seconds)."""
    for begin, finish in availability_intervals(timezone, start_ts, hours, dates):
        if finish > start_ts:
            return max(begin, float(start_ts))
    raise ValueError('no working time within the planning horizon')


def advance(timezone, start_ts, minutes, hours=None, dates=(), capacity=None):
    """Epoch seconds after `minutes` of working time from `start_ts`.

    `capacity` is the part-time percentage (#9787): at 50 %, two hours of work
    consume four hours of the calendar. A zero delay returns `start_ts`
    unchanged; a nonpositive capacity is an error (no availability).
    """
    need = float(minutes)
    if need <= 0:
        return float(start_ts)
    percent = 100.0 if capacity is None else float(capacity)
    if percent <= 0:
        raise ValueError('capacity must be positive to schedule working time')
    need *= 100.0 / percent
    for begin, finish in availability_intervals(timezone, start_ts, hours, dates):
        take = min(need, (finish - begin) / 60.0)
        need -= take
        if need <= 1e-9:
            return begin + take * 60.0
    raise ValueError('no working time within the planning horizon')


def elapsed_minutes(timezone, start_ts, end_ts, hours=None, dates=()):
    """Working minutes between two instants on the Member's calendar."""
    if end_ts <= start_ts:
        return 0.0
    total = 0.0
    for begin, finish in availability_intervals(
            timezone, start_ts, hours, dates, end_ts=end_ts):
        if begin >= end_ts:
            break
        total += (min(finish, end_ts) - max(begin, start_ts)) / 60.0
    return total
