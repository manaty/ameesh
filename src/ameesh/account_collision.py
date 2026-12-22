"""Non-blocking indications of account names used by different hosts."""

from . import accounts, storage

# Compare only near-simultaneous measurements; usage is a fraction, not percent.
MAX_AGE_S = 1800
MAX_SEPARATION_S = 300
USAGE_DIFFERENCE = 0.10
RESET_DIFFERENCE_S = 300


def suspects(db, now):
    """Return suspected collisions using shared database readings only.

    Source names must resolve to distinct registered hosts. Missing timestamps,
    anonymous sources and stale measurements cannot establish a comparison.
    """
    operations = storage.of(db).operations
    hosts = {r.get("name"): r.get("host") for r in operations.listing()
             if r.get("name") and r.get("host")}
    groups = {}
    for row in operations.latest_gauges(since_s=MAX_AGE_S, by_source=True):
        host = hosts.get(row.get("source"))
        stamp = row.get("produced_ts")
        if stamp is None:
            stamp = row.get("observed_ts")
        key = (row.get("harness"), row.get("account"), row.get("key"))
        if not host or not all(key) or stamp is None:
            continue
        stamp = float(stamp)
        if not 0 <= now - stamp <= MAX_AGE_S:
            continue
        groups.setdefault(key, []).append((host, stamp, row))
    found = {}
    for (harness, account, _key), rows in groups.items():
        for i, (host, stamp, row) in enumerate(rows):
            for other, other_stamp, other_row in rows[i + 1:]:
                if host == other or abs(stamp - other_stamp) > MAX_SEPARATION_S:
                    continue
                a, b = row.get("used"), other_row.get("used")
                ra, rb = row.get("resets_at_ts"), other_row.get("resets_at_ts")
                if ((a is not None and b is not None and
                     abs(float(a) - float(b)) > USAGE_DIFFERENCE) or
                    (ra is not None and rb is not None and
                     abs(float(ra) - float(rb)) > RESET_DIFFERENCE_S)):
                    found.setdefault((harness, account), set()).update((host, other))
    return [(h, a, sorted(hosts)) for (h, a), hosts in sorted(found.items())]


def describe(harness, account, hosts):
    return ("%s account %s: possibly different subscriptions on hosts %s "
            "(divergent quota readings); consider naming each account after its owner"
            % (harness, account, ", ".join(hosts)))


def doctor_lines(cfg, db, now):
    declared = accounts.parse(getattr(cfg, "accounts", None) or {})
    names = {(h, p.name) for h, profiles in declared.items() for p in profiles}
    return ["warning — " + describe(h, a, hosts)
            for h, a, hosts in suspects(db, now)
            if cfg.host in hosts and (h, a) in names]
