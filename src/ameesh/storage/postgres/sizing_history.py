# SPDX-License-Identifier: AGPL-3.0-only
"""#5921: exact daily distributions, retained independently of raw readings.

Host distributions use readings; turn distributions use cgroup counters and
are assigned to the UTC day the turn started. Missing counters stay NULL.
Refreshes share the existing per-host gate lock with Hosts.record, so two
runners cannot publish an older aggregate over a newer one.

#9644: the host aggregate is a full pass over the day's readings (percentiles
cannot be merged exactly). Recomputing it on every reading was quadratic over
the day (260 ms per reading, 1.6 M readings at the hub). `refresh_host` now
refreshes at most once per period (10 min) per host and UTC day; the first
reading of a new day still builds the row, and `prune` runs only when that
row is created (once per host and day) instead of on every reading.

#9647: a day whose UTC start has left the raw-reading retention may have lost
part of its readings to the sliding seven-day purge. Its aggregate is the only
trace left, so it is never recomputed from the surviving readings: that would
replace a complete aggregate with a truncated one (maxima and samples lost).
"""
from __future__ import annotations

#: #9644 : au plus un recalcul de l'agrégat d'hôte par période et par jour.
#: L'agrégat sert à l'historique de dimensionnement, pas à la décision d'un
#: tour : dix minutes de retard sur la journée en cours ne perdent rien, et
#: une journée terminée est finalisée dès le premier relevé suivant.
HOST_REFRESH_PERIOD_S = 600.0

#: #9647 : la rétention des relevés bruts de `hosts.py` (sept jours glissants).
#: Une journée dont le début UTC n'est plus dans cette fenêtre peut avoir été
#: partiellement purgée ; son agrégat ne doit plus être recalculé.
RAW_RETENTION_DAYS = 7


def _day_in_raw_retention(db, day) -> bool:
    """La journée est-elle encore entièrement couverte par les relevés bruts ?

    #9647 : la purge est glissante (`sampled_at < now() - 7 days`). Tant que
    le début UTC de la journée est dans la fenêtre, aucun de ses relevés n'a
    pu être purgé ; après, une partie seulement peut subsister.
    """
    rows = db.query(
        "SELECT %s::date::timestamp AT TIME ZONE 'UTC'"
        " >= now() - make_interval(days => %s) AS retained",
        (day, RAW_RETENTION_DAYS))
    return bool(rows) and bool(rows[0]["retained"])


def _refresh_day(db, host, day) -> bool:
    """Recalcule l'agrégat d'une journée ; True quand la ligne est créée.

    #9647 : une journée partiellement purgée n'est pas recalculée — l'agrégat
    déjà écrit est la seule trace complète qui reste. La garde vaut aussi pour
    un relevé antidaté, qui passerait par le rafraîchissement direct.
    """
    if not _day_in_raw_retention(db, day):
        return False
    rows = db.query("""
        INSERT INTO host_resource_daily(host, day, host_metrics)
        SELECT %s, %s::date, jsonb_build_object(
            'samples', count(*),
            'memory_samples', count(mem_total_bytes - mem_available_bytes),
            'memory_p95_bytes', percentile_cont(0.95) WITHIN GROUP
                (ORDER BY mem_total_bytes - mem_available_bytes),
            'memory_max_bytes', max(mem_total_bytes - mem_available_bytes),
            'app_cpu_samples', count(app_cpu),
            'app_cpu_p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY app_cpu),
            'app_cpu_max', max(app_cpu),
            'concurrency_p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY turns_in_progress),
            'concurrency_max', max(turns_in_progress),
            'psi_cpu_some_p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY psi_cpu_some),
            'psi_cpu_some_max', max(psi_cpu_some),
            'psi_mem_some_p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY psi_mem_some),
            'psi_mem_some_max', max(psi_mem_some),
            'psi_mem_full_p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY psi_mem_full),
            'psi_mem_full_max', max(psi_mem_full),
            'psi_io_some_p95', percentile_cont(0.95) WITHIN GROUP (ORDER BY psi_io_some),
            'psi_io_some_max', max(psi_io_some))
          FROM host_resources
         WHERE host = %s
           AND sampled_at >= %s::date::timestamp AT TIME ZONE 'UTC'
           AND sampled_at < (%s::date + 1)::timestamp AT TIME ZONE 'UTC'
        HAVING count(*) > 0
        ON CONFLICT (host, day) DO UPDATE SET host_metrics = excluded.host_metrics,
                                             refreshed_at = now()
        RETURNING (xmax = 0) AS inserted
    """, (host, day, host, day, day))
    return bool(rows) and bool(rows[0].get("inserted"))


def refresh_host(db, host, day, period_s=HOST_REFRESH_PERIOD_S) -> bool:
    """Refresh the UTC day's host aggregate, at most once per period.

    Returns True when the row was created — the caller prunes the days out of
    retention only then (once per host and day), never on every reading.
    `host_metrics IS NOT NULL` keeps the first host reading of a day from
    being skipped by a `refresh_turns` insert that created the same row a
    moment earlier.

    A day is finalised once `refreshed_at` passes its midnight: until then
    its last readings (up to one period, or the readings written before a
    collector stop) are not in the aggregate. The next reading of any later
    day refreshes those pending days first, so a peak just before midnight is
    not lost. A reading dated in the past always refreshes its own day: past
    days are immutable, and a late reading must still be counted — unless the
    day has left the raw-reading retention: its beginning may then be purged,
    and recomputing it would truncate the only remaining trace (#9647).

    The gate is a separate lookup *before* the aggregate: a `NOT EXISTS` in
    the INSERT's WHERE would not skip the pass, because an aggregate without
    `GROUP BY` still returns one (zero-valued) row when its WHERE matches
    nothing — the row would then overwrite the day with zeros.
    """
    pending = db.query("""
        SELECT d.day FROM host_resource_daily d
         WHERE d.host = %s AND d.day < %s::date
           AND d.host_metrics IS NOT NULL
           AND d.refreshed_at < ((d.day + 1)::timestamp AT TIME ZONE 'UTC')
           -- Journée sans aucun relevé brut (purge complète, incident) :
           -- l'agrégat est la seule trace et ne doit pas être recalculé sur
           -- un ensemble vide (B #49740).
           AND EXISTS (SELECT 1 FROM host_resources r
                        WHERE r.host = d.host
                          AND r.sampled_at >= d.day::timestamp AT TIME ZONE 'UTC'
                          AND r.sampled_at < (d.day + 1)::timestamp AT TIME ZONE 'UTC')
           -- #9647 : la purge glissante peut n'avoir enlevé qu'une partie
           -- de la journée. Sa fin subsiste, mais la recalculer perdrait les
           -- maxima et les échantillons déjà agrégés du début : on ne
           -- finalise que si le début du jour est encore dans la rétention.
           AND (d.day::timestamp AT TIME ZONE 'UTC')
               >= now() - make_interval(days => %s)
         ORDER BY d.day
    """, (host, day, RAW_RETENTION_DAYS))
    for row in pending:
        _refresh_day(db, host, row["day"])
    fresh = db.query("""
        SELECT 1 AS found FROM host_resource_daily
         WHERE host = %s AND day = %s::date AND host_metrics IS NOT NULL
           AND %s::date >= (now() AT TIME ZONE 'UTC')::date
           AND refreshed_at > now() - make_interval(secs => %s)
    """, (host, day, day, float(period_s)))
    if fresh:
        return False
    return _refresh_day(db, host, day)


def refresh_turns(db, host, day) -> bool:
    """Refresh the day's turn aggregate on every closed turn (cheap: one
    indexed scan of the day's turns). Returns True when the day row is new,
    so the caller can prune the days out of retention once."""
    rows = db.query("""
        INSERT INTO host_resource_daily(host, day, turn_metrics)
        SELECT %s, %s::date, jsonb_build_object(
            'turns', count(*), 'memory_samples', count(memory_peak_bytes),
            'memory_p95_bytes', percentile_cont(0.95) WITHIN GROUP (ORDER BY memory_peak_bytes),
            'memory_max_bytes', max(memory_peak_bytes),
            'cpu_samples', count(cpu_usage_usec), 'cpu_usage_usec', sum(cpu_usage_usec))
          FROM turn_resources
         WHERE host = %s AND started_at >= %s::date::timestamp AT TIME ZONE 'UTC'
           AND started_at < (%s::date + 1)::timestamp AT TIME ZONE 'UTC'
        ON CONFLICT (host, day) DO UPDATE SET turn_metrics = excluded.turn_metrics
        RETURNING (xmax = 0) AS inserted
    """, (host, day, host, day, day))
    return bool(rows) and bool(rows[0].get("inserted"))


def prune(db):
    # Today and the preceding 89 UTC days. No deletion of turn_resources.
    db.execute("DELETE FROM host_resource_daily WHERE day < "
               "(now() AT TIME ZONE 'UTC')::date - 89", ())
