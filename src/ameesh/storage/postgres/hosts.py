# SPDX-License-Identifier: AGPL-3.0-only
"""Pilote Postgres : ressources des hôtes, orphelins et visibilité (lot L31,
décision 0028, migration 0029).

Tout le SQL de L31 est ici : relevés `host_resources`, rattachement des
ressources d'un tour (`turn_resources`) et cache court de la règle de
visibilité (`visibility_checks`). Les modules métier (`ameesh.resources`,
`ameesh.orphans`, `ameesh.visibility`) ne portent que les décisions ; le SQL
reste dans l'interface de stockage (spec §10).

Les instants sont rendus en secondes epoch (`*_ts`), l'heure étant celle de
la base (`now()`) sauf quand un test la fournit.
"""
from __future__ import annotations

import json
import math
from contextlib import contextmanager
from typing import Any

from .. import interface
from ... import db as db_mod

#: #3631 : largeur des tranches de `host_resource_slots`, en secondes — la
#: même que `resources.LEND_SLOT_S` (10 min), la seule que `lend_basis` sait
#: servir par les tranches ; une autre largeur retombe sur l'historique.
SLOT_S = 600.0

#: une liste de textes passée en paramètre : `NULL` si vide/None, sinon un
#: JSON que l'instruction convertit en `text[]`
_ARRAY_SQL = "ARRAY(SELECT jsonb_array_elements_text(%s::jsonb))"


def _array(values) -> str | None:
    if values is None:
        return None
    return json.dumps(list(values))

#: colonnes d'un relevé de ressources, dans l'ordre de lecture
READING_COLUMNS = (
    "id, host, extract(epoch from sampled_at)::float8 AS sampled_ts, "
    "mem_available_bytes, swap_used_bytes, load1, cpu_count, disk_free_bytes, "
    "disk_path, turns_in_progress, tmp_path, tmp_fstype, tmp_size_bytes, tmp_used_bytes, "
    "on_ac, battery_percent, "
    # L159d (0061): shared host measure
    "mem_total_bytes, psi_cpu_some, psi_mem_some, psi_mem_full, psi_io_some, "
    "app_cpu, guest_cpu, cpu_window_s, guest_mem_bytes, "
    # #7687 (0589): live offloaded jobs of a lending host (`guest` runs)
    "guest_jobs, "
    # #8553 (0619): sha256 of the installed guest shell ("" none, NULL unknown)
    "guest_shell, "
    # #9585 (0620): protocol the installed shell speaks (NULL none/unknown)
    "guest_shell_protocol, "
    "lendable_cpu, lendable_memory_bytes, lendable_disk_bytes, "
    # #246 (0067): btrfs allocation
    "btrfs_unallocated_bytes, btrfs_metadata_headroom_bytes, "
    # #253 (0359): every filesystem the host writes to
    "volumes, "
    # L159e6 (0361): the guard's last restart, decoded by `_reading`
    "guard_restart::text AS guard_restart, "
    # #2814 (0469): the executor's own cgroup measure, decoded by `_reading`
    "cgroup::text AS cgroup, "
    # L159f (0069): host gate the executor obeys
    "ameesh_host_gate_state(host, gate_state) AS gate_state, gate_seq, gate_reason, "
    # #2022 (0455): processes and zombies, of the host and of the runner
    "procs_total, procs_zombie, runner_id, runner_procs, runner_zombies, "
    "ameesh_version, ameesh_commit"
)

#: L159d (and #246, L159f) columns written by `record`, in this order
MEASURE_COLUMNS = (
    "mem_total_bytes", "psi_cpu_some", "psi_mem_some", "psi_mem_full", "psi_io_some",
    "app_cpu", "guest_cpu", "cpu_window_s", "guest_mem_bytes", "guest_jobs",
    "guest_shell", "guest_shell_protocol",
    "lendable_cpu", "lendable_memory_bytes", "lendable_disk_bytes",
    "btrfs_unallocated_bytes", "btrfs_metadata_headroom_bytes",
    "gate_state", "gate_seq", "gate_reason",
    "ameesh_version", "ameesh_commit",
    "procs_total", "procs_zombie", "runner_id", "runner_procs", "runner_zombies",
)

def _volumes_param(volumes) -> str | None:
    """#253: the reading's filesystems as a JSON parameter, None without."""
    return json.dumps(list(volumes)) if volumes is not None else None


def _free_mem(reading) -> int | None:
    """`mem_available_bytes + guest_mem_bytes`, None if either is unknown.

    The same expression `lend_basis` reads over the history: SQL NULL
    propagates, so a reading with only one of the two measures does not
    count toward the minimum (L159d)."""
    mem = reading.get("mem_available_bytes")
    guest = reading.get("guest_mem_bytes")
    if mem is None or guest is None:
        return None
    return int(mem) + int(guest)


def _reading(row: dict) -> dict:
    """A reading as read back: `volumes` decoded (a driver may hand jsonb as
    text), [] when the reading predates 0359."""
    value = row.get("volumes")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    row["volumes"] = value if isinstance(value, list) else []
    # L159e6 (0361): `guard_restart` read as text (whatever the driver)
    if isinstance(row.get("guard_restart"), str):
        row["guard_restart"] = json.loads(row["guard_restart"])
    # #2814 (0469): the cgroup measure as a mapping, {} before the migration.
    # Une lecture étroite (#2851, disk_history) qui ne sélectionne pas la
    # colonne ne doit pas gagner la clé : on ne normalise que si elle est là.
    if "cgroup" in row:
        cgroup = row.get("cgroup")
        if isinstance(cgroup, str):
            try:
                cgroup = json.loads(cgroup)
            except ValueError:
                cgroup = None
        row["cgroup"] = cgroup if isinstance(cgroup, dict) else {}
    return row


#: colonnes d'une ressource de tour
TURN_COLUMNS = (
    "id, turn_id, agent, host, pgid, label, containers, cgroup, "
    "memory_peak_bytes, cpu_usage_usec, "
    "extract(epoch from started_at)::float8 AS started_ts, "
    "extract(epoch from ended_at)::float8 AS ended_ts, status"
)


_HOLD_COLUMNS = ("host, reason, author, work_id, "
                 "extract(epoch from created_at)::float8 AS created_ts, "
                 "extract(epoch from until)::float8 AS until_ts")

#: #10012: the linked lot, read with the hold; an absent row (N-1 writer,
#: deleted lot) leaves the work columns NULL and the alert family skips it.
_LINKED_HOLD_COLUMNS = (
    "h.host, h.reason, h.author, h.work_id, "
    "extract(epoch from h.created_at)::float8 AS created_ts, "
    "extract(epoch from h.until)::float8 AS until_ts, "
    "w.state AS work_state, w.title AS work_title, w.app AS project")


class Hosts(interface.HostResources):

    def holds(self) -> list[dict]:
        return self.db.query("SELECT " + _HOLD_COLUMNS + " FROM host_holds "
                             "WHERE until > now() ORDER BY host")

    def linked_holds(self) -> list[dict]:
        return self.db.query(
            "SELECT " + _LINKED_HOLD_COLUMNS + " FROM host_holds h "
            "LEFT JOIN work_items w ON w.id = h.work_id "
            "WHERE h.work_id IS NOT NULL ORDER BY h.host")

    def hold(self, host, *, reason, author, seconds=None, until_ts=None,
             work_id=None) -> dict | None:
        # #254 r2: the end is computed and bounded on database time, and the
        # history row is written in the same transaction.
        # #10012: `work_id` is the lot the hold waits on (NULL: no link).
        with self.db.transaction() as tx:
            rows = tx.query(
                """
                INSERT INTO host_holds (host, reason, author, work_id, created_at, until)
                SELECT %s, %s, %s, %s, t.at, t.until
                  FROM (SELECT now() AS at,
                               coalesce(now() + make_interval(secs => %s::float8),
                                        to_timestamp(%s::float8)) AS until) AS t
                 WHERE t.until > t.at AND t.until <= t.at + interval '24 hours'
                ON CONFLICT (host) DO UPDATE SET
                    reason = excluded.reason, author = excluded.author,
                    work_id = excluded.work_id,
                    created_at = excluded.created_at, until = excluded.until
                RETURNING """ + _HOLD_COLUMNS,
                (host, reason, author, work_id,
                 None if seconds is None else float(seconds),
                 None if until_ts is None else float(until_ts)))
            if rows:
                tx.execute("INSERT INTO host_hold_events (host, action, author, reason, until) "
                           "SELECT host, 'hold', author, reason, until FROM host_holds "
                           "WHERE host = %s", (host,))
        return rows[0] if rows else None

    def release(self, host, *, author) -> bool:
        with self.db.transaction() as tx:
            gone = bool(tx.query("DELETE FROM host_holds WHERE host = %s RETURNING host",
                                 (host,)))
            if gone:
                tx.execute("INSERT INTO host_hold_events (host, action, author) "
                           "VALUES (%s, 'release', %s)", (host, author))
        return gone

    def hold_events(self, host=None) -> list[dict]:
        return self.db.query(
            "SELECT id, host, action, author, reason, extract(epoch from until)::float8 "
            "AS until_ts, extract(epoch from at)::float8 AS at_ts FROM host_hold_events"
            + (" WHERE host = %s" if host else "") + " ORDER BY id",
            (host,) if host else ())

    @contextmanager
    def gate_guard(self, host):
        # Independent connection: the durable effect intent must stay
        # committed while the gate lock spans the synchronous host call.
        gate_db = db_mod.connect(self.db.cfg)
        try:
            with gate_db.transaction() as tx:
                self._lock_gate(tx, host)
                yield Hosts(tx)
        finally:
            gate_db.close()

    @staticmethod
    def _lock_gate(tx, host):
        tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                 ("host-gate:" + host,))

    def record(self, reading) -> dict:
        with self.db.transaction() as tx:
            self._lock_gate(tx, reading.get("host") or "")
            return Hosts(tx)._record(reading)

    def _record(self, reading) -> dict:
        rows = self.db.query(
            """
            INSERT INTO host_resources
                (host, mem_available_bytes, swap_used_bytes, load1, cpu_count,
                 disk_free_bytes, disk_path, turns_in_progress,
                 tmp_path, tmp_fstype, tmp_size_bytes, tmp_used_bytes,
                 on_ac, battery_percent, volumes, guard_restart, cgroup,
                 key_consumers, """
            + ", ".join(MEASURE_COLUMNS) + """)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                    %s::jsonb, %s::jsonb, %s::jsonb, """
            + ", ".join(["%s"] * len(MEASURE_COLUMNS)) + """)
            RETURNING """ + READING_COLUMNS,
            (reading.get("host") or "", reading.get("mem_available_bytes"),
             reading.get("swap_used_bytes"), reading.get("load1"),
             reading.get("cpu_count"), reading.get("disk_free_bytes"),
             reading.get("disk_path"), reading.get("turns_in_progress"),
             reading.get("tmp_path"), reading.get("tmp_fstype"),
             reading.get("tmp_size_bytes"), reading.get("tmp_used_bytes"),
             reading.get("on_ac"), reading.get("battery_percent"),
             _volumes_param(reading.get("volumes")),
             None if reading.get("guard_restart") is None
             else json.dumps(reading["guard_restart"]),
             json.dumps(reading.get("cgroup") or {}, ensure_ascii=False),
             # #11660 (0674): key holders, only on a scanning reading
             None if reading.get("key_consumers") is None
             else json.dumps(reading["key_consumers"], ensure_ascii=False),
             *(reading.get(column) for column in MEASURE_COLUMNS)),
        )
        # #3631 : la tranche est écrite dans la MÊME transaction que le relevé
        # — elle ne peut pas manquer à un relevé publié, ni exister sans lui.
        sample = rows[0]
        process_id = reading.get("presence_process_id")
        if process_id:
            # First lock only this host's rows; record() holds its gate lock.
            self.db.execute(
                "UPDATE host_sessions SET disconnected_at = last_seen_at "
                "WHERE host = %s AND disconnected_at IS NULL AND expires_at < now()",
                (reading.get("host") or "",))
            # A change in the reported build starts a new session so the old
            # identity remains attached to the interval in which it was seen.
            self.db.execute(
                "UPDATE host_sessions SET disconnected_at = last_seen_at "
                "WHERE host = %s AND process_id = %s AND disconnected_at IS NULL "
                "AND (ameesh_version IS DISTINCT FROM %s OR ameesh_commit IS DISTINCT FROM %s)",
                (reading.get("host") or "", process_id, reading.get("ameesh_version"),
                 reading.get("ameesh_commit")))
            self.db.execute(
                "INSERT INTO host_sessions (host, process_id, runner_id, connected_at, "
                "last_seen_at, expires_at, ameesh_version, ameesh_commit) "
                "VALUES (%s, %s, %s, now(), now(), now() + make_interval(secs => %s), %s, %s) "
                "ON CONFLICT (host, process_id) WHERE disconnected_at IS NULL DO UPDATE "
                "SET last_seen_at = excluded.last_seen_at, expires_at = excluded.expires_at, "
                "alerted_minimum = CASE WHEN host_sessions.ameesh_version IS DISTINCT FROM "
                "excluded.ameesh_version THEN NULL ELSE host_sessions.alerted_minimum END, "
                "ameesh_version = excluded.ameesh_version, ameesh_commit = excluded.ameesh_commit",
                (reading.get("host") or "", process_id, reading.get("runner_id"),
                 float(reading.get("presence_ttl_s") or 180),
                 reading.get("ameesh_version"), reading.get("ameesh_commit")))
            from ... import host_roster
            policy = self.minimum_version()
            if host_roster.is_behind(reading.get("ameesh_version"), policy) is True:
                changed = self.db.query(
                    "INSERT INTO host_version_alerts (host, ameesh_version, minimum_version) "
                    "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING host",
                    (reading.get("host") or "", reading.get("ameesh_version"), policy))
                if changed:
                    self.db.execute(
                        "INSERT INTO ameesh_events (type, object, data) "
                        "VALUES ('host.version_behind', %s, %s::jsonb)",
                        ("host:" + (reading.get("host") or ""),
                         json.dumps({"version": reading.get("ameesh_version"),
                                     "minimum_version": policy})))
            # Clean other hosts only after locking our own rows. SKIP LOCKED
            # avoids a cross-host lock cycle between concurrent publishers.
            self.db.execute(
                "UPDATE host_sessions SET disconnected_at = last_seen_at "
                "WHERE id IN (SELECT id FROM host_sessions "
                "WHERE disconnected_at IS NULL AND expires_at < now() "
                "ORDER BY expires_at, id FOR UPDATE SKIP LOCKED LIMIT 100)", ())
        # Amortize retention work; never delete active or recently closed sessions.
        self.db.execute(
            "DELETE FROM host_sessions WHERE id IN (SELECT id FROM host_sessions "
            "WHERE disconnected_at < now() - interval '30 days' "
            "ORDER BY disconnected_at, id FOR UPDATE SKIP LOCKED LIMIT 100)", ())
        sampled_ts = float(sample.get("sampled_ts") or 0.0)
        slot_start = math.floor(sampled_ts / SLOT_S) * SLOT_S
        free_mem = _free_mem(reading)
        # #3631 (relecture) : les relevés d'un exécuteur peuvent omettre
        # `app_cpu` (premier relevé, part invitée inconnue). psycopg envoie
        # alors NULL sans type et `CASE WHEN %s IS NULL` / `to_timestamp(%s)`
        # n'ont pas de contexte pour le déduire (IndeterminateDatatype, $4) :
        # le relevé — donc la tranche — était perdu. Les mêmes flottants sont
        # donc typés explicitement, comme `free_mem_min` en bigint.
        self.db.execute(
            """
            INSERT INTO host_resource_slots
                (host, slot_start, readings, cpu_sum, cpu_n, free_mem_min,
                 first_cpu_at, last_cpu_at)
            VALUES (%s, to_timestamp(%s::float8), 1,
                    coalesce(%s::float8, 0),
                    CASE WHEN %s::float8 IS NULL THEN 0 ELSE 1 END,
                    %s::bigint, to_timestamp(%s::float8),
                    to_timestamp(%s::float8))
            ON CONFLICT (host, slot_start) DO UPDATE
               SET readings = host_resource_slots.readings + 1,
                   cpu_sum = host_resource_slots.cpu_sum + excluded.cpu_sum,
                   cpu_n = host_resource_slots.cpu_n + excluded.cpu_n,
                   free_mem_min = LEAST(host_resource_slots.free_mem_min,
                                        excluded.free_mem_min),
                   first_cpu_at = LEAST(host_resource_slots.first_cpu_at,
                                        excluded.first_cpu_at),
                   last_cpu_at = GREATEST(host_resource_slots.last_cpu_at,
                                          excluded.last_cpu_at)
            """,
            (reading.get("host") or "", slot_start,
             reading.get("app_cpu"), reading.get("app_cpu"), free_mem,
             sampled_ts if reading.get("app_cpu") is not None else None,
             sampled_ts if reading.get("app_cpu") is not None else None))
        from . import sizing_history
        from datetime import datetime, timezone
        day = datetime.fromtimestamp(sampled_ts, timezone.utc).date().isoformat()
        # #9644 : l'agrégat de la journée est recalculé au plus une fois par
        # période (10 min), et la purge des journées n'a lieu qu'au premier
        # relevé d'un nouveau jour — plus à chaque relevé.
        if sizing_history.refresh_host(self.db, reading.get("host") or "", day):
            sizing_history.prune(self.db)
        # Historique court : au-delà de sept jours, la ligne n'a plus d'usage
        # et la table ne doit pas grandir sans fin. Les tranches suivent la
        # même rétention. La borne est partagée avec `sizing_history`, qui
        # refuse de recalculer un agrégat sur un reliquat partiel (#9644).
        self.db.execute(
            "DELETE FROM host_resources"
            " WHERE sampled_at < now() - make_interval(days => %s)",
            (sizing_history.HOST_RAW_RETENTION_DAYS,))
        self.db.execute(
            "DELETE FROM host_resource_slots"
            " WHERE slot_start < now() - interval '7 days'", ())
        # #3921 : les tranches de présence suivent (vidées à 0 par le
        # déclencheur de la suppression ci-dessus, effacées ici)
        self.db.execute(
            "DELETE FROM host_presence"
            " WHERE bucket_start < now() - interval '7 days'", ())
        return _reading(sample)

    def presence_sessions(self):
        """Last session and live aggregate per host, using database time."""
        return self.db.query(
            "SELECT DISTINCT ON (host) host, runner_id, ameesh_version, ameesh_commit, "
            "extract(epoch from last_seen_at)::float8 AS last_seen_ts, "
            "extract(epoch from coalesce(disconnected_at, "
            "CASE WHEN expires_at < now() THEN last_seen_at END))::float8 AS disconnected_ts, "
            "bool_or(disconnected_at IS NULL AND expires_at >= now()) OVER (PARTITION BY host) AS online, "
            "jsonb_agg(jsonb_build_object('runner_id', runner_id, 'version', ameesh_version, "
            "'commit', ameesh_commit)) FILTER (WHERE disconnected_at IS NULL AND expires_at >= now()) "
            "OVER (PARTITION BY host) AS active_sessions, "
            "extract(epoch from min(connected_at) FILTER (WHERE disconnected_at IS NULL "
            "AND expires_at >= now()) OVER (PARTITION BY host))::float8 AS connected_since_ts "
            "FROM host_sessions ORDER BY host, last_seen_at DESC, id DESC", ())

    def minimum_version(self):
        rows = self.db.query("SELECT minimum_version FROM host_version_policy WHERE singleton", ())
        return rows[0]["minimum_version"] if rows else None

    def set_minimum_version(self, value, actor):
        self.db.execute(
            "INSERT INTO host_version_policy (singleton, minimum_version, updated_by) "
            "VALUES (true, %s, %s) ON CONFLICT (singleton) DO UPDATE "
            "SET minimum_version = excluded.minimum_version, updated_by = excluded.updated_by, "
            "updated_at = now()", (value, actor))

    def enrolled_hosts(self):
        return self.db.query("SELECT DISTINCT host FROM executors WHERE revoked_at IS NULL", ())

    def roster(self):
        return {"sessions": self.presence_sessions(), "enrolled": self.enrolled_hosts(),
                "minimum_version": self.minimum_version(),
                "latest": self.db.query(
                    "SELECT DISTINCT ON (host) host, ameesh_version, ameesh_commit, "
                    "extract(epoch from sampled_at)::float8 AS sampled_ts, "
                    "sampled_at >= now() - interval '180 seconds' AS fresh "
                    "FROM host_resources ORDER BY host, sampled_at DESC, id DESC", ())}

    def latest(self, host) -> dict | None:
        rows = self.db.query(
            "SELECT " + READING_COLUMNS + " FROM host_resources WHERE host = %s"
            " ORDER BY sampled_at DESC, id DESC LIMIT 1", (host,))
        return _reading(rows[0]) if rows else None

    def key_consumers(self, since_s) -> list[dict]:
        # #11660 (0674): the last scan of each host, not older than `since_s`
        rows = self.db.query(
            "SELECT DISTINCT ON (host) host, "
            "extract(epoch from sampled_at)::float8 AS sampled_ts, "
            "key_consumers::text AS key_consumers FROM host_resources"
            " WHERE key_consumers IS NOT NULL"
            " AND sampled_at >= now() - make_interval(secs => %s)"
            " ORDER BY host, sampled_at DESC, id DESC", (float(since_s),))
        out = []
        for row in rows:
            value = row.get("key_consumers")
            try:
                value = json.loads(value) if isinstance(value, str) else value
            except ValueError:
                value = None
            if isinstance(value, dict):
                out.append({"host": row["host"], "sampled_ts": row["sampled_ts"],
                            **value})
        return out

    def history(self, host, limit) -> list[dict]:
        rows = self.db.query(
            "SELECT " + READING_COLUMNS + " FROM host_resources WHERE host = %s"
            " ORDER BY sampled_at DESC, id DESC LIMIT %s", (host, int(limit)))
        return [_reading(row) for row in reversed(rows)]

    def current(self, host, *, now=None) -> list[dict]:
        # #2851 : les colonnes coûteuses (`ameesh_host_gate_state`) ne sont
        # calculées que pour le dernier relevé de chaque hôte.
        # #3631 : la liste des hôtes est un parcours de l'index (`host`, …)
        # — les entrées seulement, pas le tas ; le dernier relevé se lit
        # ensuite par l'index (hôte, instant) — plus de DISTINCT ON sur les
        # 335 000 lignes de l'historique à chaque passe d'alertes.
        # #3741 : PostgreSQL ne saute pas d'une clé d'index à la suivante —
        # `SELECT DISTINCT host` restait un parcours parallèle de tout le tas
        # (2,5 s à vide, 10 s sous charge). Le parcours récursif lit une entrée
        # d'index par hôte (`host` est NOT NULL).
        # #9712 : le relevé courant se lit à ou avant `now` quand l'appelant
        # juge un instant (évaluation historique) ; un relevé postérieur ne
        # devient jamais le courant, et un hôte qui n'en a aucun avant `now`
        # est absent.
        params: list[Any] = [now]
        where = ""
        if host:
            where = " WHERE b.host = %s"
            params.append(host)
        rows = self.db.query(
            "WITH RECURSIVE b(host) AS ("
            "  (SELECT host FROM host_resources ORDER BY host LIMIT 1)"
            "  UNION ALL"
            "  SELECT (SELECT h.host FROM host_resources h WHERE h.host > b.host"
            "           ORDER BY h.host LIMIT 1)"
            "    FROM b WHERE b.host IS NOT NULL)"
            "SELECT r.* FROM b"
            " CROSS JOIN LATERAL ("
            "  SELECT " + READING_COLUMNS + " FROM host_resources h"
            "   WHERE h.host = b.host"
            "     AND h.sampled_at <= coalesce(to_timestamp(%s::float8), now())"
            "   ORDER BY h.sampled_at DESC, h.id DESC LIMIT 1) r"
            + where + " ORDER BY r.host",
            tuple(params))
        return [_reading(row) for row in rows]

    def runners(self, host, since_s) -> list[dict]:
        rows = self.db.query(
            "SELECT * FROM (SELECT DISTINCT ON (runner_id) " + READING_COLUMNS
            + " FROM host_resources WHERE host = %s AND runner_id IS NOT NULL"
            " AND sampled_at >= now() - make_interval(secs => %s)"
            " ORDER BY runner_id, sampled_at DESC, id DESC) AS last"
            " ORDER BY runner_zombies DESC NULLS LAST, runner_id", (host, float(since_s)))
        return [_reading(row) for row in rows]

    def usage(self, host, since_s, *, now=None) -> dict:
        # #9710 : la fenêtre se ferme à l'instant que l'appelant juge quand il
        # le donne — fraîcheur et couverture des alertes se lisent alors au
        # même `now`, sans dépendre de l'écart avec l'horloge de la base.
        # #9712 : elle se ferme AUSSI en haut à cet instant ; un relevé
        # postérieur (horloge de la base en avance, insertion pendant le
        # calcul, évaluation historique) ne fausse ni le pic ni la moyenne.
        rows = self.db.query(
            """
            SELECT count(*)::int AS samples,
                   extract(epoch from min(sampled_at))::float8 AS first_ts,
                   extract(epoch from max(sampled_at))::float8 AS last_ts,
                   max(load1 / nullif(cpu_count, 0))::float8 AS max_load_per_cpu,
                   avg(load1 / nullif(cpu_count, 0))::float8 AS avg_load_per_cpu,
                   max(turns_in_progress)::int AS max_turns,
                   avg(turns_in_progress)::float8 AS avg_turns
              FROM host_resources
             WHERE host = %s
               AND sampled_at >= coalesce(to_timestamp(%s::float8), now())
                                  - make_interval(secs => %s)
               AND sampled_at <= coalesce(to_timestamp(%s::float8), now())
            """, (host, now, float(since_s), now))
        return rows[0] if rows else {"samples": 0}

    def since(self, host, since_s) -> list[dict]:
        return [_reading(row) for row in self.db.query(
            "SELECT " + READING_COLUMNS + " FROM host_resources WHERE host = %s"
            " AND sampled_at >= now() - make_interval(secs => %s)"
            " ORDER BY sampled_at, id", (host, float(since_s)))]

    def disk_history(self, host, since_s, step_s, *, per_runner=False, now=None) -> list[dict]:
        """#2879 : un point par tranche de `step_s`, champs de tendance seuls.

        La fenêtre de 6 h compte ~4 800 relevés par hôte (un toutes les 4 s)
        et ~3,3 Mo de `volumes` jsonb ; sur le lien dégradé de pc-smichea
        (30 KiB/s), ce transfert prenait 53-63 s par hôte, pour une requête
        serveur à ~0,1 s. Le sous-échantillonnage se fait donc en base — le
        DERNIER relevé de chaque tranche, pour que le point le plus récent
        reste frais — et chaque volume n'est rendu que par les champs utiles
        (`path`, `paths`, `disk_free_bytes`, `disk_total_bytes` pour la part
        utilisée de l'hystérésis #9914) : quelques Ko par hôte.
        """
        # The operator's host history keeps its original bucket and narrow shape.
        # The disk alert needs the last reading of *each* reporting runner per bucket.
        source = "runner_id, " if per_runner else ""
        container = ", (cgroup->>'container' = 'true') AS container" if per_runner else ""
        container_outer = ", container" if per_runner else ""
        return [_reading(row) for row in self.db.query(
            f"""
            WITH cutoff AS (SELECT coalesce(to_timestamp(%s::float8), now()) AS at), picked AS (
                SELECT DISTINCT ON ({source}bucket)
                       {source}id, sampled_at, volumes, disk_path, disk_free_bytes{container_outer}
                  FROM (
                      SELECT {source}id, sampled_at, volumes, disk_path, disk_free_bytes{container},
                             floor(extract(epoch FROM sampled_at)::float8
                                   / %s::float8)::bigint AS bucket
                        FROM host_resources CROSS JOIN cutoff
                       WHERE host = %s
                         AND sampled_at >= cutoff.at - make_interval(secs => %s) AND sampled_at <= cutoff.at
                  ) AS dense
                 ORDER BY {source}bucket, sampled_at DESC, id DESC
            )
            SELECT {source}id{container_outer},
                   extract(epoch FROM sampled_at)::float8 AS sampled_ts,
                   coalesce((SELECT jsonb_agg(jsonb_build_object(
                                 'path', v->'path',
                                 'paths', v->'paths',
                                 'disk_free_bytes', v->'disk_free_bytes',
                                 'disk_total_bytes', v->'disk_total_bytes') ORDER BY ord)
                               FROM jsonb_array_elements(picked.volumes)
                                    WITH ORDINALITY AS t(v, ord)),
                            '[]'::jsonb) AS volumes,
                   disk_path, disk_free_bytes
              FROM picked
             ORDER BY sampled_at, id
            """, (now, float(step_s), host, float(since_s)))]

    def record_harness_version(self, host, harness, *, path, version, raw) -> None:
        self.db.execute(
            """
            INSERT INTO harness_versions (host, harness, path, version, raw, observed_at)
            VALUES (%s, %s, %s, %s, %s, now())
            ON CONFLICT (host, harness) DO UPDATE
               SET path = EXCLUDED.path, version = EXCLUDED.version,
                   raw = EXCLUDED.raw, observed_at = EXCLUDED.observed_at
            """, (host, harness, path, version, raw))

    def harness_versions(self, host=None) -> list[dict]:
        where, params = "", []
        if host:
            where, params = " WHERE host = %s", [host]
        return self.db.query(
            "SELECT host, harness, path, version, raw, "
            "extract(epoch from observed_at)::float8 AS observed_ts "
            "FROM harness_versions" + where + " ORDER BY harness, host", tuple(params))

    def lend_basis(self, host, since_s, slot_s, percentile) -> dict:
        """L159d : la base de la capacité prêtable, sur `since_s` secondes.

        #3631 : les tranches de 10 min sont tenues à jour par `record` ; la
        lecture porte sur ~1 000 lignes par hôte (7 jours) au lieu de
        ~135 000 lignes larges de `host_resources`. La sémantique est celle de
        L159d : `samples` compte tous les relevés (comme l'historique),
        `span_s` couvre du premier au dernier relevé dont `app_cpu` est
        connu, `min_free_mem_bytes` est le minimum de
        `mem_available + guest_mem`, et `app_cpu_p95` est le centile des
        moyennes par tranche. Une autre largeur de tranche que celle que la
        table résume retombe sur l'historique (contrat inchangé, appelant
        hors du pas de mesure).
        """
        if abs(float(slot_s) - SLOT_S) > 1e-9:
            return self._lend_basis_history(host, since_s, slot_s, percentile)
        rows = self.db.query(
            """
            SELECT coalesce(sum(readings), 0)::int AS samples,
                   coalesce(extract(epoch from max(last_cpu_at) - min(first_cpu_at)),
                            0)::float8 AS span_s,
                   min(free_mem_min)::bigint AS min_free_mem_bytes,
                   (SELECT percentile_cont(%s) WITHIN GROUP (
                              ORDER BY cpu_sum / nullif(cpu_n, 0))
                      FROM host_resource_slots
                     WHERE host = %s
                       AND slot_start >= now() - make_interval(secs => %s)
                       AND cpu_n > 0)::float8 AS app_cpu_p95
              FROM host_resource_slots
             WHERE host = %s
               AND slot_start >= now() - make_interval(secs => %s)
            """, (float(percentile), host, float(since_s),
                  host, float(since_s)))
        return rows[0] if rows else {"samples": 0, "span_s": 0.0,
                                     "min_free_mem_bytes": None, "app_cpu_p95": None}

    def _lend_basis_history(self, host, since_s, slot_s, percentile) -> dict:
        """#3631 : the historical query, kept for a non-summarised slot width."""
        rows = self.db.query(
            """
            WITH s AS (
                SELECT sampled_at, app_cpu,
                       mem_available_bytes + guest_mem_bytes AS free_mem
                  FROM host_resources
                 WHERE host = %s AND sampled_at >= now() - make_interval(secs => %s)
            ), slots AS (
                SELECT avg(app_cpu) AS cpu FROM s WHERE app_cpu IS NOT NULL
                 GROUP BY floor(extract(epoch from sampled_at) / %s)
            )
            SELECT count(*)::int AS samples,
                   coalesce(extract(epoch from
                                max(sampled_at) FILTER (WHERE app_cpu IS NOT NULL)
                                - min(sampled_at) FILTER (WHERE app_cpu IS NOT NULL)),
                            0)::float8 AS span_s,
                   min(free_mem)::bigint AS min_free_mem_bytes,
                   (SELECT percentile_cont(%s) WITHIN GROUP (ORDER BY cpu)
                      FROM slots)::float8 AS app_cpu_p95
              FROM s
            """, (host, float(since_s), float(slot_s), float(percentile)))
        return rows[0] if rows else {"samples": 0, "span_s": 0.0,
                                     "min_free_mem_bytes": None, "app_cpu_p95": None}

    def turns_in_progress(self, host) -> int:
        rows = self.db.query(
            "SELECT count(*)::int AS n FROM agent_registry"
            " WHERE host = %s AND status = 'running'"
            "   AND lease_expires_at > clock_timestamp()", (host,))
        return int(rows[0]["n"]) if rows else 0


class TurnResources(interface.TurnResources):

    def open_turn(self, turn_id, agent, host, *, pgid, label, containers=None) -> None:
        self.db.query(
            """
            INSERT INTO turn_resources (turn_id, agent, host, pgid, label, containers)
            VALUES (%s, %s, %s, %s, %s, """ + _ARRAY_SQL + """)
            ON CONFLICT (turn_id) DO UPDATE SET
                agent = excluded.agent, host = excluded.host,
                pgid = excluded.pgid, label = excluded.label,
                containers = coalesce(excluded.containers, turn_resources.containers)
            RETURNING id
            """,
            (turn_id, agent, host, None if pgid is None else int(pgid), label,
             _array(containers)),
        )

    def attach_cgroup(self, turn_id, cgroup) -> None:
        self.db.query(
            "UPDATE turn_resources SET cgroup = %s WHERE turn_id = %s RETURNING id",
            (None if cgroup is None else str(cgroup), turn_id),
        )

    def record_usage(self, turn_id, *, memory_peak_bytes, cpu_usage_usec) -> None:
        from . import sizing_history
        for value in (memory_peak_bytes, cpu_usage_usec):
            if value is not None and (not isinstance(value, int) or value < 0):
                raise ValueError("cgroup counters must be nonnegative integers")
        with self.db.transaction() as tx:
            rows = tx.query("SELECT host, (started_at AT TIME ZONE 'UTC')::date::text AS day "
                            "FROM turn_resources WHERE turn_id = %s", (turn_id,))
            if not rows:
                return
            host, day = rows[0]["host"], rows[0]["day"]
            Hosts._lock_gate(tx, host)
            tx.execute("UPDATE turn_resources SET memory_peak_bytes = "
                       "coalesce(%s::bigint, memory_peak_bytes), cpu_usage_usec = "
                       "coalesce(%s::bigint, cpu_usage_usec) WHERE turn_id = %s",
                       (memory_peak_bytes, cpu_usage_usec, turn_id))
            if sizing_history.refresh_turns(tx, host, day):
                sizing_history.prune(tx)

    def close_turn(self, turn_id, *, orphan, containers=None) -> None:
        self.db.query(
            "UPDATE turn_resources SET ended_at = now(),"
            " status = CASE WHEN %s THEN 'orphan' ELSE 'done' END,"
            " containers = coalesce(nullif(" + _ARRAY_SQL + ", '{}'), containers)"
            " WHERE turn_id = %s AND status = 'running' RETURNING id",
            (bool(orphan), _array(containers), turn_id),
        )

    def begin_grace(self, turn_id, containers=None) -> None:
        self.db.query(
            "UPDATE turn_resources SET ended_at = now(),"
            " containers = coalesce(nullif(" + _ARRAY_SQL + ", '{}'), containers)"
            " WHERE turn_id = %s AND status = 'running' RETURNING id",
            (_array(containers), turn_id),
        )

    def mark_orphan(self, turn_id, containers=None) -> None:
        self.db.query(
            "UPDATE turn_resources SET status = 'orphan',"
            " ended_at = coalesce(ended_at, now()),"
            " containers = coalesce(nullif(" + _ARRAY_SQL + ", '{}'), containers)"
            " WHERE turn_id = %s AND status <> 'done' RETURNING id",
            (_array(containers), turn_id),
        )

    def settle(self, turn_id) -> None:
        self.db.query(
            "UPDATE turn_resources SET status = 'done', ended_at = coalesce(ended_at, now())"
            " WHERE turn_id = %s AND status <> 'done' RETURNING id", (turn_id,))

    def settle_many(self, turn_ids) -> int:
        if not turn_ids:
            return 0
        return len(self.db.query(
            "UPDATE turn_resources SET status = 'done', ended_at = coalesce(ended_at, now())"
            " WHERE turn_id = ANY(" + _ARRAY_SQL + ") AND status <> 'done' RETURNING id",
            (_array(turn_ids),)))

    def settle_unchanged(self, rows) -> list[str]:
        if not rows:
            return []
        import json
        seen = json.dumps([{"turn_id": r["turn_id"], "status": r.get("status"),
                            "ended_ts": r.get("ended_ts"), "pgid": r.get("pgid"),
                            "containers": r.get("containers")} for r in rows])
        return [row["turn_id"] for row in self.db.query(
            "UPDATE turn_resources t SET status = 'done', ended_at = coalesce(t.ended_at, now())"
            " FROM jsonb_to_recordset(%s::jsonb) AS v(turn_id text, status text,"
            "   ended_ts float8, pgid integer, containers jsonb)"
            " WHERE t.turn_id = v.turn_id AND t.status <> 'done' AND t.status = v.status"
            "   AND extract(epoch from t.ended_at)::float8 IS NOT DISTINCT FROM v.ended_ts"
            "   AND t.pgid IS NOT DISTINCT FROM v.pgid"
            "   AND coalesce(to_jsonb(t.containers), 'null') = coalesce(v.containers, 'null')"
            " RETURNING t.turn_id", (seen,))]

    def mark_orphan_many(self, turn_ids) -> int:
        if not turn_ids:
            return 0
        return len(self.db.query(
            "UPDATE turn_resources SET status = 'orphan', ended_at = coalesce(ended_at, now())"
            " WHERE turn_id = ANY(" + _ARRAY_SQL + ") AND status NOT IN ('done', 'orphan')"
            " RETURNING id", (_array(turn_ids),)))

    def get(self, turn_id) -> dict | None:
        rows = self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources WHERE turn_id = %s",
            (turn_id,))
        return rows[0] if rows else None

    def open_by_agent(self, agent) -> list[dict]:
        return self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources"
            " WHERE agent = %s AND status = 'running'"
            " ORDER BY started_at DESC, id DESC", (agent,))

    def orphans(self, host=None, limit=50) -> list[dict]:
        where, params = "", []
        if host:
            where = " WHERE host = %s"
            params.append(host)
        params.append(int(limit))
        return self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources" + where +
            (" AND" if where else " WHERE") + " status = 'orphan'"
            " ORDER BY started_at DESC, id DESC LIMIT %s", tuple(params))

    def to_review(self, host, idle_s, after_id=0, limit=500) -> list[dict]:
        # comme `stale_running` : une ligne en délai de grâce se juge sur la
        # fin de son tour
        return self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources"
            " WHERE host = %s AND id > %s AND (status = 'orphan' OR (status = 'running'"
            "   AND coalesce(ended_at, started_at) < now() - make_interval(secs => %s)))"
            " ORDER BY id LIMIT %s",
            (host, int(after_id), float(idle_s), int(limit)))

    def orphans_started_before(self, host, before_ts, after_id=0, limit=500) -> list[dict]:
        return self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources"
            " WHERE host = %s AND status = 'orphan' AND started_at < to_timestamp(%s)"
            "   AND id > %s ORDER BY id LIMIT %s",
            (host, float(before_ts), int(after_id), int(limit)))

    def running_started_before(self, host, before_ts, after_id=0, limit=500) -> list[dict]:
        # comme `stale_running` : une ligne en délai de grâce se juge sur la
        # fin de son tour
        return self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources"
            " WHERE host = %s AND status = 'running'"
            "   AND coalesce(ended_at, started_at) < to_timestamp(%s)"
            "   AND id > %s ORDER BY id LIMIT %s",
            (host, float(before_ts), int(after_id), int(limit)))

    def stale_running(self, older_than_s, host=None) -> list[dict]:
        where, params = "", [float(older_than_s)]
        if host:
            where = " AND host = %s"
            params.append(host)
        # une ligne en délai de grâce (`ended_at` posé, toujours `running`)
        # se juge sur la fin de son tour, pas sur son début
        return self.db.query(
            "SELECT " + TURN_COLUMNS + " FROM turn_resources"
            " WHERE status = 'running'"
            "   AND coalesce(ended_at, started_at) < now() - make_interval(secs => %s)"
            + where + " ORDER BY started_at, id", tuple(params))

    def churn(self, since_ts, short_s) -> list[dict]:
        return self.db.query(
            """
            SELECT agent, count(*)::int AS turns,
                   (count(*) FILTER (WHERE ended_at - started_at
                                     < make_interval(secs => %s)))::int AS short_turns,
                   extract(epoch from min(started_at) FILTER (
                       WHERE ended_at - started_at
                             < make_interval(secs => %s)))::float8 AS first_short_ts
              FROM turn_resources
             WHERE ended_at IS NOT NULL AND started_at >= to_timestamp(%s)
             GROUP BY agent
             ORDER BY agent
            """, (float(short_s), float(short_s), float(since_ts)))


class Visibility(interface.Visibility):

    def cached(self, persona, host, now_ts, context) -> dict | None:
        """Un verdict n'est réutilisé que pour le MÊME contexte (dépôt+forge,
        humains requis, comptes) et s'il n'est pas expiré."""
        rows = self.db.query(
            "SELECT persona, host, ok, diagnostic, repository, context,"
            " extract(epoch from checked_at)::float8 AS checked_ts,"
            " extract(epoch from expires_at)::float8 AS expires_ts"
            " FROM visibility_checks"
            " WHERE persona = %s AND host = %s AND context = %s"
            "   AND expires_at > to_timestamp(%s)",
            (persona, host, context or "", float(now_ts)))
        return rows[0] if rows else None

    def put(self, persona, host, *, ok, diagnostic, repository, context, ttl_s) -> dict:
        rows = self.db.query(
            """
            INSERT INTO visibility_checks
                (persona, host, ok, diagnostic, repository, context, checked_at, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, now(), now() + make_interval(secs => %s))
            ON CONFLICT (persona, host) DO UPDATE SET
                ok = excluded.ok, diagnostic = excluded.diagnostic,
                repository = excluded.repository, context = excluded.context,
                checked_at = excluded.checked_at, expires_at = excluded.expires_at
            RETURNING persona, host, ok, diagnostic, repository, context,
                      extract(epoch from checked_at)::float8 AS checked_ts,
                      extract(epoch from expires_at)::float8 AS expires_ts
            """,
            (persona, host, bool(ok), diagnostic or "", repository, context or "",
             float(ttl_s)))
        return rows[0]

    def purge(self, now_ts) -> int:
        rows = self.db.query(
            "DELETE FROM visibility_checks WHERE expires_at <= to_timestamp(%s)"
            " RETURNING persona", (float(now_ts),))
        return len(rows)
