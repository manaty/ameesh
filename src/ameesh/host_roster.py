# SPDX-License-Identifier: AGPL-3.0-only
"""Version comparisons for the host roster; unknown is never called current."""
import re

_VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def version_tuple(value):
    match = _VERSION.fullmatch(value or "") if isinstance(value, str) else None
    return tuple(map(int, match.groups())) if match else None


def is_behind(version, minimum):
    current, wanted = version_tuple(version), version_tuple(minimum)
    return current < wanted if current is not None and wanted is not None else None


def host_behind(presence, fallback_version, minimum):
    sessions = (presence or {}).get("active_sessions") or []
    if not sessions:
        return is_behind(fallback_version, minimum)
    values = [is_behind(session.get("version"), minimum) for session in sessions]
    if any(value is True for value in values):
        return True
    return False if all(value is False for value in values) else None


def remote_views(cfg, db, only=None):
    """The deliberately small fleet metadata available to mediated agents."""
    from . import canon, storage
    snapshot = storage.of(db).hosts.roster()
    sessions = {row["host"]: row for row in snapshot["sessions"]}
    latest = {row["host"]: row for row in snapshot["latest"]}
    canons = canon.load_configured(cfg)
    names = set(sessions) | set(latest) | {row["host"] for row in snapshot["enrolled"]}
    for book in canons:
        names.update(host.title for host in book.hosts)
    if only:
        names = {only}
    out = []
    for name in sorted(names):
        session, sample = sessions.get(name) or {}, latest.get(name) or {}
        identity = sample if (sample.get("sampled_ts") or 0) > (session.get("last_seen_ts") or 0) else session
        fiche = canon.find_host(canons, name)
        minimum = snapshot.get("minimum_version")
        out.append({"schema": "ameesh-host/1", "host": name,
                    "responsible": fiche.responsible if fiche else None,
                    "online": bool(session.get("online") or sample.get("fresh")),
                    "connected_since_ts": session.get("connected_since_ts"),
                    "last_seen_ts": max(session.get("last_seen_ts") or 0, sample.get("sampled_ts") or 0) or None,
                    "ameesh_version": identity.get("ameesh_version"),
                    "ameesh_commit": identity.get("ameesh_commit"),
                    "active_sessions": session.get("active_sessions") or [],
                    "minimum_version": minimum,
                    "version_behind": host_behind(session, identity.get("ameesh_version"), minimum),
                    "limits": {}, "pressure": None, "history": []})
    return out
