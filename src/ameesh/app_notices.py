# SPDX-License-Identifier: AGPL-3.0-only
"""#9928 — one-shot notices from an application, without an open state.

`ameesh notify raise` models a durable condition: it stays open until
`resolve`, and the condition leaving the open set pushes a `resolved` line.
Several application emitters are not conditions at all: a grouped deadline
digest produced by a sweep, a human action to take, a deployment or
throughput event. Raised as alerts they stay open forever or send a
misleading resolution.

`ameesh notify send` writes one row in `app_notices` (migration 0650) and the
`alerts` pass of `ameesh notify` delivers it through the same deliverer as the
mesh's alerts: the human's avatar first (#7634), application routes, quiet
hours, the per-human rate limit, retries, the `notified` ledger and channel
fallbacks. A notice has no open state and never produces a `resolved` message;
the pass marks it `delivered` when it has been delivered once, so a restart
or a change of notifier host never re-sends it.

The vocabulary stays in the canon, never in the core: the notice type is a
type declared by the Application card's `alerts.types` block and its routes
are the card's `alerts.routes`, exactly as for `raise`. The refusals are the
same (`AppAlertRefused`): unknown application, type or route, bad recipient,
text or key, and `no_live_deliverer` with `require_live`.

`--key` is optional. With a key, a notice is deduplicated on
`(application, type, key)` while it is pending and for `NOTICE_DEDUP_S`
(one hour) after its delivery; without a key every send is a distinct notice.
A keyed notice that is still pending is returned as `pending` and the second
send writes nothing. The window counts from `delivered_at`, not from the
creation: a failed notice does not shadow the next attempt.
"""
from __future__ import annotations

from . import exploitation
from .app_alerts import (AppAlertRefused, HUMAN_RE, _alive_s, _canon_avatar,
                         _check_ident, _check_key, _covered_text, _native,
                         _no_deliverer_text, deliverer, normalize_text, policies)

#: the pseudo alert type the notifier sees for a notice (never `app_alert`:
#: a notice is not an open alert and must not appear in `notify list`)
NOTICE_TYPE = "app_notice"
#: the deduplication window of a keyed notice, from its delivery
NOTICE_DEDUP_S = 3600.0
#: how long delivered/failed rows are kept (dedup history and audit)
NOTICE_RETENTION_S = 30 * 86400.0

_COLUMNS = ("select id, app, type, key, recipient, route, urgent, text, sent_by,"
            " state, route_channels, avatar,"
            " extract(epoch from created_at)::float8 as created_ts,"
            " extract(epoch from delivered_at)::float8 as delivered_ts,"
            " extract(epoch from failed_at)::float8 as failed_ts"
            " from app_notices")


def _row(row) -> dict:
    row = dict(row)
    row["id"] = int(row["id"])
    row["urgent"] = bool(row.get("urgent"))
    row["created_ts"] = (float(row["created_ts"])
                         if row.get("created_ts") is not None else None)
    row["delivered_ts"] = (float(row["delivered_ts"])
                           if row.get("delivered_ts") is not None else None)
    row["failed_ts"] = (float(row["failed_ts"])
                        if row.get("failed_ts") is not None else None)
    return row


def _optional_key(key) -> str | None:
    """`None` when no key was asked; an empty or invalid key is still refused."""
    if key is None:
        return None
    return _check_key(key)


def _dedup(db, app: str, kind: str, key: str, now: float):
    """`(row, verdict)` for a keyed notice, or `(None, None)`.

    A pending row wins over the delivery window: queuing the same notice twice
    would deliver it twice. A delivered row within `NOTICE_DEDUP_S` is
    `deduplicated`; an older one or a failed one does not shadow a new send.
    """
    if key is None:
        return None, None
    rows = db.query(_COLUMNS + " where app = %s and type = %s and key = %s"
                    " and state = 'pending' order by id limit 1",
                    (app, kind, key))
    if rows:
        return _row(rows[0]), "pending"
    rows = db.query(_COLUMNS + " where app = %s and type = %s and key = %s"
                    " and state = 'delivered' and delivered_at >= to_timestamp(%s)"
                    " order by delivered_at desc, id desc limit 1",
                    (app, kind, key, float(now) - NOTICE_DEDUP_S))
    if rows:
        return _row(rows[0]), "deduplicated"
    return None, None


def send_notice(db, cfg, *, app: str, type: str, text: str,
                to: str | None = None, route: str | None = None,
                key: str | None = None, urgent: bool | None = None,
                actor: str | None = None, policy=None, require_live: bool = False,
                avatar: str | None = None, now: float | None = None) -> dict:
    """Queue one notice; return its row with a `state` verdict.

    `state` is `queued` (a new row is waiting for the `alerts` pass),
    `pending` (the same key is already queued) or `deduplicated` (the same key
    was delivered within `NOTICE_DEDUP_S`). Validation, canon reads, the
    deliverer snapshot and the liveness proof are those of
    `app_alerts.raise_alert`; nothing is written on a refusal.
    """
    import time as _time
    now = _time.time() if now is None else float(now)
    app, kind = _check_ident(app, type)
    key = _optional_key(key)
    body = normalize_text(text)
    if not body:
        raise AppAlertRefused("bad_text", "notice text: required")
    if policy is None:
        policy = policies(cfg).get(app)
    if policy is None:
        raise AppAlertRefused("unknown_app",
                              "application %s: no valid Application card declares "
                              "`alerts:` in the configured canons" % app)
    declared = policy.types.get(kind)
    if declared is None:
        raise AppAlertRefused("unknown_type",
                              "notice type %s is not declared by application %s "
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
    urgent = declared.urgent if urgent is None else bool(urgent)
    _native(db)
    channels = list(policy.routes[route]) if route is not None else None
    live = deliverer(db, to, channels=channels, now=now)
    if require_live and not live.get("live"):
        raise AppAlertRefused(
            "no_live_deliverer",
            "no `ameesh notify` beat fresh within %ds covers %s%s: the notice would "
            "wait undelivered (nothing written)" % (
                int(_alive_s()), _covered_text(to, route, channels),
                "" if live.get("live") is False
                else " (liveness unreadable: %s)" % live.get("error")))
    if to is not None and avatar is None:
        avatar = _canon_avatar(cfg, to)
    avatar = (str(avatar).strip() or None) if to is not None and avatar else None
    with db.transaction() as tx:
        if key is not None:
            # Serialise the dedup decision of one key across concurrent senders.
            # The notifier marks delivered without this lock (it does not insert),
            # so this only closes the double-queue race, not a delivery race.
            tx.query("select pg_advisory_xact_lock(hashtext(%s))",
                     ("app_notices|%s|%s|%s" % (app, kind, key),))
        existing, verdict = _dedup(tx, app, kind, key, now)
        if existing is not None:
            existing["state"] = verdict
            existing["deliverer"] = live
            return existing
        rows = tx.query(
            "insert into app_notices (app, type, key, recipient, route, urgent,"
            " text, sent_by, route_channels, avatar)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " returning id",
            (app, kind, key, to, route, urgent, body, actor, channels, avatar))
        notice_id = int(rows[0]["id"])
        row = _row(tx.query(_COLUMNS + " where id = %s", (notice_id,))[0])
    row["state"] = "queued"
    row["deliverer"] = live
    return row


# -- lecture et cycle de vie ------------------------------------------------

def pending(db) -> list:
    """The notices still to deliver, oldest first, without a page cap.

    A page would hide the newest notices behind an older queue; the same rule
    as the open application alerts (#8344 B2)."""
    return [_row(row) for row in db.query(
        _COLUMNS + " where state = 'pending' order by created_at, id")]


def get(db, notice_id: int) -> dict | None:
    rows = db.query(_COLUMNS + " where id = %s", (int(notice_id),))
    return _row(rows[0]) if rows else None


def mark_delivered(db, ids) -> int:
    """Mark pending notices delivered once (`state` and `delivered_at`).

    Conditional on `state = 'pending'`: a concurrent notifier that already
    delivered the row is not overwritten, and every row is delivered at most
    once."""
    ids = [int(value) for value in ids]
    if not ids:
        return 0
    statement = ("update app_notices set state = 'delivered',"
                 " delivered_at = clock_timestamp()"
                 " where id = any(%s) and state = 'pending'")
    params = (ids,)
    if hasattr(db, "execute"):
        return int(db.execute(statement, params) or 0)
    db.query(statement + " returning id", params)
    return len(ids)


def mark_failed(db, ids) -> int:
    """Close notices whose channel retries are exhausted (`state = 'failed'`)."""
    ids = [int(value) for value in ids]
    if not ids:
        return 0
    statement = ("update app_notices set state = 'failed',"
                 " failed_at = clock_timestamp()"
                 " where id = any(%s) and state = 'pending'")
    params = (ids,)
    if hasattr(db, "execute"):
        return int(db.execute(statement, params) or 0)
    db.query(statement + " returning id", params)
    return len(ids)


def prune(db, *, now: float | None = None) -> int:
    """Drop delivered/failed rows older than `NOTICE_RETENTION_S`."""
    import time as _time
    now = _time.time() if now is None else float(now)
    statement = ("delete from app_notices where state <> 'pending'"
                 " and coalesce(delivered_at, failed_at) < to_timestamp(%s)")
    if hasattr(db, "execute"):
        return int(db.execute(statement, (now - NOTICE_RETENTION_S,)) or 0)
    db.query(statement + " returning id", (now - NOTICE_RETENTION_S,))
    return 0


def as_alert(row: dict) -> dict:
    """The notice in the shape the notifier's delivery state expects.

    `type` is `app_notice`, never `app_alert`: it is never part of the open
    alert set and is never resolved by the `alerts` pass."""
    return {
        "schema": exploitation.ALERT_SCHEMA, "type": NOTICE_TYPE, "agent": None,
        "since": round(float(row["created_ts"]), 3), "value": None,
        "threshold": None, "detail": row.get("text"),
        "app": row.get("app"), "app_type": row.get("type"),
        "app_key": row.get("key"), "notice_id": int(row["id"]),
        "responsible": row.get("recipient"), "route": row.get("route"),
        "urgent": bool(row.get("urgent")),
        # #9789 : what the send read in the canon, for a deliverer without one
        "route_channels": list(row.get("route_channels") or ()) or None,
        "avatar": row.get("avatar") or None,
    }


# -- commande ----------------------------------------------------------------

def build_parser():
    import argparse
    parser = argparse.ArgumentParser(
        prog="ameesh notify send",
        description="#9928: queue a one-shot application notice; the `alerts` "
                    "pass of `ameesh notify` delivers it once, with the same "
                    "routes, avatar, quiet hours, rate limit and retries as an "
                    "alert, but without an open state or a resolution.")
    parser.add_argument("--app", required=True,
                        help="the application: id of its Application card")
    parser.add_argument("--type", required=True, dest="kind",
                        help="a notice type declared by the card (`alerts.types`)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", metavar="human:ID",
                        help="the human to notify (their avatar first, #7634)")
    target.add_argument("--route",
                        help="a team route declared by the card "
                             "(`alerts.routes`)")
    parser.add_argument("--key", default=None,
                        help="optional deduplication key: one pending notice per "
                             "(app, type, key), and no new one within %s after "
                             "the last delivery; without it every send is a "
                             "distinct notice" % _window_text())
    parser.add_argument("--severity", choices=("normal", "urgent"), default=None,
                        help="default: the type's declaration; only `urgent` "
                             "wakes the avatar at once")
    parser.add_argument("--text", required=True,
                        help="what the human reads, line breaks kept; `-` reads "
                             "standard input")
    parser.add_argument("--require-live", action="store_true",
                        help="refuse (exit 2, nothing written) when no live "
                             "`ameesh notify` covers the recipient")
    parser.add_argument("--actor", default=None,
                        help="who sends the notice (default: AGENT_MAIL_NAME)")
    parser.add_argument("--json", action="store_true", help="the row as JSON")
    return parser


def _window_text() -> str:
    seconds = int(NOTICE_DEDUP_S)
    if seconds % 86400 == 0:
        return "%d d" % (seconds // 86400)
    if seconds % 3600 == 0:
        return "%d h" % (seconds // 3600)
    return "%d s" % seconds


def main(argv: list) -> int:
    import json
    import os
    import sys
    from . import config as config_mod, db as db_mod
    args = build_parser().parse_args(argv)
    cfg = config_mod.load()
    actor = args.actor or os.environ.get("AGENT_MAIL_NAME") or None
    try:
        db = db_mod.open_db(cfg)
    except (db_mod.Unavailable, db_mod.DbError) as exc:
        print("error: database unreachable: %s" % exc, file=sys.stderr)
        return 1
    try:
        text = sys.stdin.read() if args.text == "-" else args.text
        urgent = None if args.severity is None else args.severity == "urgent"
        row = send_notice(db, cfg, app=args.app, type=args.kind, text=text,
                          to=args.to, route=args.route, key=args.key,
                          urgent=urgent, actor=actor,
                          require_live=args.require_live)
    except AppAlertRefused as exc:
        if args.json:
            print(json.dumps({"refused": exc.code, "reason": str(exc)}))
        print("ameesh notify send: refused (%s): %s" % (exc.code, exc),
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
        verb = {"queued": "queued (the `alerts` pass delivers it)",
                "pending": "already pending: nothing changes",
                "deduplicated": "already delivered within %s: nothing changes"
                                % _window_text()}
        print("%s/%s %s: %s" % (args.app, args.kind, args.key or "—",
                                verb[row["state"]]))
    live = row.get("deliverer") or {}
    if row["state"] == "queued" and not live.get("live"):
        print("warning: %s" % _no_deliverer_text(
            live, args.to, args.route, row.get("route_channels")), file=sys.stderr)
    return 0
