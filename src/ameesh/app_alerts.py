# SPDX-License-Identifier: AGPL-3.0-only
"""#8344 — alerts that an application raises and resolves itself.

`ameesh notify` used to push only the alerts derived from the mesh
(`ameesh alerts`). An application (a client of the module contract) had no way to
hand its own durable conditions to the same delivery: routes, avatar first
(#7634), rate limit per human, retries, the `notified` ledger, liveness.

The vocabulary lives in the canon, never in the core: an `Application` card
declares its alert types and its routes in an `alerts:` block:

    alerts:
      types:
        triage_stalled:              # lowercase letters, digits, `_`
          urgent: false              # optional; default false
      routes:
        triage-team: [team-slack]    # channels of the delivering host

A route names channels of `notify.channels` on the host that delivers the
alerts (the secrets stay in the host configuration); `desktop`, `slack` and
`app` need no declaration, as in `notify.routes`.

`raise_alert` opens one row per (application, type, deduplication key) in
`app_alerts` (migration 0612): a durable condition raised again while open
changes nothing, so it is pushed once. `resolve_alert` closes the open row
once. A raise after a resolution opens a new episode (`raised_at`). The
notifier's `alerts` pass reads the open rows (`alerts`) as `app_alert` alerts
whose key carries the episode: a resolution is the row leaving the open set,
and the ledger keeps one notification per episode and recipient.

Refusals (`AppAlertRefused`, a code and a reason) happen at raise time: an
unknown application, an undeclared type or route, a recipient that is not a
`human:<id>`. A refusal never reaches the notifier, so the mesh alerts keep
flowing.

#9789 (manaty/ameesh#7042): a raise tells whether a live deliverer exists (a
`notify_liveness` beat fresh within `notify_gap.ALIVE_S`: for the human of
`--to`, for one of the route's channels for `--route`) and `--require-live`
refuses before any write without one. The row keeps what the raise read in the canon (the route's
channels, the human's avatar), so a deliverer without a filesystem canon still
delivers. The text keeps its line breaks.

#10024 (manaty/ameesh#7278): `ameesh notify list` offers a bounded page per
application and alert type, with a stable opaque continuation — a keyset on
`(raised_at, app, type, key)`, so a row resolved between two pages neither
hides nor duplicates its neighbours. The historical output stays the default:
without `--limit` or `--cursor`, `--json` is still the bare array of at most
500 rows; with either flag it is `{alerts, complete, next_cursor, limit}`.
Listing delivers and resolves nothing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: the alert type the notifier sees; the application's own type is `app_type`
ALERT_TYPE = "app_alert"
#: the family named in `unreadable` when the table cannot be read: the
#: notifier then resolves none of these alerts on an absence it did not read
FAMILY = "app_alerts"
#: recipient prefix of a canon route (`route:<app>/<route>`): its own rate
#: bucket, its own ledger identity, never an avatar
ROUTE_PREFIX = "route:"

TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
ROUTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HUMAN_RE = re.compile(r"^human:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: a deduplication key: printable, no newline, bounded
KEY_MAX = 200
TEXT_MAX = 2000
#: #9789: control characters of a text line (tab and newline excluded)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class AppAlertRefused(ValueError):
    """A raise or resolve refused before any write (`code`, readable reason)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AlertType:
    name: str
    urgent: bool = False

    def to_dict(self) -> dict:
        return {"urgent": self.urgent}


@dataclass(frozen=True)
class AlertPolicy:
    """The `alerts:` block of one Application card."""
    types: dict = field(default_factory=dict)
    routes: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"types": {name: kind.to_dict() for name, kind in self.types.items()},
                "routes": {name: list(names) for name, names in self.routes.items()}}


def parse_alerts(raw) -> tuple:
    """`(AlertPolicy | None, [(code, message)])` for an `alerts:` block.

    No block: `(None, [])`. Every defect is named, so `canon check` refuses
    the card without blocking the agents (as `incident:`)."""
    if raw is None:
        return None, []
    defects: list = []
    if not isinstance(raw, dict):
        return None, [("application-alerts-invalid",
                       "Application card: `alerts` must be a mapping (types, routes)")]
    unknown = sorted(set(raw) - {"types", "routes"})
    if unknown:
        defects.append(("application-alerts-invalid",
                        "Application card: unknown key(s) in `alerts`: %s"
                        % ", ".join(map(str, unknown))))
    types: dict = {}
    raw_types = raw.get("types") or {}
    if not isinstance(raw_types, dict):
        defects.append(("application-alerts-type-invalid",
                        "Application card: `alerts.types` must be a mapping of type names"))
        raw_types = {}
    for name, spec in raw_types.items():
        name = str(name)
        if not TYPE_RE.fullmatch(name):
            defects.append(("application-alerts-type-invalid",
                            "Application card: alert type %r is not a lowercase name "
                            "(letters, digits, `_`; 64 characters at most)" % name))
            continue
        spec = {} if spec is None else spec
        if not isinstance(spec, dict) or set(spec) - {"urgent"}:
            defects.append(("application-alerts-type-invalid",
                            "Application card: alert type %s takes only `urgent`" % name))
            continue
        urgent = spec.get("urgent", False)
        if not isinstance(urgent, bool):
            defects.append(("application-alerts-type-invalid",
                            "Application card: `alerts.types.%s.urgent` must be true "
                            "or false" % name))
            continue
        types[name] = AlertType(name=name, urgent=urgent)
    routes: dict = {}
    raw_routes = raw.get("routes") or {}
    if not isinstance(raw_routes, dict):
        defects.append(("application-alerts-route-invalid",
                        "Application card: `alerts.routes` must be a mapping "
                        "{route: [channels]}"))
        raw_routes = {}
    for name, channels in raw_routes.items():
        name = str(name)
        if not ROUTE_RE.fullmatch(name):
            defects.append(("application-alerts-route-invalid",
                            "Application card: route %r is not a NAME" % name))
            continue
        if (not isinstance(channels, list) or not channels
                or not all(isinstance(c, str) and CHANNEL_RE.fullmatch(c)
                           for c in channels)):
            defects.append(("application-alerts-route-invalid",
                            "Application card: `alerts.routes.%s` must be a non-empty "
                            "list of channel names" % name))
            continue
        routes[name] = tuple(channels)
    return AlertPolicy(types=types, routes=routes), defects


# -- canon --------------------------------------------------------------------

def policies(cfg) -> dict:
    """`{application id: AlertPolicy}` of the configured canons, the default
    canon first (the first card of an id wins). An invalid card declares
    nothing: its alerts are refused until `canon check` is green."""
    from . import canon as canon_mod
    out: dict = {}
    for canon in canon_mod.load_configured(cfg) or ():
        if canon is None or not getattr(canon, "readable", True):
            continue
        for application in getattr(canon, "applications", ()) or ():
            policy = getattr(application, "alerts", None)
            if policy is None or not application.valid:
                continue
            out.setdefault(application.id, policy)
    return out


def route_id(app: str, route: str) -> str:
    return "%s%s/%s" % (ROUTE_PREFIX, app, route)


def is_route(recipient) -> bool:
    return isinstance(recipient, str) and recipient.startswith(ROUTE_PREFIX)


#: #9789 : séparateur des canaux portés par un destinataire de route
#: (`route:<app>/<route>#a,b`) ; ni `#` ni `,` n'entrent dans un nom de route
#: ou de canal (`ROUTE_RE`, `CHANNEL_RE`).
CARRIED_SEP = "#"


def route_recipient(base: str, channels) -> str:
    """`base`, suivi des canaux lus à la levée quand il y en a."""
    names = [str(name) for name in channels or () if CHANNEL_RE.fullmatch(str(name))]
    return "%s%s%s" % (base, CARRIED_SEP, ",".join(names)) if names else base


def split_route(recipient: str) -> tuple:
    """`(route:<app>/<route>, (canaux portés))` d'un destinataire de route."""
    base, _, carried = str(recipient).partition(CARRIED_SEP)
    return base, tuple(name for name in carried.split(",") if name)


def route_channels(cfg) -> dict:
    """`{route:<app>/<route>: (channel names)}` of the configured canons."""
    return {route_id(app, name): names
            for app, policy in policies(cfg).items()
            for name, names in policy.routes.items()}


# -- levée et résolution ------------------------------------------------------

def normalize_text(text, limit: int = TEXT_MAX) -> str:
    """The alert text, line breaks kept (#9789).

    Each line loses its control characters and its trailing spaces (its
    indentation stays: a nested list keeps its shape); runs of blank lines
    become one, leading and trailing ones go. A text over
    `limit` is cut and ends with `…`, so a list is never silently shortened."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: list = []
    for line in raw.split("\n"):
        line = _CONTROL_RE.sub(" ", line).rstrip()
        if line.strip() or (lines and lines[-1]):
            lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    body = "\n".join(lines)
    if len(body) > limit:
        body = body[:limit - 1].rstrip() + "…"
    return body


def deliverer(db, to: str | None = None, *, channels=(),
              now: float | None = None) -> dict:
    """Is a live `ameesh notify` there to deliver this alert? (#9789)

    `live` is True when a `notify_liveness` beat younger than
    `notify_gap.ALIVE_S` covers `to`, or, for a route, one of its `channels`
    (`notify_gap.beat_channels`: a human's beat proves none of the route's
    channels exists on that host). False when none does, None when the table
    cannot be read (nothing is proven either way). `host` and `seen_ts` (and
    `channel` for a route) name the freshest beat; `last_host`/`last_seen_ts`
    the last one, stale."""
    import time as _time
    from . import notify_gap, storage
    now = _time.time() if now is None else float(now)
    try:
        rows = storage.of(db).notify_liveness.latest()
    except Exception as exc:  # noqa: BLE001 — unreadable is no proof
        return {"live": None, "error": type(exc).__name__}
    wanted = ({to} if to is not None
              else {notify_gap.channel_id(name) for name in channels or ()})
    rows = [row for row in rows or () if row.get("human") in wanted]
    rows.sort(key=lambda row: float(row.get("seen_ts") or 0.0), reverse=True)
    if rows and float(rows[0].get("seen_ts") or 0.0) >= now - notify_gap.ALIVE_S:
        out = {"live": True, "host": rows[0].get("host"),
               "seen_ts": float(rows[0]["seen_ts"])}
        if to is None:
            out["channel"] = str(rows[0]["human"])[len(notify_gap.CHANNEL_PREFIX):]
        return out
    out: dict = {"live": False}
    if rows:
        out.update(last_host=rows[0].get("host"),
                   last_seen_ts=float(rows[0].get("seen_ts") or 0.0))
    return out


def _canon_avatar(cfg, human: str) -> str | None:
    """The avatar of `human` in the raiser's canon, or None (never fatal)."""
    from . import avatars
    try:
        return avatars.configured(cfg).get(human)
    except Exception:  # noqa: BLE001 — an unreadable canon makes no avatar
        return None


def _check_key(key) -> str:
    text = str(key or "").strip()
    if not text or len(text) > KEY_MAX or not text.isprintable():
        raise AppAlertRefused("bad_key", "deduplication key: 1 to %d printable characters, "
                              "on one line" % KEY_MAX)
    return text


def _check_ident(app, kind) -> tuple:
    from .config import NAME_RE
    app = str(app or "").strip()
    if not NAME_RE.fullmatch(app):
        raise AppAlertRefused("bad_app", "application: an Application card id expected")
    kind = str(kind or "").strip()
    if not TYPE_RE.fullmatch(kind):
        raise AppAlertRefused("bad_type", "alert type: a lowercase name expected")
    return app, kind


def _native(db) -> None:
    from . import storage
    if storage.is_remote(db):
        raise AppAlertRefused("native_only",
                              "application alerts need a native database connection")


def raise_alert(db, cfg, *, app: str, type: str, key: str, text: str,
                to: str | None = None, route: str | None = None,
                urgent: bool | None = None, actor: str | None = None,
                policy: AlertPolicy | None = None, require_live: bool = False,
                avatar: str | None = None, now: float | None = None,
                update: bool = False) -> dict:
    """Raise (or keep) the alert `(app, type, key)`; return its row.

    `state` is `raised` for a new episode, `open` when the same alert was
    already open (nothing changes: the condition is pushed once). The
    recipient is exactly one of `to` (`human:<id>`) and `route` (a route of
    the card). `urgent` defaults to the type's declaration; only an urgent
    alert wakes the human's avatar at once. `policy` replaces the canon read
    (tests, callers that already hold it), `avatar` the avatar read.

    #9789: `deliverer` reports the live deliverer (see `deliverer`);
    `require_live` refuses (`no_live_deliverer`) before any write when none
    is proven. The row keeps the route's channels and the human's avatar as
    read here, for a deliverer without a canon."""
    app, kind = _check_ident(app, type)
    key = _check_key(key)
    body = normalize_text(text)
    if not body:
        raise AppAlertRefused("bad_text", "alert text: required")
    if policy is None:
        policy = policies(cfg).get(app)
    if policy is None:
        raise AppAlertRefused("unknown_app",
                              "application %s: no valid Application card declares "
                              "`alerts:` in the configured canons" % app)
    declared = policy.types.get(kind)
    if declared is None:
        raise AppAlertRefused("unknown_type",
                              "alert type %s is not declared by application %s "
                              "(`alerts.types` of its card)" % (kind, app))
    if (to is None) == (route is None):
        raise AppAlertRefused("bad_recipient",
                              "one recipient: a human (`--to human:<id>`) or a route "
                              "of the card (`--route`)")
    if to is not None:
        to = str(to).strip()
        if not HUMAN_RE.fullmatch(to):
            raise AppAlertRefused("bad_recipient", "recipient: `human:<id>` expected")
    else:
        route = str(route).strip()
        if route not in policy.routes:
            raise AppAlertRefused("unknown_route",
                                  "route %s is not declared by application %s "
                                  "(`alerts.routes` of its card)" % (route, app))
    requested_urgent = None if urgent is None else bool(urgent)
    urgent = declared.urgent if requested_urgent is None else requested_urgent
    _native(db)
    channels = list(policy.routes[route]) if route is not None else None
    live = deliverer(db, to, channels=channels, now=now)
    if require_live and not live.get("live"):
        raise AppAlertRefused(
            "no_live_deliverer",
            "no `ameesh notify` beat fresh within %ds covers %s%s: the alert would "
            "wait undelivered (nothing written)" % (
                int(_alive_s()), _covered_text(to, route, channels),
                "" if live.get("live") is False
                else " (liveness unreadable: %s)" % live.get("error")))
    if to is not None and avatar is None:
        avatar = _canon_avatar(cfg, to)
    avatar = (str(avatar).strip() or None) if to is not None and avatar else None
    rows = db.query(
        "insert into app_alerts (app, type, key, recipient, route, urgent, text,"
        " raised_by, route_channels, avatar, snapshot_episode)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)"
        " on conflict (app, type, key) do update set"
        " recipient = excluded.recipient, route = excluded.route,"
        " urgent = case when app_alerts.resolved_at is not null then excluded.urgent else coalesce(%s, app_alerts.urgent) end, text = excluded.text,"
        " raised_by = case when app_alerts.resolved_at is not null then excluded.raised_by else app_alerts.raised_by end,"
        " raised_at = case when app_alerts.resolved_at is not null then clock_timestamp() else app_alerts.raised_at end,"
        " route_channels = case when app_alerts.resolved_at is not null then excluded.route_channels else app_alerts.route_channels end,"
        " avatar = case when app_alerts.resolved_at is not null then excluded.avatar else app_alerts.avatar end,"
        " snapshot_episode = case when app_alerts.resolved_at is not null then app_alerts.episode + 1 else app_alerts.snapshot_episode end,"
        " episode = case when app_alerts.resolved_at is not null then app_alerts.episode + 1 else app_alerts.episode end,"
        " revision = case when app_alerts.resolved_at is not null then 1 else app_alerts.revision + 1 end,"
        " resolved_at = null, resolved_by = null"
        " where app_alerts.resolved_at is not null or (%s"
        " and app_alerts.recipient is not distinct from excluded.recipient"
        " and app_alerts.route is not distinct from excluded.route"
        " and (app_alerts.text is distinct from excluded.text or app_alerts.urgent is distinct from coalesce(%s, app_alerts.urgent)))"
        " returning revision",
        (app, kind, key, to, route, urgent, body, actor, channels, avatar,
         requested_urgent, update, requested_urgent))
    row = get(db, app, kind, key) or {"app": app, "type": kind, "key": key}
    if not rows and update and (row.get("recipient") != to or row.get("route") != route):
        raise AppAlertRefused("recipient_changed", "update cannot change the recipient or route")
    row["state"] = ("updated" if rows and int(rows[0]["revision"]) > 1
                    else "raised" if rows else "open")
    row["deliverer"] = live
    return row


def _covered_text(to, route, channels) -> str:
    if to is not None:
        return to
    return "route %s (channels: %s)" % (route, ", ".join(channels or ()))


def _alive_s() -> float:
    from . import notify_gap
    return notify_gap.ALIVE_S


def resolve_alert(db, *, app: str, type: str, key: str,
                  actor: str | None = None) -> dict:
    """Close the open alert `(app, type, key)` once.

    `state` is `resolved` when this call closed it, `not_open` when no open
    alert has this key (already resolved, or never raised): nothing changes.
    No canon read: an alert whose type was since removed can still close."""
    app, kind = _check_ident(app, type)
    key = _check_key(key)
    _native(db)
    rows = db.query(
        "update app_alerts set resolved_at = clock_timestamp(), resolved_by = %s"
        " where app = %s and type = %s and key = %s and resolved_at is null"
        " returning app", (actor, app, kind, key))
    row = get(db, app, kind, key) or {"app": app, "type": kind, "key": key}
    row["state"] = "resolved" if rows else "not_open"
    return row


#: `ameesh notify list` (lot #10024): the historical default stays 500 rows;
#: a caller that pages asks for 1 to 1000 rows at a time
PAGE_DEFAULT = 500
PAGE_MAX = 1000
#: an opaque continuation is bounded before it reaches the database
CURSOR_MAX = 2048
_CURSOR_PREFIX = "v1."

_COLUMNS = ("app, type, key, recipient, route, urgent, episode, text, raised_by,"
            " route_channels, avatar, snapshot_episode, revision,"
            " extract(epoch from raised_at)::float8 as raised_ts,"
            " extract(epoch from resolved_at)::float8 as resolved_ts, resolved_by")
_SELECT = "select " + _COLUMNS + " from app_alerts"
#: `raised_us` is the exact keyset position of a row (microseconds since the
#: epoch): an integer, so the boundary needs no float round-trip
_POSITION_SELECT = ("select " + _COLUMNS +
                    ", (extract(epoch from raised_at) * 1000000)::bigint as raised_us"
                    " from app_alerts")


def _row(row) -> dict:
    """A read row; the canon snapshot only for the episode it was read for.

    #9789 (#50707): an N-1 writer reopening a resolved alert bumps `episode`
    (maybe towards another route or human) without writing the snapshot: the
    previous episode's channels and avatar must not route the new one."""
    row = dict(row)
    if row.get("snapshot_episode") is None or row.get("episode") is None \
            or int(row["snapshot_episode"]) != int(row["episode"]):
        row["route_channels"] = None
        row["avatar"] = None
    return row


def get(db, app: str, kind: str, key: str) -> dict | None:
    rows = db.query(_SELECT + " where app = %s and type = %s and key = %s",
                    (app, kind, key))
    return _row(rows[0]) if rows else None


def _read(db, select, *, app: str | None = None, kind: str | None = None,
          open_only: bool = True, after=None, limit: int | None = 500) -> list:
    where, params = [], []
    if open_only:
        where.append("resolved_at is null")
    if app:
        where.append("app = %s")
        params.append(app)
    if kind:
        where.append("type = %s")
        params.append(kind)
    if after is not None:
        # #10024: keyset on the full ordering tuple; a row resolved between
        # two pages simply leaves the set, without opening a hole
        position, after_app, after_kind, after_key = after
        where.append("(raised_at, app, type, key) >"
                     " (timestamptz 'epoch' + (%s::bigint * interval '1 microsecond'),"
                     " %s, %s, %s)")
        params.extend((int(position), after_app, after_kind, after_key))
    sql = select + (" where " + " and ".join(where) if where else "")
    sql += " order by raised_at, app, type, key"
    if limit is not None:
        sql += " limit %s"
        params.append(int(limit))
    return [_row(row) for row in db.query(sql, tuple(params))]


def listing(db, *, app: str | None = None, kind: str | None = None,
            open_only: bool = True, limit: int | None = 500) -> list:
    """The rows, oldest first; `limit=None` reads them all (the notifier's
    collection: a capped page would hide the newest alerts, #8344 B2).

    `kind` filters one alert type (the CLI's `--type`, #10024); `page` adds
    the bounded continuation."""
    return _read(db, _SELECT, app=app, kind=kind, open_only=open_only,
                 limit=limit)


def _encode_cursor(row: dict) -> str:
    import base64
    import json
    payload = [int(row["raised_us"]), str(row["app"]), str(row["type"]),
               str(row["key"])]
    raw = json.dumps(payload, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor) -> tuple:
    """`(raised_us, app, type, key)` of an opaque continuation token.

    Raises `ValueError` (the CLI answers code 2) for anything else: a cursor
    is only ever the bounded token `page` returned, never a caller's SQL
    fragment. The position is exact microseconds, so the keyset neither skips
    nor repeats a row on the boundary."""
    import base64
    import binascii
    import json
    invalid = ValueError("--cursor: a continuation token from "
                         "`ameesh notify list --json` expected")
    text = "" if cursor is None else str(cursor)
    if not text.startswith(_CURSOR_PREFIX) or len(text) > CURSOR_MAX:
        raise invalid
    token = text[len(_CURSOR_PREFIX):]
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4),
                               altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeError, ValueError):
        raise invalid from None
    if not isinstance(payload, list) or len(payload) != 4:
        raise invalid
    position, app, kind, key = payload
    if isinstance(position, bool) or not isinstance(position, int) \
            or not 0 <= position < 2 ** 62:
        raise invalid
    if any(not isinstance(value, str) or not value or len(value) > KEY_MAX
           or not value.isprintable() for value in (app, kind, key)):
        raise invalid
    return position, app, kind, key


def page(db, *, app: str | None = None, kind: str | None = None,
         open_only: bool = True, limit: int = PAGE_DEFAULT,
         cursor=None) -> dict:
    """One bounded page of the application alerts, oldest first (#10024).

    `complete` says no alert follows this page; otherwise `next_cursor` is
    the opaque continuation to pass back as `cursor`. The continuation is a
    keyset on `(raised_at, app, type, key)`: an alert resolved between two
    pages disappears without hiding or duplicating the following ones, and a
    new episode raised after the boundary shows up in a later page. Read
    only: nothing is delivered, resolved nor written."""
    if isinstance(limit, bool) or not isinstance(limit, int) \
            or limit < 1 or limit > PAGE_MAX:
        raise ValueError("--limit: between 1 and %d" % PAGE_MAX)
    after = None if cursor is None else decode_cursor(cursor)
    rows = _read(db, _POSITION_SELECT, app=app, kind=kind, open_only=open_only,
                 after=after, limit=limit + 1)
    complete = len(rows) <= limit
    rows = rows[:limit]
    next_cursor = None
    if not complete and rows:
        next_cursor = _encode_cursor(rows[-1])
    for row in rows:
        row.pop("raised_us", None)
    return {"alerts": rows, "complete": complete, "next_cursor": next_cursor,
            "limit": limit}


def alerts(db) -> list:
    """The open application alerts, in the shape of `exploitation.alerts`.

    `episode` (a counter bumped by every reopening) enters the alert key, so
    a raise after a resolution is a new alert and the `notified` ledger keeps
    one notification per episode — even for two episodes within the same
    second, which `since` (`raised_at`, for display) would not tell apart.
    Every open row is read, without a page cap: an alert beyond a page would
    never be delivered. The canon is not read here: a type removed from the
    card after its raise still resolves normally."""
    from . import exploitation
    out = []
    for row in listing(db, open_only=True, limit=None):
        out.append({
            "schema": exploitation.ALERT_SCHEMA, "type": ALERT_TYPE, "agent": None,
            "since": round(float(row["raised_ts"]), 3), "value": None,
            "threshold": None, "detail": row["text"], "app": row["app"],
            "app_type": row["type"], "app_key": row["key"],
            "app_episode": int(row["episode"]), "app_revision": int(row.get("revision") or 1),
            "responsible": row.get("recipient"), "route": row.get("route"),
            "urgent": bool(row.get("urgent")),
            # #9789 : ce que la levée a lu au canon, pour un livreur sans canon
            "route_channels": list(row.get("route_channels") or ()) or None,
            "avatar": row.get("avatar") or None})
    return out


# -- commande -----------------------------------------------------------------

#: the `ameesh notify` subcommands handled here (`send` is the one-shot
#: notice command, implemented by `app_notices`; it shares the canon and the
#: refusals of `raise`)
COMMANDS = ("raise", "resolve", "list", "send")


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(
        prog="ameesh notify",
        description="#8344: an application raises, resolves and lists its own "
                    "alerts; the `alerts` pass of `ameesh notify` pushes them.")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--app", required=True,
                       help="the application: id of its Application card")
        p.add_argument("--type", required=True, dest="kind",
                       help="an alert type declared by the card (`alerts.types`)")
        p.add_argument("--key", required=True,
                       help="deduplication key: one open alert per (app, type, key)")
        p.add_argument("--actor", default=None,
                       help="who raises or resolves (default: AGENT_MAIL_NAME)")
        p.add_argument("--json", action="store_true", help="the row as JSON")

    p = sub.add_parser("raise", help="raise an alert; an open one is left as is")
    common(p)
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", metavar="human:ID", help="the human to alert "
                        "(their avatar first, #7634)")
    target.add_argument("--route", help="a team route declared by the card "
                        "(`alerts.routes`)")
    p.add_argument("--severity", choices=("normal", "urgent"), default=None,
                   help="default: the type's declaration; only `urgent` wakes "
                        "the avatar at once")
    p.add_argument("--text", required=True,
                   help="what the human reads, line breaks kept; `-` reads "
                        "standard input")
    p.add_argument("--update", action="store_true", help="update text or severity of an open alert; recipient must match")
    p.add_argument("--require-live", action="store_true",
                   help="refuse (exit 2, nothing written) when no live "
                        "`ameesh notify` covers the recipient")
    p = sub.add_parser("resolve", help="resolve the open alert once")
    common(p)
    p = sub.add_parser("list", help="the application alerts")
    p.add_argument("--app", default=None)
    p.add_argument("--type", dest="kind", default=None,
                   help="only this alert type (`alerts.types` of the card)")
    p.add_argument("--all", action="store_true", help="resolved ones too")
    p.add_argument("--limit", type=int, default=None, metavar="N",
                   help="bounded page, 1 to %d (default %d); with --json it "
                        "returns {alerts, complete, next_cursor, limit}"
                        % (PAGE_MAX, PAGE_DEFAULT))
    p.add_argument("--cursor", default=None, metavar="TOKEN",
                   help="opaque continuation from a previous page's "
                        "next_cursor")
    p.add_argument("--json", action="store_true")
    return parser


def _line(row: dict) -> str:
    import time as _time
    who = row.get("recipient") or ("route %s" % row.get("route"))
    when = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(row["raised_ts"]))
    state = ("resolved %s" % _time.strftime("%Y-%m-%d %H:%M",
                                            _time.localtime(row["resolved_ts"]))
             if row.get("resolved_ts") is not None else "open")
    return "%s/%s %s → %s%s · raised %s · %s" % (
        row["app"], row["type"], row["key"], who,
        " (urgent)" if row.get("urgent") else "", when, state)


def main(argv: list) -> int:
    import json
    import os
    import sys
    if argv and argv[0] == "send":
        # #9928 : l'avis one-shot partage le canon, les refus et les lectures
        # de livreur de la levée, mais il n'ouvre aucune alerte et ne se
        # résout pas ; il vit dans `app_notices`.
        from . import app_notices
        return app_notices.main(list(argv[1:]))
    from . import config as config_mod, db as db_mod
    args = build_parser().parse_args(argv)
    cfg = config_mod.load()
    actor = getattr(args, "actor", None) or os.environ.get("AGENT_MAIL_NAME") or None
    try:
        db = db_mod.open_db(cfg)
    except (db_mod.Unavailable, db_mod.DbError) as exc:
        print("error: database unreachable: %s" % exc, file=sys.stderr)
        return 1
    try:
        if args.command == "list":
            if args.limit is None and args.cursor is None:
                # défaut historique : la liste nue, 500 lignes au plus
                rows = listing(db, app=args.app, kind=args.kind,
                               open_only=not args.all)
                if args.json:
                    print(json.dumps(rows, ensure_ascii=False))
                else:
                    for row in rows:
                        print(_line(row))
                    if not rows:
                        print("no application alert")
                return 0
            try:
                result = page(db, app=args.app, kind=args.kind,
                              open_only=not args.all,
                              limit=PAGE_DEFAULT if args.limit is None else args.limit,
                              cursor=args.cursor)
            except ValueError as exc:
                print("ameesh notify list: %s" % exc, file=sys.stderr)
                return 2
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
                return 0
            for row in result["alerts"]:
                print(_line(row))
            if not result["alerts"]:
                print("no application alert")
            elif result["complete"]:
                print("complete: %d application alert(s)" % len(result["alerts"]))
            else:
                print("truncated: %d application alert(s) on this page;"
                      " continue with --cursor %s"
                      % (len(result["alerts"]), result["next_cursor"]))
            return 0
        if args.command == "raise":
            text = sys.stdin.read() if args.text == "-" else args.text
            urgent = None if args.severity is None else args.severity == "urgent"
            row = raise_alert(db, cfg, app=args.app, type=args.kind, key=args.key,
                              text=text, to=args.to, route=args.route,
                              urgent=urgent, actor=actor,
                              require_live=args.require_live, update=args.update)
        else:
            row = resolve_alert(db, app=args.app, type=args.kind, key=args.key,
                                actor=actor)
    except AppAlertRefused as exc:
        if getattr(args, "json", False):
            print(json.dumps({"refused": exc.code, "reason": str(exc)}))
        print("ameesh notify %s: refused (%s): %s" % (args.command, exc.code, exc),
              file=sys.stderr)
        return 2
    except db_mod.DbError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    finally:
        db.close()
    if args.json:
        print(json.dumps(row, ensure_ascii=False))
    else:
        verb = {"raised": "raised", "updated": "updated", "open": "already open: nothing changes",
                "resolved": "resolved", "not_open": "not open: nothing changes"}
        print("%s/%s %s: %s" % (args.app, args.kind, args.key, verb[row["state"]]))
    live = row.get("deliverer") or {}
    if args.command == "raise" and not live.get("live"):
        # #9789 : la levée est écrite, mais personne ne la livrera tant
        # qu'aucun `ameesh notify` ne bat pour ce destinataire.
        print("warning: %s" % _no_deliverer_text(
            live, args.to, args.route, row.get("route_channels")), file=sys.stderr)
    return 0


def _no_deliverer_text(live: dict, to, route=None, channels=None) -> str:
    import time as _time
    if live.get("live") is None:
        return ("deliverer liveness unreadable (%s): delivery not proven"
                % live.get("error"))
    text = "no live `ameesh notify` covers %s: the alert waits undelivered" % (
        _covered_text(to, route, channels))
    if live.get("last_host"):
        text += " (last beat from %s on %s)" % (
            live["last_host"], _time.strftime(
                "%Y-%m-%d %H:%M", _time.localtime(live["last_seen_ts"])))
    return text
