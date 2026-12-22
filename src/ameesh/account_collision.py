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
    # Missing migrations or unreadable provider observations leave the heuristic
    # available. No identity or underlying provider identifier leaves this module.
    try:
        identities = storage.of(db).accounts.provider_identities(now - MAX_AGE_S)
    except Exception:
        identities = []
    by_host = {}
    for item in identities:
        key = (item.get("harness"), item.get("account"), item.get("host"))
        if all(key) and item.get("identity"):
            by_host.setdefault(key, set()).add(item["identity"])
    found = {}
    keys = {(h, a) for h, a, _ in by_host}
    for h, a in keys:
        host_names = sorted(host for hh, aa, host in by_host if (hh, aa) == (h, a))
        for i, host in enumerate(host_names):
            for other in host_names[i + 1:]:
                left, right = by_host[h, a, host], by_host[h, a, other]
                if left.isdisjoint(right):
                    found.setdefault((h, a), set()).update((host, other))
    try:
        hosts = {r.get("name"): r.get("host") for r in operations.listing()
                 if r.get("name") and r.get("host")}
        readings = operations.latest_gauges(since_s=MAX_AGE_S, by_source=True)
    except Exception:
        readings, hosts = [], {}
    groups = {}
    registered_hosts = set(hosts.values())
    for row in readings:
        source = row.get("source")
        host = hosts.get(source) or (source if source in registered_hosts else None)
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
    for (harness, account, _key), rows in groups.items():
        for i, (host, stamp, row) in enumerate(rows):
            for other, other_stamp, other_row in rows[i + 1:]:
                if host == other or abs(stamp - other_stamp) > MAX_SEPARATION_S:
                    continue
                left = by_host.get((harness, account, host), set())
                right = by_host.get((harness, account, other), set())
                if left and right:
                    continue  # equal or different identities already settle this pair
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
            "(provider identities or divergent quota readings); consider naming each account after its owner"
            % (harness, account, ", ".join(hosts)))


def doctor_lines(cfg, db, now):
    declared = accounts.parse(getattr(cfg, "accounts", None) or {})
    names = {(h, p.name) for h, profiles in declared.items() for p in profiles}
    return ["warning — " + describe(h, a, hosts)
            for h, a, hosts in suspects(db, now)
            if cfg.host in hosts and (h, a) in names]
