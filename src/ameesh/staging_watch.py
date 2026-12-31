# SPDX-License-Identifier: AGPL-3.0-only
"""#4880: shared staging progress, observable after the launcher disappears.

Each event is a complete small snapshot. The independent alerts pass needs
neither the launcher's filesystem nor its process. #5425: a run is late on its
own evidence, not on one fixed deadline for the whole path: the launcher's
heartbeat, its last progress (a step or a runner), and the budget of the
current host, a function of its runners and of the turn cap. The fixed
`deadline` only judges a launcher older than the heartbeat.
#5450: the launchers themselves read the same verdict (`Monitor`): a late run
is stopped only once the reason persisted after the alert (TERM, grace, KILL),
never on the global fallback while it progresses. The service unit remains the
last-resort hard bound above that fallback.
The shared `staging.attested` proof settles a run whose last snapshot
publication failed (#4898 N2). Request history is read per key: only a later
completed deployment settles an earlier failure, never a partial one.
#5558: a later run on a descendant commit settles a failure host by host: once
every host the failed run left unhealthy is healthy again (or declared absent
and deferred, canon §14), a partial run that omits the workstation clears it.
#5693: failures of the same staging authority on a descending line of commits
are one alert, carried by the most recent failed or running run, with the union
of the hosts still to repair: a retry that fails before installing proves
nothing about the earlier hosts, so it neither hides nor duplicates that alert.
No command, environment, arbitrary log output or credential is journaled.
#9921: the exclusive start also serializes with a VM halt effect: the adapter
takes the same advisory lock before committing a stop intent or running the
halt command, and refuses while a sequence is in flight; a start refuses while
the halt command may run (from `halt intent`, committed before the command, so
a crash after the effect leaves a durable blocker).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from pathlib import Path

from ameesh import storage

EVENT = "staging.sequence"
#: #10031: the durable request that precedes the first sequence snapshot.
REQUEST_EVENT = "staging.request"
LIMIT = 1000
#: Per request key, the first history read. The pass escalates (doubling) when
#: the window is full, so a busy key never makes the alert family unreadable;
#: the read is bounded by HISTORY_MAX.
HISTORY_LIMIT = 200
HISTORY_MAX = 10000
TERMINAL = frozenset(("completed", "partial", "failed", "unattested"))
#: #9921: durable stop markers after which the halt command may run. `halt
#: intent` is committed before `halt_argv`: a crash between the command and its
#: `halt sent` commit leaves it as the latest durable marker, so it must block
#: too. A staging start refuses while one is current (the OS can go down mid
#: release); the earlier `poweroff intent` is still contestable by the
#: adapter's in-lock re-read.
HALT_MAY_RUN = frozenset(("halt intent", "halt sent", "halt deadline passed",
                          "archive intent", "archive refused", "poweroff sent"))
#: #9921: marker kept when a return supersedes a stop request whose halt may
#: run. The request is obsolete (no worker will run another effect) but the
#: OS halt can still be in flight, so the reservation must outlive the
#: request: `_halting_hosts` matches it until the host control leaves
#: `draining`/`returning` (a proved resume) or a new wave replaces its
#: generation/epoch.
HALT_SUPERSEDED = "halt may still run; request superseded"
#: #9921: journal states that can still reserve a host against a staging start.
HALT_STATUSES = ("pending", "obsolete")
#: #9921: every durable marker that reserves the host, pending or superseded.
HALT_MARKERS = HALT_MAY_RUN | {HALT_SUPERSEDED}
#: #5425: liveness fields of a snapshot, all absent from an older launcher's
_LIVENESS = ("beat", "progress", "silence_s", "stall_s")
#: #5558: last step of a host proved healthy by its run (installer, restart,
#: control and real health all passed: `sante` is traced ok last)
_HEALTHY = ("sante", "ok")
#: #5558: host declared absent and deferred by its run (canon §14)
_DEFERRED = ("absent", "reporte")
#: #5691: steps that only exist once the host's install attempt began
_INSTALL_STEPS = frozenset(("installer", "role", "redemarrer", "timers",
                            "controler", "sante", "retour", "controle-retour"))
#: exit code of a refused exclusive start, as the local flock of staging.sh
BUSY = 75
#: #5450: global fallback of a launcher without heartbeat. It stays below the
#: 12 h between two cutoffs; the service unit is bounded 30 min later.
STAGING_FALLBACK_S = 11 * 3600.0
#: #5450: a late run is stopped only after this delay, so the independent
#: alerts pass reports it to the operator first.
STOP_AFTER_ALERT_S = 900.0
#: #5450: after SIGTERM, the launcher gets this grace to trace the open
#: host/step and mail the manual rollback before SIGKILL. It does not attempt
#: the rolling restart of a rollback inside this window.
STOP_GRACE_S = 300.0
#: #5450: re-read interval of a monitored launcher.
WATCH_INTERVAL_S = 5.0


#: latest snapshot of every run; same predicate as `latest_type`, so the
#: partial staging-progress index applies
_LATEST_SQL = ("select * from (select distinct on (object) id, object, data"
               " from ameesh_events where type = %s"
               " and type in ('staging.sequence', 'staging.request')"
               " and created_at > now() - make_interval(days => 60)"
               " order by object, id desc) latest order by id desc limit %s")


class Busy(RuntimeError):
    """#4885: another staging sequence is in flight in the shared log."""


def _finite(value, name: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("invalid staging " + name)
    return number


def _public_step(step: dict) -> dict:
    public = {key: str(step.get(key) or "")[:128] for key in ("stage", "verdict")}
    for key in ("since", "deadline"):
        if step.get(key) is not None:
            public[key] = _finite(step[key], key)
    # #5691: proof that the target was installed on this host. Only a real
    # boolean is public; a malformed value is dropped rather than guessed.
    if isinstance(step.get("installed"), bool):
        public["installed"] = step["installed"]
    return public


def overdue(data: dict, now: float) -> tuple[str, float, float] | None:
    """#5425: why a running snapshot is late, its measure and its threshold.

    A launcher that stopped beating is late after `silence_s`. A beating one
    is late when nothing progressed for a whole turn plus that margin, or for
    `silence_s` once its current host is past its own budget. A slow rolling
    restart, which progresses runner by runner, is therefore never late.
    """
    if not all(isinstance(data.get(key), (int, float)) for key in _LIVENESS):
        started, deadline = float(data["started"]), float(data["deadline"])
        if now < deadline:
            return None
        return "délai dépassé", now - started, deadline - started
    silence, stall = float(data["silence_s"]), float(data["stall_s"])
    progress = float(data["progress"])
    quiet = now - max(float(data["beat"]), progress)
    if quiet >= silence:
        return ("délai dépassé : ni battement ni progrès depuis %d min"
                % (quiet // 60)), quiet, silence
    idle = now - progress
    limits = [step["deadline"] for step in (data.get("hosts") or {}).values()
              if isinstance(step, dict) and isinstance(step.get("deadline"), (int, float))]
    limit = silence if any(now >= value for value in limits) else stall
    if idle >= limit:
        return ("délai dépassé : lanceur vivant, aucun progrès depuis %d min"
                % (idle // 60)), idle, limit
    return None


def latest_snapshot(db, run: str) -> dict | None:
    """Newest shared snapshot of one run, or None before its first publish."""
    rows = storage.of(db).events.recent_type(
        EVENT, 60, 1, object="staging-run:" + run)
    return rows[0]["data"] if rows else None


class Monitor:
    """#5450: the single stop verdict shared by both staging launchers.

    `overdue()` remains the only judge of lateness. This monitor only adds the
    operator delay: the first late verdict opens the delay, and the run is
    stopped when `overdue()` still answers `STOP_AFTER_ALERT_S` later. A run
    that recovers closes the delay, so a later outage gets its own warning.

    `fallback` (the executor's request, or the synchronous launcher's
    synthetic started/deadline pair) judges the run before its first snapshot
    and a launcher that publishes no heartbeat. Once a snapshot exists it is
    the only evidence; a database outage falls back to the fixed deadline
    instead of stopping on an unreadable state.
    """

    def __init__(self, db, run: str, *, fallback: dict | None = None,
                 after_s: float | None = None, clock=time.time):
        self.db = db
        self.run = run
        self.fallback = fallback
        # Resolve the module constant at call time, so a test (and a future
        # deployment-level tuning) can adjust the operator delay.
        self.after_s = STOP_AFTER_ALERT_S if after_s is None else float(after_s)
        self.clock = clock
        #: first time `overdue()` answered for the current outage
        self.first_late: float | None = None

    def _snapshot(self) -> dict | None:
        if self.db is None:
            return self.fallback
        try:
            return latest_snapshot(self.db, self.run) or self.fallback
        except Exception:  # noqa: BLE001 - unreadable is not a late proof
            return self.fallback

    def check(self, now: float | None = None) -> str | None:
        """Why the run must be stopped now, or None while it may continue."""
        at = self.clock() if now is None else now
        data = self._snapshot()
        if not data or data.get("state") != "running":
            self.first_late = None
            return None
        try:
            late = overdue(data, at)
        except (KeyError, TypeError, ValueError):
            # A malformed snapshot is not a late proof: the unit stays the
            # last resort rather than stopping a healthy sequence on garbage.
            self.first_late = None
            return None
        if late is None:
            self.first_late = None
            return None
        if self.first_late is None:
            self.first_late = at
            return None
        if at - self.first_late < self.after_s:
            return None
        return late[0]

    def stop(self, reason: str) -> int | None:
        """Record the monitored stop with its overdue() reason, best effort."""
        if self.db is None:
            return None
        data = self._snapshot()
        if not data:
            return None
        try:
            return record(self.db, dict(data, state="failed",
                                        reason=str(reason)[:300]))
        except Exception:  # noqa: BLE001 - the unit bound remains
            return None


def _step_text(host: str, step: dict) -> str:
    text = "%s: %s/%s" % (host, step.get("stage", "?"), step.get("verdict", "?"))
    since = step.get("since")
    if isinstance(since, (int, float)):
        text += " depuis " + time.strftime("%H:%M:%SZ", time.gmtime(since))
    return text


def in_flight(rows: list[dict], *, exempt=(), attested=()) -> dict:
    """Runs whose latest snapshot is `running`, by run, with that snapshot.

    Lateness is an alert, never a proof of stop: a run is released only by a
    later shared attestation of the same commit, a terminal snapshot or an
    explicit `exempt`. The launchers' `Monitor` stops a late run and records
    that terminal snapshot (#5450); a run stopped by another path waits for
    its proved stop (the executor's quiescence probe, or the operator).
    """
    latest = {}
    ids = {}
    proofs = _attested_ids(attested)
    for row in sorted(rows, key=lambda row: int(row["id"]), reverse=True):
        data = row.get("data") or {}
        if isinstance(data, dict) and data.get("run"):
            latest.setdefault(data["run"], data)
            ids.setdefault(data["run"], int(row["id"]))
    return {run: data for run, data in sorted(latest.items())
            if run not in exempt and data.get("state") == "running"
            and proofs.get(data.get("sha"), 0) <= ids[run]}


def active_run(db) -> dict:
    """#9921: the staging sequence in flight, as the halt guard reads it.

    The snapshot is the same shared `staging.sequence` log the exclusivity
    lock and the alerts use: a `running` latest snapshot with no newer
    attestation of its commit. It names the hosts and their current step, so
    the adapter can refuse a stop while a sequence holds the mesh. Truncated
    or unreadable history is doubt and never authorizes a halt.
    """
    from . import release_cutoff
    try:
        events = storage.of(db).events
        rows = events.latest_type(EVENT, 60, LIMIT)
        if len(rows) >= LIMIT:
            return {"state": "unknown", "reason": "staging history truncated"}
        attested = events.latest_type(release_cutoff.STAGING_EVENT, 60, LIMIT)
        if len(attested) >= LIMIT:
            return {"state": "unknown",
                    "reason": "staging attestations truncated"}
        active = in_flight(rows, attested=attested)
    except Exception as exc:  # noqa: BLE001 - unreadable staging forbids the halt
        return {"state": "unknown", "reason": type(exc).__name__}
    if not active:
        return {"state": "idle"}
    run, data = max(active.items(),
                    key=lambda item: float(item[1].get("started") or 0))
    return {"state": "active", "run": run, "sha": data.get("sha"),
            "started": data.get("started"),
            "hosts": dict(data.get("hosts") or {})}


def hold_lock(tx) -> None:
    """#9921: the shared staging lock, also held by a VM halt effect.

    `record(exclusive=True)` takes it for its check-and-write transaction; the
    adapter takes the same lock before committing a stop intent or running the
    halt command, so a start and a halt can never interleave. Transaction
    scoped: released at commit, also on rollback or a lost connection.
    """
    tx.query("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (EVENT,))


def deferred_hosts(state) -> frozenset[str]:
    """#10661: hosts the active sequence reports absent and deferred.

    Such a host was excluded from the sequence (its burst stop request is
    pending or settled) and will be updated on its return, never below. Only
    an active, readable sequence names a deferral; unknown or absent state
    never exempts a host.
    """
    if not isinstance(state, dict) or state.get("state") != "active":
        return frozenset()
    hosts = state.get("hosts")
    if not isinstance(hosts, dict):
        return frozenset()
    return frozenset(
        str(name) for name, step in hosts.items()
        if isinstance(step, dict)
        and str(step.get("stage") or "") == "absent"
        and str(step.get("verdict") or "") == "reporte")


def refusal_text(state, *, host=None) -> str | None:
    """#9921: why a staging state forbids a halt, or None when it is idle.

    #10661: with `host`, a host the active sequence reports absent and
    deferred does not hold its stop; an unreadable state still refuses.
    """
    if state.get("state") == "active":
        if host is not None and host in deferred_hosts(state):
            return None
        return "staging in progress (%s, %s)" % (
            state.get("run") or "run inconnu",
            str(state.get("sha") or "?")[:12])
    if state.get("state") == "unknown":
        return "staging state unreadable: %s" % (
            state.get("reason") or "no measurement")
    return None


def active_request(db) -> dict:
    """#10031: a staging request queued or preparing, as the drain guard reads it.

    The launcher's first `staging.sequence` snapshot comes only after the
    executor prepared its worktree and the script checked the drained hosts.
    A drain opened in that window leaves the host merely `draining` when the
    script starts: `staging-off` requires a settled `idle-drained` stop, so
    the host stays required and its rolling restart runs with the claims
    closed. A pending request inside its start deadline, or a running one
    whose launcher has not published yet, is that handoff.

    A blocked, expired or terminal request never holds: it will not start.
    Unreadable history is doubt and holds, as for the sequence log.
    """
    try:
        events = storage.of(db).events
        rows = events.latest_type(REQUEST_EVENT, 60, LIMIT)
        if len(rows) >= LIMIT:
            return {"state": "unknown", "reason": "staging requests truncated"}
    except Exception as exc:  # noqa: BLE001 - unreadable requests forbid the drain
        return {"state": "unknown", "reason": type(exc).__name__}
    now = time.time()
    for row in rows:
        data = row.get("data") or {}
        if not isinstance(data, dict):
            continue
        state = str(data.get("state") or "")
        if state not in ("pending", "running"):
            continue
        if str(data.get("blocked_reason") or ""):
            continue
        if state == "pending":
            deadline = data.get("deadline")
            if (isinstance(deadline, (int, float))
                    and not isinstance(deadline, bool) and now >= deadline):
                continue
            return {"state": "active", "kind": "pending",
                    "run": data.get("request"), "sha": data.get("sha")}
        return {"state": "active", "kind": "starting",
                "run": data.get("run") or data.get("request"),
                "sha": data.get("sha")}
    return {"state": "idle"}


def request_refusal_text(state) -> str | None:
    """#10031: why a staging request forbids the drain, or None when none is live."""
    if state.get("state") == "active":
        what = "pending" if state.get("kind") == "pending" else "starting"
        return "staging request %s (%s, %s)" % (
            what, state.get("run") or "request inconnue",
            str(state.get("sha") or "?")[:12])
    if state.get("state") == "unknown":
        return "staging requests unreadable: %s" % (
            state.get("reason") or "no measurement")
    return None


def hold_guard(db, *, host=None):
    """#9921: re-read the staging log under the shared lock, before an effect.

    The halt path already read `active_run` as one input of its evidence; that
    read can be stale by the time the command runs. Called inside the tick's
    transaction, this takes the start's lock and re-reads the log under it: a
    sequence that won the race is seen, and a start cannot slip between this
    read and the effect (the lock is held until commit). Returns the refusal
    text, or None when no sequence is in flight. #10661: a host the sequence
    reports absent and deferred is not refused.
    """
    hold_lock(db)
    return refusal_text(active_run(db), host=host)


def _halting_hosts(tx, db=None) -> list[str]:
    """#9921: hosts on which the halt command may run.

    The durable stop journal is the authority, not the latest event: a start
    that only checks the log could miss a halt committed a moment earlier, and
    a crash after `halt_argv` loses nothing durable because `halt intent` was
    committed before the command. A return can close the request as obsolete
    (`HALT_SUPERSEDED`) while the command is still in flight: an obsolete row
    whose marker says the halt may run keeps reserving the host until the live
    control leaves `draining`/`returning` (a completed return proves the host
    back) or a new generation/epoch replaces the wave. A stale
    generation/epoch is not current and does not block.
    """
    from ameesh import release_cutoff
    hosts = list(release_cutoff.topology_for(db if db is not None else tx).hosts)
    # An unreadable topology must not disable the halt guard.
    host_filter = "and v.host = any(%s) " if hosts else ""
    params = (list(HALT_STATUSES), sorted(HALT_MARKERS))
    if hosts:
        params += (hosts,)
    rows = tx.query(
        "select distinct v.host from vm_adapter_requests v "
        "join host_lifecycle h on h.host=v.host "
        " and h.generation=v.generation and h.release_epoch=v.release_epoch "
        "where v.state='idle-drained' and v.status = any(%s) "
        "and v.result = any(%s) "
        "and h.mode in ('draining','returning') "
        + host_filter + "order by v.host limit 8",
        params)
    return [str(row.get("host")) for row in rows if row.get("host")]


def record(db, snapshot: dict, *, exclusive: bool = False,
           supersede=()) -> int:
    """Write only the public, bounded progress fields, using the shared log.

    #4885: with `exclusive`, the start of a sequence is refused (`Busy`) while
    another run is in flight, whatever path launched it: the elected executor
    (#4880), a manual `staging.sh`, or the synchronous release. Check and
    write share one transaction under an advisory lock, so two starts never
    both pass.
    """
    run = str(snapshot["run"])
    sha = str(snapshot["sha"])
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", run):
        raise ValueError("invalid staging run identifier")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid staging commit")
    state = snapshot["state"]
    if state not in TERMINAL | {"running"}:
        raise ValueError("invalid staging state")
    started, deadline = float(snapshot["started"]), float(snapshot["deadline"])
    if not math.isfinite(started) or not math.isfinite(deadline) or deadline <= started:
        raise ValueError("invalid staging deadline")
    if len(snapshot.get("hosts", {})) > 64:
        raise ValueError("too many staging hosts")
    data = {"run": run, "sha": sha, "state": state,
            "started": started, "deadline": deadline,
            "hosts": {str(host)[:128]: _public_step(step)
                      for host, step in snapshot.get("hosts", {}).items()},
            "notify": str(snapshot.get("notify") or "")[:128]}
    # #6520: the launcher names its host, so a busy door can name its holder
    # from any host. Older launchers omit it; the reader says "inconnu".
    if isinstance(snapshot.get("host"), str) and snapshot["host"].strip():
        data["host"] = snapshot["host"].strip()[:128]
    for key in _LIVENESS:
        if key in snapshot:
            data[key] = _finite(snapshot[key], key)
    # #5450: the monitored stop keeps the overdue() reason that caused it.
    if isinstance(snapshot.get("reason"), str) and snapshot["reason"].strip():
        data["reason"] = snapshot["reason"].strip()[:300]
    if not exclusive:
        return storage.of(db).events.record(EVENT, "staging-run:" + run, None, data)
    with db.transaction() as tx:
        hold_lock(tx)
        st = storage.of(tx)
        # Plain SQL, not `events.latest_type`: from bureau-goal this module
        # runs from stdin against the package installed on HOTE_OUTILS, which
        # may predate it (review qa-01). Only `events.record` is assumed.
        rows = tx.query(_LATEST_SQL, (EVENT, LIMIT))
        if len(rows) >= LIMIT:
            # Unobservable is refused like busy: no host is modified.
            raise Busy("staging history truncated; exclusivity unobservable")
        # A start is a new run: an identifier already in the log (inherited
        # or reused `STAGING_RUN_ID`, even with a proved stop) never passes,
        # else two launchers sharing it would both start (review cx3/qa-01).
        # Progress updates of the started run use `exclusive=False`.
        if any((r.get("data") or {}).get("run") == run for r in rows):
            raise Busy("staging run identifier already used: " + run)
        # Plain SQL supports packages with an older installed event store.
        # Missing proofs retain blockers, so a bounded read fails closed.
        attested = tx.query(
            "select id, data from ameesh_events where type = %s"
            " and created_at > now() - make_interval(days => 60)"
            " order by id desc limit %s", ("staging.attested", LIMIT))
        active = in_flight(rows, attested=attested)
        others = {run: data for run, data in active.items() if run not in supersede}
        if others:
            raise Busy("staging sequence already running: " + ", ".join(others))
        # #9921: the halt command may run once `halt intent` is durable (and
        # did run if the process died before `halt sent`); the OS may go down
        # under the release. Refused (75, retried) until the host is stopped
        # and returns, or the stop request is settled.
        halting = _halting_hosts(tx, db)
        if halting:
            raise Busy("host halt in progress: " + ", ".join(halting))
        # A superseded run was proved stopped: close it as failed, in the
        # same transaction, so it blocks no later start. The alerts pass
        # keeps reporting it until a successful run settles it.
        for old in active:
            if old in supersede:
                st.events.record(EVENT, "staging-run:" + old, None,
                                 dict(active[old], state="failed"))
        return st.events.record(EVENT, "staging-run:" + run, None, data)


def _attestation_partielle(data) -> bool:
    """#10564 : une attestation partielle nomme ses hotes non attestes."""
    return isinstance(data, dict) and (
        bool(data.get("partiel")) or "non_attestes" in data)


def _attested_ids(rows, *, completes_only: bool = False) -> dict[str, int]:
    """Newest shared attestation id per commit (actif.py writes one per sha).

    `completes_only` ignore les attestations partielles (#10564) : elles
    soldent un run termine (`in_flight`) mais ne prouvent pas qu'un echec ou
    qu'une demande en attente est couvert, un hote non atteste pouvant etre
    precisement celui qui a echoue.
    """
    out = {}
    for row in rows or ():
        data = row.get("data") or {}
        if completes_only and _attestation_partielle(data):
            continue
        sha = data.get("sha")
        if isinstance(sha, str) and len(sha) == 40:
            out[sha] = max(out.get(sha, 0), int(row.get("id") or 0))
    return out


#: #5558: proved (ancestor, descendant) pairs; a refusal is not cached, the
#: clone may fetch the descendant before the next pass
_DESCENDS: set = set()


def ancestry_repos(cfg=None) -> list[str]:
    """#5558: local ameesh clones that can prove a commit's ancestry.

    In order: the clone declared to the host (`radar.projects`, the package's
    own repository read from its origin, #7795), the deployment clone beside
    the sealed venv (`~/.local/share/ameesh/src`, fetched by every install, and
    the `src-<sha7>` snapshot of a `venv-<sha7>`), then the source checkout this
    module runs from. Only existing directories are kept; a non-repository
    simply never proves anything.
    """
    found = []
    if cfg is not None:
        try:
            from . import migrations
            repo = migrations.package_repo()
            declared = migrations.checkout_for(repo, cfg) if repo else None
        except Exception:  # noqa: BLE001 - a malformed radar proves nothing
            declared = None
        if declared:
            found.append(Path(declared))
    prefix = Path(sys.prefix).resolve()
    found.append(prefix.parent / "src")
    if prefix.name.startswith("venv-"):
        found.append(prefix.parent / ("src-" + prefix.name[len("venv-"):]))
    found.append(Path(__file__).resolve().parents[2])
    out = []
    for path in found:
        if path.is_dir() and str(path) not in out:
            out.append(str(path))
    return out


def git_descends(repos):
    """#5558: `descends(ancestor, descendant)` over `repos`.

    Any clone that proves the ancestry settles; an unknown commit, a
    non-repository or a git error answer False: doubt never settles a
    failure (the alert stays)."""
    def descends(ancestor: str, descendant: str) -> bool:
        if (ancestor, descendant) in _DESCENDS:
            return True
        from . import canon
        if not any(canon.git_contains(repo, ancestor, descendant)
                   for repo in repos):
            return False
        if len(_DESCENDS) >= 1024:
            _DESCENDS.clear()
        _DESCENDS.add((ancestor, descendant))
        return True
    return descends


def _git_descends(ancestor: str, descendant: str) -> bool:
    """Default ancestry, over the clones found without configuration."""
    return git_descends(ancestry_repos())(ancestor, descendant)


def _step(data: dict, host: str) -> tuple[str, str]:
    step = (data.get("hosts") or {}).get(host)
    if not isinstance(step, dict):
        return ("", "")
    return (str(step.get("stage") or ""), str(step.get("verdict") or ""))


def _rollback_outcome(step: dict) -> str:
    """#5706: how a host's last rollback step ended, or "" without one.

    Only `controle-retour ok` proves a successful rollback: the previous
    version was reinstalled and its units answered. A `retour ok` waits for
    that control, a `controle-retour ko` keeps the applied rollback
    unverified, and a `retour ko` failed (the host's state is unknown).
    """
    stage = str(step.get("stage") or "")
    verdict = str(step.get("verdict") or "")
    if stage == "controle-retour":
        return "ok" if verdict == "ok" else "unverified"
    if stage == "retour":
        if verdict == "ko":
            return "failed"
        if verdict == "ok":
            return "unverified"
    return ""


def _installation_text(hosts: dict) -> str:
    """#5691: how many hosts proved a target install, against the rest.

    Only hosts carrying the boolean `installed` count; an absent/deferred host
    (§14) is not a host awaiting installation. The workstation's `poste`
    pseudo-host is never a host of its own. A rolled-back host is reported
    apart: its rollback clears `installed`, but the installation did begin.
    #5706: the rollback outcomes are named apart — successful (control
    passed), applied but unverified (control failed or still to come), and
    failed. A failed rollback never counts as an installed target, even from
    an older snapshot whose `installed` stayed true. An older snapshot without
    the field answers nothing, so its alert text is unchanged.
    """
    entries = dict(hosts or {})
    # `poste` is the pseudo-host of the workstation's backup/migration steps:
    # it is the same machine as `pc-smichea`, never a host to count (auditor).
    entries.pop("poste", None)

    def stage_of(step: dict) -> str:
        return str(step.get("stage") or "")

    steps = [step for step in entries.values()
             if isinstance(step, dict)
             and (stage_of(step), str(step.get("verdict") or "")) != _DEFERRED
             # `sequence` is the run's own closing step, not a host.
             and stage_of(step) != "sequence"
             and isinstance(step.get("installed"), bool)]
    if not steps:
        return ""
    outcomes = [_rollback_outcome(step) for step in steps]
    # A rollback attempt means the target commit is not the installed one; a
    # failed `retour ko` leaves the host in an unknown state, which never
    # proves the target either.
    done = sum(1 for step, outcome in zip(steps, outcomes)
               if not outcome and step["installed"])
    total = len(steps)
    rolled = outcomes.count("ok")
    unverified = outcomes.count("unverified")
    failed = outcomes.count("failed")

    def counted(number: int, singular: str, plural: str) -> str:
        return "%d %s" % (number, singular if number == 1 else plural)

    named = []
    if rolled:
        named.append(counted(rolled, "retour arrière effectué",
                             "retours arrière effectués"))
    if unverified:
        named.append(counted(unverified, "retour appliqué mais non vérifié",
                             "retours appliqués mais non vérifiés"))
    if failed:
        named.append(counted(failed, "retour en échec", "retours en échec"))
    rollbacks = ", ".join(named)
    if done == total:
        return "Installation : %d installé(s) sur %d hôte(s)." % (done, total)
    if not done:
        if rollbacks:
            return ("Installation : 0 installé(s) sur %d hôte(s) — "
                    "installation commencée ; %s." % (total, rollbacks))
        # These steps only exist after the install attempt began; the installer
        # step itself proves it began, not that it succeeded.
        begun = any(stage_of(step) in _INSTALL_STEPS for step in steps)
        return ("Installation : 0 installé(s) sur %d hôte(s) — %s."
                % (total, "installation commencée, aucune preuve" if begun
                   else "préflight seul"))
    suffix = (", dont " + rollbacks) if rollbacks else ""
    return ("Installation : %d installé(s) sur %d hôte(s) — %d pas installé(s)%s."
            % (done, total, total - done, suffix))


def _unrepaired(run: str, latest: dict, ids: dict, descends) -> tuple[dict, bool]:
    """#5558: hosts `run` left unhealthy that later runs did not repair.

    A host the run left unhealthy (any last step but a passed health check or
    a declared absence) is repaired by a later run, on a commit descending
    from the failed one, that made it healthy or declared it absent and
    deferred (§14: a workstation off does not hold staging). The second value
    says whether at least one such later run made a host healthy, so a failure
    before any host step is not settled by an empty run. Unreached hosts were
    not modified and need no repair.
    """
    data = latest.get(run)
    if not data or data.get("state") in ("completed", "partial", "running"):
        return {}, False
    broken = {host: step for host, step in (data.get("hosts") or {}).items()
              if _step(data, host) not in (_HEALTHY, _DEFERRED)}
    proved = False
    for name in sorted(latest, key=ids.get):
        other = latest[name]
        if ids[name] <= ids[run] or not isinstance(other.get("sha"), str):
            continue
        healthy = {host for host in other.get("hosts") or {}
                   if _step(other, host) == _HEALTHY}
        if not healthy or not descends(data.get("sha"), other["sha"]):
            continue
        proved = True
        broken = {host: step for host, step in broken.items()
                  if _step(other, host) not in (_HEALTHY, _DEFERRED)}
        if not broken:
            break
    return broken, proved


def _repaired(run: str, latest: dict, ids: dict, descends) -> bool:
    """#5558: every host `run` left unhealthy was repaired by a later run."""
    broken, proved = _unrepaired(run, latest, ids, descends)
    return proved and not broken


def _latest_runs(rows) -> tuple[dict, dict]:
    latest = {}
    ids = {}
    for row in sorted(rows, key=lambda row: int(row["id"]), reverse=True):
        data = row.get("data") or {}
        if isinstance(data, dict) and data.get("run"):
            latest.setdefault(data["run"], data)
            ids.setdefault(data["run"], int(row["id"]))
    return latest, ids


def findings(rows: list[dict], *, now: float, attested=(),
             descends=None) -> list[dict]:
    """Latest snapshot of every run; no success inferred from process exit.

    `attested` carries the shared `staging.attested` events: a successful
    sequence whose last snapshot publication failed must not be alerted as
    interrupted (#4898 N2). An attestation settles a run only when it was
    written after that run's snapshot. #5558: a failure is also settled
    host by host (`_repaired`); `descends(ancestor, descendant)`
    defaults to git ancestry in the clones of `ancestry_repos()`.
    #5693: failures of one staging authority on a descending line of commits
    are one alert, carried by the most recent failed or running run of that
    line, with the union of the hosts still to repair. A newer run that fails
    before installing settles nothing; it keeps the alert, it does not add a
    second one.
    """
    latest, ids = _latest_runs(rows)
    proofs = _attested_ids(attested, completes_only=True)
    # An attestation is recorded before the launcher's terminal snapshot.  A
    # notification failure can therefore leave an `unattested` snapshot after
    # a valid proof. Restrict this recovery to a proof newer than this run's
    # first snapshot; an old proof for a repeated SHA must not settle it.
    first_ids = {}
    for row in rows:
        data = row.get("data") or {}
        if isinstance(data, dict) and data.get("run"):
            run = data["run"]
            first_ids[run] = min(first_ids.get(run, int(row["id"])), int(row["id"]))

    def attests(run, data):
        proof = proofs.get(data.get("sha"), 0)
        return (proof > ids[run] or
                (data.get("state") == "unattested" and
                 proof > first_ids[run] and first_ids[run] < ids[run]))
    descends = descends or _git_descends
    # A complete deployment by the same staging authority settles an earlier
    # failure. A partial run settles it only through the hosts it repaired.
    completed = {}
    for run, data in latest.items():
        if (data.get("state") == "completed"
                or attests(run, data)):
            scope = data.get("notify", "")
            completed[scope] = max(completed.get(scope, 0), ids[run])
    # #5693: every unsettled run's hosts still to repair, computed once.
    still_broken = {}

    def remaining(run):
        if run not in still_broken:
            still_broken[run] = _unrepaired(run, latest, ids, descends)
        return still_broken[run]

    def settled(run):
        data = latest[run]
        if (data.get("state") in ("completed", "partial")
                or completed.get(data.get("notify", ""), 0) > ids[run]
                or attests(run, data)):
            return True
        broken, proved = remaining(run)
        return proved and not broken

    # Newest first: a failure joins the most recent unsettled run of the same
    # authority whose commit contains it, so a retry that proves nothing about
    # the earlier hosts cannot hide or duplicate their alert.
    groups = []
    for run in sorted(latest, key=ids.get, reverse=True):
        if settled(run):
            continue
        data = latest[run]
        for group in groups:
            head = latest[group[0]]
            if (head.get("notify", "") == data.get("notify", "")
                    and isinstance(data.get("sha"), str)
                    and isinstance(head.get("sha"), str)
                    and descends(data["sha"], head["sha"])):
                group.append(run)
                break
        else:
            groups.append([run])
    out = []
    for group in groups:
        run = group[0]
        data = latest[run]
        # #5693: the alert is carried by the newest run but keeps the identity
        # of the first failure of the line (`since`, `reason`): a later retry
        # neither resolves it nor raises a fresh one. Only a completed,
        # attested or repaired line makes it disappear; a human ack
        # acknowledges it without resolving it.
        first = group[-1]
        first_data = latest[first]
        state = data.get("state")
        late = overdue(data, now) if state == "running" else None
        # A running retry keeps the alert of the failures it is replacing:
        # nothing proves their hosts repaired yet (#5693).
        replaces_failure = any(latest[member].get("state") in ("failed", "unattested")
                               for member in group[1:])
        if state == "running" and late is None and not replaces_failure:
            continue
        hosts = dict(data.get("hosts") or {})
        for member in group[1:]:
            for host, step in sorted(remaining(member)[0].items()):
                hosts.setdefault(host, step)
        installation = _installation_text(hosts)
        if len(group) == 1:
            steps = "; ".join(_step_text(host, step)
                              for host, step in sorted(hosts.items()))
            detail = ("Staging %s (%s): %s; %s. %sVérifier le lanceur et "
                      "reprendre la séquence sous verrou, après arrêt "
                      "prouvé de l'ancien exécutant."
                      % (run, data["sha"][:12],
                         late[0] if late
                         else data.get("reason") or state,
                         steps or "aucune étape d'hôte terminée",
                         installation + " " if installation else ""))
        else:
            # Compact: the mail body is bounded, so the runs and the hosts
            # still to repair come before any per-run narration.
            names = ", ".join("%s (%s)" % (member, latest[member]["sha"][:12])
                              for member in group)
            steps = "; ".join(_step_text(host, step)
                              for host, step in sorted(hosts.items()))
            detail = ("Staging %s (%s): %s; échecs regroupés : %s; hôtes non "
                      "réparés : %s. %sVérifier le lanceur et reprendre la "
                      "séquence sous verrou, après arrêt prouvé de l'ancien "
                      "exécutant."
                      % (run, data["sha"][:12],
                         late[0] if late
                         else data.get("reason") or state,
                         names, steps or "aucune étape d'hôte terminée",
                         installation + " " if installation else ""))
        out.append({"schema": "ameesh-alert/1", "type": "staging_interrupted", "agent": None,
                    "since": first_data["started"],
                    "value": late[1] if late else now - first_data["started"],
                    "threshold": (late[2] if late
                                  else first_data["deadline"] - first_data["started"]),
                    "run": run, "sha": data["sha"], "hosts": hosts,
                    "reason": first, "urgent": True,
                    "orchestrators": [data["notify"]] if data.get("notify") else [],
                    "detail": detail})
    return out


def _beating_runs(rows, now: float) -> set:
    """#5425: running sequences that a heartbeat still proves on time."""
    latest = {}
    for row in sorted(rows, key=lambda row: int(row["id"])):
        data = row.get("data") or {}
        if isinstance(data, dict) and data.get("run"):
            latest[data["run"]] = data
    return {run for run, data in latest.items()
            if data.get("state") == "running" and "beat" in data
            and overdue(data, now) is None}


def request_findings(rows: list[dict], *, now: float, attested=(),
                     sequences=(), descends=None) -> list[dict]:
    """One alert per request key for the newest failure still unsettled.

    Reading only the latest request per key hid an earlier failed or blocked
    request behind a later partial one (#4898, P3/N3). History is read here;
    only a later *completed* deployment, or a shared attestation of the same
    commit, settles an earlier failure - a partial run may omit the failed
    host. #5558: a failed request whose run later runs repaired host by host
    (`_repaired`) is settled too.
    """
    proofs = _attested_ids(attested, completes_only=True)
    beating = _beating_runs(sequences, now)
    latest, ids = _latest_runs(sequences)
    by_key = {}
    for row in rows:
        data = row.get("data")
        key = row.get("object")
        if isinstance(data, dict) and key:
            by_key.setdefault(key, []).append(row)
    out = []
    for key in sorted(by_key):
        # One request is one uuid: its pending, running and terminal rows are
        # snapshots of the SAME request. Only the newest snapshot speaks for
        # it. Considering each row separately made the initial pending line
        # expire at its 300 s start deadline while the request was still
        # running healthily (the deployment deadline is set on the running
        # line) — a false urgent alert after 5 minutes, permanent after a
        # partial (#4898 B1).
        newest = {}
        for row in by_key[key]:
            request = row["data"].get("request")
            ident = int(row.get("id") or 0)
            if request not in newest or ident > int(newest[request].get("id") or 0):
                newest[request] = row
        group = sorted(newest.values(),
                       key=lambda row: int(row.get("id") or 0), reverse=True)
        completed = max((int(row["id"]) for row in group
                         if (row.get("data") or {}).get("state") == "completed"),
                        default=0)
        unsettled = []
        for row in group:
            data = row["data"]
            ident = int(row.get("id") or 0)
            state = data.get("state")
            # #5425: the sequence's own evidence judges a running request;
            # its fixed deadline raised a second, false alert.
            late = (state in ("pending", "running")
                    and now >= data.get("deadline", float("inf"))
                    and not (state == "running" and data.get("run") in beating))
            if ident <= completed or proofs.get(data.get("sha"), 0) > ident:
                continue
            if state == "failed" and _repaired(
                    data.get("run"), latest, ids, descends or _git_descends):
                continue
            # #6776: a cancellation is a traced gesture, not a failure;
            # an expiry is one: the requester's fallback must not assume it.
            if state in ("completed", "partial", "cancelled"):
                continue
            if state in ("failed", "expired") or data.get("blocked_reason") or late:
                unsettled.append((row, late))
        if not unsettled:
            continue
        row, late = unsettled[0]
        data = row["data"]
        later = sum(1 for other in group
                    if int(other.get("id") or 0) > int(row.get("id") or 0))
        request = data.get("request")
        sha = str(data.get("sha") or "")[:12]
        # #6761: the alert names the real cause the sequence consigned on the
        # request (last named error, already bounded and redacted there). The
        # generic "reprise refusée avant preuve d'arrêt…" misled the auditor
        # on #6532: a configuration refusal or a failed step is not a recovery.
        if data.get("state") == "expired":
            # #6776: the requester's fallback must not assume a live request.
            last = " ".join(str(data.get("last_blocked_reason") or "").split())[:300]
            detail = ("Staging request %s (%s) expirée : échéance de prise "
                      "dépassée sans prise%s ; aucun candidat ne la reprendra. "
                      "La reprendre (staging_executor resume, #9567) ou replier."
                      % (request, sha, " (dernier refus : %s)" % last if last else ""))
        elif data.get("blocked_reason"):
            detail = "Staging request %s (%s) blocked: %s" % (
                request, sha, " ".join(str(data["blocked_reason"]).split())[:300])
        elif late:
            detail = ("Staging request %s (%s) deadline exceeded"
                      % (request, sha))
        else:
            reason = " ".join(str(data.get("reason") or "").split())[:300]
            code = data.get("exit")
            detail = ("Staging request %s (%s) failed%s%s"
                      % (request, sha,
                         "" if code is None else " (exit %s)" % code,
                         (": " + reason) if reason
                         else " (aucune erreur nommée)"))
        if later:
            detail += (" %d demande(s) ultérieure(s), partielle(s) ou en cours, "
                       "ne soldent pas cet échec : seul un déploiement completed, "
                       "ou des hôtes rendus sains sur un commit descendant, "
                       "le solde." % later)
        out.append(dict(schema="ameesh-alert/1", type="staging_interrupted",
                        agent=None, since=None, value=None, threshold=None,
                        reason=key, urgent=True,
                        orchestrators=([data["notify"]]
                                       if data.get("notify") else []),
                        detail=detail))
    return out


#: #5727 (auditor C3 on #5495): the agents' canon may move ahead of the canon
#: the elected staging executor reads. Past one day, stale host fiches or
#: rules no longer stay silent.
CANON_DRIFT_S = 86400.0
#: Records read per executor key to find the newest one carrying `canon_ref`
#: (a submitted request does not carry it; only the executor's pass does).
CANON_HISTORY = 50


def canon_drift_findings(records, *, head: str, first_ahead, now: float) -> list[dict]:
    """One alert per executor key whose canon has fallen behind for a day.

    `records`: (key, data) pairs, the newest executor record carrying
    `canon_ref` per key. `head`: the commit of the agents' canon.
    `first_ahead(canon_ref, head)`: commit time of the oldest first-parent
    commit of `head` that `canon_ref` lacks, None when nothing lacks or when
    the agents' clone cannot judge (unknown commit: it may simply lag).
    #7053: a refused automatic refresh (`canon_refresh`) alerts at once,
    with its reason, whatever the age of the drift."""
    out = []
    for key, data in records:
        ref = str(data.get("canon_ref") or "")
        if not ref or not head or ref == head:
            continue
        since = first_ahead(ref, head)
        refresh = data.get("canon_refresh")
        refused = (str(refresh.get("reason") or "refused")
                   if isinstance(refresh, dict) and refresh.get("state") == "refused"
                   else "")
        # #7164 (pilot, 13/11 01:17): a pinned `canon_ref` is never moved by
        # a pass; the alert names the pin and the operator bump instead.
        pinned = isinstance(refresh, dict) and refresh.get("state") == "pinned"
        # A refusal alerts even when the agents' clone cannot date the drift
        # (the executor's commit unknown to it, e.g. after rewritten history).
        if not refused and (since is None or now - since < CANON_DRIFT_S):
            continue
        host = data.get("host")
        who = key if not host else "%s on %s" % (key, host)
        detail = ("Staging executor %s reads canon %s; the agents' canon is at %s, "
                  % (who, ref[:12], head[:12]))
        detail += ("ahead for %.1f d (threshold 1 d). " % ((now - since) / 86400.0)
                   if since is not None else "drift not datable from the agents' clone. ")
        detail += "Host fiches and rules read by staging may be stale. "
        if refused:
            detail += ("The automatic refresh was refused (%s): copy kept; fix "
                       "the cause, or see the operator gesture in "
                       "DEPLOIEMENT-HOTE-AGENTS.md." % refused[:200])
        elif pinned:
            detail += ("Its canon_ref is pinned (%s): no pass moves it; a staging "
                       "deployment advances it on the host's validated canon "
                       "(#8109). Without a deployment, or after a refusal, use the "
                       "operator bump in DEPLOIEMENT-HOTE-AGENTS.md "
                       "(\"canon_ref épinglé\")."
                       % str(refresh.get("ref") or ref)[:40])
        else:
            detail += ("Its next candidate tick refreshes the copy (#7053, "
                       "#7750); without one, see the operator gesture in "
                       "DEPLOIEMENT-HOTE-AGENTS.md.")
        out.append(dict(schema="ameesh-alert/1", type="staging_canon_stale",
                        agent=None, since=since, host=host,
                        value=now - since if since is not None else None,
                        threshold=CANON_DRIFT_S, reason=key, canon_ref=ref,
                        head=head, urgent=False,
                        orchestrators=([data["notify"]]
                                       if data.get("notify") else []),
                        detail=detail))
    return out


def executor_canons(db) -> list[tuple[str, dict]]:
    """The newest executor record carrying `canon_ref`, per request key.

    #8138: the event row is kept, not only its data: its `id` orders that
    pass against a candidate's tick, which may have read a newer canon."""
    events = storage.of(db).events
    out = []
    for row in events.latest_type("staging.request", 60, LIMIT):
        key = row.get("object")
        if not key:
            continue
        found = None
        for item in events.recent_type("staging.request", 60, CANON_HISTORY,
                                       object=key):
            data = item.get("data")
            if not (isinstance(data, dict) and data.get("canon_ref")):
                continue
            if found is None:
                found = item
                if "canon_refresh" in data:
                    break
            elif "canon_refresh" in data:
                # #7053: a later failed or blocked pass carries no refresh;
                # the refusal of the last completed one on the same copy
                # still speaks for it.
                current = found.get("data") or {}
                if data["canon_ref"] == current.get("canon_ref"):
                    found = dict(found, data=dict(
                        current, canon_refresh=data["canon_refresh"]))
                break
        if found is not None:
            out.append((key.split(":", 1)[-1], found))
    return out


def _first_ahead(repo: str):
    from . import canon

    def first(ref: str, head: str):
        if not (canon.git_commit(repo, ref) and canon.git_commit(repo, head)):
            return None
        out = canon._git_out(repo, "log", "--first-parent", "--reverse",
                             "--format=%ct", "%s..%s" % (ref, head))
        line = (out or "").splitlines()[:1]
        return float(line[0]) if line and line[0].isdigit() else None
    return first


def _newer_record(candidate: dict, held: dict) -> bool:
    """#8138: whether a shared-log record was inserted after another.

    `id` orders the journal; `ts` only speaks when a record carries no id
    (a fixture, or an older read)."""
    try:
        new_id = int(candidate.get("id") or 0)
        old_id = int(held.get("id") or 0)
    except (TypeError, ValueError):
        new_id = old_id = 0
    if new_id and old_id:
        return new_id > old_id
    try:
        return float(candidate.get("ts") or 0) > float(held.get("ts") or 0)
    except (TypeError, ValueError):
        return False


def canon_alerts(db, *, now: float, cfg) -> list[dict]:
    """#5727: the executor's `canon_ref` against the agents' canon head.

    The agents' canon is this host's default canon at its configured revision
    (`origin/main` without one). No canon or an unknown commit: no alert."""
    from . import canon
    path = getattr(cfg, "canon", "") if cfg is not None else ""
    # #11166: a bare canon mirror (VM adapter) reads like a clone.
    repo = canon.git_repository(path) if path else None
    if not repo:
        return []
    head = None
    for rev in ([cfg.canon_ref] if getattr(cfg, "canon_ref", "")
                else ["origin/main", "origin/HEAD"]):
        head = canon.git_commit(repo, rev)
        if head:
            break
    if not head:
        return []
    reads = {}
    for key, row in executor_canons(db):
        data = row.get("data") or {}
        reads[(key, data.get("host"))] = (row, data)
    # #7750: a candidate that never completed a pass has no record carrying
    # its `canon_ref`; its tick does, and the same drift rule applies.
    # #8138: for the same (key, host), the newest reading wins. A pass reads
    # its `canon_ref` at the start, before the canon-executant step that may
    # have advanced the pin (#8109); a fresher tick carries the new reading.
    # An older tick never masks a newer pass.
    for (key, host), tick in executor_ticks(db).items():
        data = tick.get("data") or {}
        if not isinstance(data, dict) or not data.get("canon_ref"):
            continue
        if not _tick_fresh(tick, data, host, now):
            continue
        pair = (key, host)
        held_row, held_data = reads.get(pair) or (None, {})
        if held_row is not None and not _newer_record(tick, held_row):
            continue
        fresh = dict(data, host=host, notify=data.get("role") or "")
        # #7053: a refusal of an unchanged copy still speaks even when the
        # newer tick carries no refresh of its own; it would otherwise delay
        # the alert until the one-day threshold.
        if (held_row is not None
                and held_data.get("canon_ref") == fresh["canon_ref"]
                and "canon_refresh" not in fresh
                and isinstance(held_data.get("canon_refresh"), dict)):
            fresh["canon_refresh"] = held_data["canon_refresh"]
        reads[pair] = (tick, fresh)
    return canon_drift_findings(
        [(key, data) for (key, _host), (_row, data) in reads.items()],
        head=head, first_ahead=_first_ahead(repo), now=now)


#: #7164 review B2: a venv refresh marked under way in the terminal record
#: (`venv_refresh.state == "running"`) keeps the alert quiet this long; past
#: it, its outcome never came and the alert speaks.
EXECUTOR_REFRESH_S = 7200.0

#: #7259: the source an alert names when no later tick reports the version.
PASS_SOURCE = "its last completed pass"


#: #7750: a tick older than this no longer speaks for its host (the timer
#: publishes every minute; a host that stopped ticking is another alert).
EXECUTOR_TICK_MAX_S = 3600.0


def _tick_fresh(tick: dict, data: dict, host: str, now: float) -> bool:
    """#7750: read a tick only while it is recent and its host a candidate."""
    try:
        ts = float(tick.get("ts") or 0)
    except (TypeError, ValueError):
        return False
    if not ts or now - ts > EXECUTOR_TICK_MAX_S:
        return False
    candidates = data.get("candidates")
    return not isinstance(candidates, list) or host in candidates


def _venv_ahead(reference: str, live: str, descends) -> bool:
    """#9911: the executor's venv commit descends from `reference` (the
    deployment it is compared with). A staging made by another path (bureau
    window, `--sans-retour`) moves the venv past the key's last completed
    pass: that is not a lag. Doubt (no `descends`, unknown commit) keeps the
    alert, as `git_descends` answers False."""
    if not live or not reference or descends is None:
        return False
    try:
        return bool(descends(reference, live))
    except Exception:  # noqa: BLE001 - doubt keeps the alert
        return False


def executor_version_findings(records, *, now: float, attested=(),
                              descends=None, ticks=None) -> list[dict]:
    """#7164: one alert per executor whose own venv lags staging.

    `records`: (key, row) pairs, the newest `completed` executor record per
    key with its event id. The executor's venv is only ever updated by its
    own completed pass (`venv_refresh`); its version (`executor_venv.live`,
    the one the next timer pass starts) must be the deployed commit, and not
    older than a staging attested afterwards by another path. A record
    without the field comes from an executor older than #7164: it alerts
    too, since nothing else would ever update it.

    #7259: `ticks` maps (key, host) to the newest `staging.executor` event of
    that executor on that host. Published after the pass (a higher id), its
    `executor_venv` is the version actually launched, read instead of the
    pass's: an install made after the last completed pass is not stale. The
    alert names the source it read.

    #7750: a candidate that never completed a pass has no `completed` row at
    all, so it was invisible here. Its newest tick is read against the commit
    the key's last completed pass deployed; an `ahead` or freshly refreshed
    venv is not stale. The alert names the host.
    #7818: the tick that predates that completed pass is not read at all: it
    could not yet have seen the deployment, and only the next tick can. One
    refresh interval no longer raises a false stale alert at each cutoff."""
    ticks = ticks or {}
    newest = None
    for row in attested or ():
        sha = (row.get("data") or {}).get("sha")
        if isinstance(sha, str) and len(sha) == 40 and (
                newest is None or int(row.get("id") or 0) > newest[0]):
            newest = (int(row.get("id") or 0), sha)
    out = []
    deployed = {}
    deployed_ids = {}
    covered = set()
    for key, row in records:
        data = row.get("data") or {}
        sha = str(data.get("sha") or "")
        host = data.get("host")
        if host:
            covered.add((key, host))
        if sha:
            # Newest completed record wins: its id places the deployment in
            # the shared log, and orders it against a candidate's tick.
            row_id = int(row.get("id") or 0)
            if key not in deployed_ids or row_id >= deployed_ids[key]:
                deployed[key] = sha
                deployed_ids[key] = row_id
        version = data.get("executor_venv")
        live = str(version.get("live") or "") if isinstance(version, dict) else ""
        source = PASS_SOURCE
        tick = ticks.get((key, host))
        tick_data = (tick.get("data") or {}) if tick else {}
        newer = bool(tick) and int(tick.get("id") or 0) > int(row.get("id") or 0)
        if newer:
            launched = tick_data.get("executor_venv")
            launched = (str(launched.get("running") or launched.get("live") or "")
                        if isinstance(launched, dict) else "")
            if launched:
                live = launched
                source = "the tick of %s at %s" % (host, time.strftime(
                    "%Y-%m-%d %H:%MZ", time.gmtime(float(tick.get("ts") or 0))))
        refresh = data.get("venv_refresh")
        if newer and isinstance(tick_data.get("venv_refresh"), dict):
            refresh = tick_data["venv_refresh"]
        target = sha
        running = (isinstance(refresh, dict) and refresh.get("state") == "running"
                   and not (source != PASS_SOURCE and live
                            and sha.startswith(live)))
        started = refresh.get("started") if running else None
        if running and isinstance(started, (int, float)) and (
                now - started < EXECUTOR_REFRESH_S):
            continue
        if isinstance(refresh, dict) and refresh.get("state") == "ahead":
            # #7750: manually moved past the last deployment; not a lag.
            continue
        if running:
            cause = ("the venv refresh of its last completed pass (%s) never "
                     "recorded its outcome" % sha[:12])
        elif not live:
            cause = ("its version is not recorded, neither by its last "
                     "completed pass nor by a later tick (executor older than "
                     "#7164, or venv unreadable)")
        elif not sha.startswith(live) and not _venv_ahead(sha, live, descends):
            cause = ("its last completed pass deployed %s but %s runs venv-%s"
                     % (sha[:12], "it" if source == PASS_SOURCE
                        else source, live))
            if isinstance(refresh, dict):
                cause += " (venv refresh %s%s%s)" % (
                    refresh.get("state") or "?",
                    " at %s" % refresh["step"] if refresh.get("step") else "",
                    ": %s" % str(refresh["reason"])[:200]
                    if refresh.get("reason") else "")
                if refresh.get("state") == "unconfigured":
                    cause += ("; configure the missing venv_update block in "
                              "staging-executor.json with this account's venv, "
                              "sealed operator package and work paths; refresh "
                              "runs after the next completed pass")
            else:
                cause += " (no venv refresh recorded)"
        elif (newest and newest[0] > int(row.get("id") or 0)
              and not newest[1].startswith(live) and descends is not None
              and descends(sha, newest[1])
              and not _venv_ahead(newest[1], live, descends)):
            target = newest[1]
            cause = ("staging %s was attested after its last pass, by another "
                     "path; venv-%s stays until its next completed pass"
                     % (target[:12], live))
        else:
            continue
        if live:
            cause += "; version read from %s" % source
        out.append(dict(
            schema="ameesh-alert/1", type="staging_executor_stale", agent=None,
            since=None, value=None, threshold=None, reason=key, host=host,
            executor_venv=live, sha=target, urgent=False,
            orchestrators=[data["notify"]] if data.get("notify") else [],
            detail=("Staging executor %s runs an old version: %s. Fixes to "
                    "the executor stay inactive until its venv moves; see "
                    "\"Venv de l'exécutant\" in DEPLOIEMENT-HOTE-AGENTS.md."
                    % (key, cause))))
    # #7750: candidates without a completed pass, read from their tick.
    for (key, host), tick in sorted(ticks.items()):
        if (key, host) in covered:
            continue
        sha = deployed.get(key)
        if not sha:
            continue
        # #7818: a tick written before the pass that named this deployment
        # could not have read it; wait for the next tick, the first able to.
        tick_id, pass_id = int(tick.get("id") or 0), deployed_ids.get(key) or 0
        if tick_id and pass_id and tick_id <= pass_id:
            continue
        data = tick.get("data") or {}
        if not _tick_fresh(tick, data, host, now):
            continue
        version = data.get("executor_venv")
        if not isinstance(version, dict) or not version:
            continue
        live = str(version.get("live") or version.get("running") or "")
        refresh = data.get("venv_refresh")
        if isinstance(refresh, dict) and refresh.get("state") in (
                "installed", "current", "ahead"):
            continue
        if live and (sha.startswith(live) or _venv_ahead(sha, live, descends)):
            continue
        if not live:
            cause = ("its version is not recorded (executor older than #7164, "
                     "or venv unreadable)")
        else:
            cause = ("no completed pass on this candidate; its tick of %s "
                     "launched venv-%s while the key's last completed pass "
                     "deployed %s" % (
                         time.strftime("%Y-%m-%d %H:%MZ",
                                       time.gmtime(float(tick.get("ts") or 0))),
                         live, sha[:12]))
            if isinstance(refresh, dict):
                cause += " (venv refresh %s%s%s)" % (
                    refresh.get("state") or "?",
                    " at %s" % refresh["step"] if refresh.get("step") else "",
                    ": %s" % str(refresh["reason"])[:200]
                    if refresh.get("reason") else "")
        out.append(dict(
            schema="ameesh-alert/1", type="staging_executor_stale", agent=None,
            since=None, value=None, threshold=None, reason=key, host=host,
            executor_venv=live, sha=sha, urgent=False,
            orchestrators=([data["role"]]
                           if isinstance(data.get("role"), str) else []),
            detail=("Staging executor %s on %s runs an old version: %s. Fixes "
                    "to the executor stay inactive until its venv moves; see "
                    "\"Venv de l'exécutant\" in DEPLOIEMENT-HOTE-AGENTS.md."
                    % (key, host, cause))))
    return out


def executor_probe_findings(records, *, now: float, ticks=None,
                            descends=None) -> list[dict]:
    """#11284: one alert per executor whose pinned quiescence probe lags.

    `records`: (key, row) pairs of completed passes; the newest one names the
    deployed commit of its key and its id orders the candidates' ticks.
    `ticks` maps (key, host) to the newest `staging.executor` event; its
    `probe` block carries whether the probe lives in the dedicated clone,
    the clone HEAD and the declared pin against the file's actual digest.
    A probe outside the clone (not managed), absent, or a clone already
    ahead of the deployed commit (#9911 rule) is silent; a tick that predates
    the completed pass is not read (#7818, same rule as the venv alert)."""
    ticks = ticks or {}
    deployed = {}
    deployed_ids = {}
    for key, row in records:
        data = row.get("data") or {}
        sha = str(data.get("sha") or "")
        if not sha:
            continue
        row_id = int(row.get("id") or 0)
        if key not in deployed_ids or row_id >= deployed_ids[key]:
            deployed[key] = sha
            deployed_ids[key] = row_id
    out = []
    for (key, host), tick in sorted(ticks.items()):
        data = tick.get("data") or {}
        probe = data.get("probe")
        if not isinstance(probe, dict) or not probe.get("in_repo"):
            continue
        if not _tick_fresh(tick, data, host, now):
            continue
        sha = deployed.get(key)
        if not sha:
            continue
        tick_id = int(tick.get("id") or 0)
        pass_id = deployed_ids.get(key) or 0
        if tick_id and pass_id and tick_id <= pass_id:
            continue
        clone_head = str(probe.get("clone_head") or "")
        expected = str(probe.get("expected") or "")
        actual = str(probe.get("actual") or "")
        ahead = (clone_head != sha
                 and _venv_ahead(sha, clone_head, descends))
        drift = ((clone_head != sha and not ahead)
                 or (bool(expected) and expected != actual))
        if not drift:
            continue
        cause = []
        if clone_head != sha and not ahead:
            cause.append("the dedicated clone is at %s while the deployed "
                         "commit is %s" % (clone_head[:12] or "?",
                                           sha[:12]))
        if expected and expected != actual:
            cause.append("its expected_sha256 pin is %s but the probe file "
                         "is %s" % (expected[:12], actual[:12] or "missing"))
        detail = ("Staging executor %s on %s runs a stale quiescence probe: "
                  "%s. The probe pin no longer follows the release; see "
                  "\"Sonde de quiescence\" in DEPLOIEMENT-HOTE-AGENTS.md."
                  % (key, host, "; ".join(cause)))
        out.append(dict(
            schema="ameesh-alert/1", type="staging_executor_stale", agent=None,
            since=None, value=None, threshold=None, reason=key, host=host,
            probe=probe, sha=sha, urgent=False,
            orchestrators=([data["notify"]] if isinstance(
                data.get("notify"), str) else
                ([data["role"]] if isinstance(data.get("role"), str) else [])),
            detail=detail))
    return out


def executor_versions(db) -> list[tuple[str, dict]]:
    """#7164: the newest completed executor record per request key."""
    events = storage.of(db).events
    out = []
    for row in events.latest_type("staging.request", 60, LIMIT):
        key = row.get("object")
        if not key:
            continue
        for item in events.recent_type("staging.request", 60, CANON_HISTORY,
                                       object=key):
            data = item.get("data")
            if isinstance(data, dict) and data.get("state") == "completed":
                out.append((key.split(":", 1)[-1], item))
                break
    return out


def executor_ticks(db) -> dict:
    """#7259: the newest `staging.executor` event per (key, host)."""
    from . import staging_executor
    out = {}
    for row in storage.of(db).events.latest_type(
            staging_executor.SEQUENCE_EVENT, 60, LIMIT):
        data = row.get("data")
        if isinstance(data, dict) and data.get("host"):
            pair = (data.get("key") or "", data["host"])
            if int(row.get("id") or 0) > int((out.get(pair) or {}).get("id") or 0):
                out[pair] = row
    return out


def vm_adapter_descends(repos):
    """Resolve worker venv commit prefixes in the same clone proving ancestry."""
    from . import canon
    def descends(ancestor, descendant):
        import re
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12,64}", value)
                   for value in (ancestor, descendant)):
            return False
        for repo in repos:
            try:
                a = canon.git_commit(repo, ancestor)
                b = canon.git_commit(repo, descendant)
                if a and b and canon.git_contains(repo, a, b):
                    return True
            except canon.GitError:
                continue
        return False
    return descends


#: #9941: same grammar as the staging catch-up anchor (`etiquette_release` in
#: staging.sh), so the alert names only a tag the root helper would accept.
_RELEASE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)[.](?:0|[1-9][0-9]*)\Z")


def _forge_release_tags(repo: str, sha: str) -> set:
    """#9979: release tags naming `sha` on the repo's `origin`, read-only.

    The staging executor maintains its clone with `git fetch --no-tags`
    (#4880), so the tag of a freshly released commit is absent locally.
    `ls-remote` reads the forge without touching the clone; the read is
    bounded and best-effort, and an unreachable or unreadable remote proves
    nothing.
    """
    from . import canon
    try:
        proc = canon._git(repo, "ls-remote", "--tags", "origin", timeout=30.0)
    except (canon.GitError, canon.GitDeadline, OSError):
        return set()
    if proc.returncode != 0:
        return set()
    found = set()
    peeled = {}
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
            continue
        name = parts[1][len("refs/tags/"):]
        if name.endswith("^{}"):
            peeled[name[:-3]] = parts[0]
        elif parts[0].lower() == sha:
            found.add(name)
    found.update(name for name, commit in peeled.items() if commit.lower() == sha)
    return {name for name in found if _RELEASE_TAG.fullmatch(name)}


def release_tag_of(repos, sha: str, *, forge: bool = False) -> str | None:
    """#9941: the unique release tag naming the staging commit, if any.

    Read from the local clones that already prove ancestry. Same uniqueness
    rule as the staging catch-up anchor: several tags on the commit are
    ambiguous and fall back to the untagged wording, and a clone that cannot
    be read proves nothing.

    #9979: with `forge`, when no local clone names the commit, the release
    tags of `origin` are read read-only (`ls-remote`). The staging mail uses
    it: the executor's clone is fetched with `--no-tags`, so a new release
    tag never lands there. The alert keeps the local read, which is enough on
    the observing host.
    """
    from . import canon
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return None
    sha = sha.lower()
    found = set()
    present = False
    for repo in repos:
        try:
            if canon.git_commit(repo, sha) is None:
                continue
            present = True
            listing = canon._git_out(
                repo, "for-each-ref",
                "--format=%(refname:strip=2) %(objectname) %(*objectname)",
                "refs/tags")
        except canon.GitError:
            continue
        for line in (listing or "").splitlines():
            parts = line.split()
            if len(parts) < 2 or not _RELEASE_TAG.fullmatch(parts[0]):
                continue
            if sha in parts[1:]:
                found.add(parts[0])
    if not found and forge and present:
        for repo in repos:
            found.update(_forge_release_tags(repo, sha))
    return found.pop() if len(found) == 1 else None


def vm_adapter_status(tick, sha, canon_ref, *, now, descends=None, tag=None):
    """#8547: worker evidence, shared by the alert and every staging report.

    Compare the running interpreter, not just the installation symlink. A
    worker ahead of staging is accepted only with proven git ancestry.
    Missing or stale evidence never claims a successful catch-up.

    #9941: `tag` is the unique release tag of the staged commit, when the
    caller could read one; the alert and the staging mail name it instead of
    claiming the version is untagged.
    """
    data = (tick or {}).get('data') or {}
    live = str(data.get('running_venv') or '').removeprefix('venv-')
    installed = str(data.get('venv') or '').removeprefix('venv-')
    reasons = []
    if not tick or now - float(tick.get('ts') or 0) > EXECUTOR_TICK_MAX_S:
        reasons.append('preuve worker absente ou perimee')
    if sha and not (live and (sha.startswith(live) or
                            (descends and descends(sha, live)))):
        reasons.append('runtime %s, staging %s' % (live or 'inconnu', sha[:12]))
    if sha and not (installed and (sha.startswith(installed) or
                                 (descends and descends(sha, installed)))):
        reasons.append('venv installe %s, staging %s' %
                       (installed or 'inconnu', sha[:12]))
    if not sha:
        reasons.append('staging atteste inconnu')
    if not canon_ref:
        reasons.append('canon scanner inconnu')
    if canon_ref and data.get('canon_ref') != canon_ref:
        reasons.append('canon worker %s, scanner %s' %
                       (data.get('canon_ref') or 'inconnu', canon_ref))
    if data.get('failure'):
        reasons.append('worker indisponible: ' + str(data['failure']))
    detail = '; '.join(reasons)
    return dict(state='reporte' if reasons else 'rattrape', sha=sha,
                running=live, installed=installed, version=data.get('version'),
                canon_ref=data.get('canon_ref'), tick_id=(tick or {}).get('id'),
                tick_ts=(tick or {}).get('ts'), tag=tag, detail=detail,
                catchup=data.get('catchup_helper') is True,
                automatic_catchup=(bool(tick) and 0 <= now - float(tick.get('ts') or 0) <= EXECUTOR_TICK_MAX_S
                                and isinstance(data.get('automatic_catchup'), dict)
                                and data['automatic_catchup'].get('active') is True))


def _newest_staging_sha(attested) -> str:
    newest = max(attested, key=lambda row: int(row.get('id') or 0), default={})
    return str((newest.get('data') or {}).get('sha') or '')


def vm_adapter_report(db, *, cfg, sha, now):
    from . import staging_executor, vm_adapter
    ticks = storage.of(db).events.recent_type(
        vm_adapter.WORKER_TICK_EVENT, 60, 1, object='vm-adapter:worker')
    repos = ancestry_repos(cfg)
    return vm_adapter_status(ticks[0] if ticks else None, sha,
                             staging_executor.canon_commit(cfg), now=now,
                             descends=vm_adapter_descends(repos),
                             tag=release_tag_of(repos, sha, forge=True))


def vm_adapter_findings(tick, attested, canon_ref, *, now, descends=None,
                        tag=None):
    sha = _newest_staging_sha(attested)
    status = vm_adapter_status(tick, sha, canon_ref, now=now, descends=descends)
    if status['state'] == 'rattrape':
        return []
    if tag:
        # #9941/#7660 : le cœur ne nomme pas le rôle qui porte le geste root ;
        # le courrier de staging (deploy/mise-a-jour/actif.py) le nomme.
        # #9987 : nommer le geste réellement posé (R3), pas l'outil de
        # rattrapage, absent tant que sa pose root n'est pas faite.
        # #10000 : R3 expire le 31/01/2027 (#10401) ; après, le repli est le feu root
        # de l'owner en séance, jamais un geste expiré.
        # #11110 : l'outil de rattrapage, une fois posé (sonde du worker), est
        # le geste ; R3 n'est plus que son repli.
        from . import vm_adapter
        following = ('taguée %s : %s. '
                     'Jamais en dessous.'
                     % (tag, vm_adapter.catchup_guidance(
                         tag, sha, posed=status['catchup'], now=now,
                         automatic=status['automatic_catchup'])))
    else:
        following = 'sans tag: en retard, attend tag. Jamais en dessous.'
    return [dict(schema='ameesh-alert/1', type='vm_adapter_drift', agent=None,
                 since=(tick or {}).get('ts'), value=None, threshold=None,
                 host=((tick or {}).get('data') or {}).get('host'),
                 reason='vm-adapter', sha=sha, urgent=False,
                 detail=('VM adapter REPORTE: ' + status['detail'] +
                         '. Pilote: suivre le rattrapage a chaque staging. '
                         'Verifier le venv actif et sa version, puis '
                         'rattraper runtime et canon par le mecanisme autorise; '
                         + following))]


def vm_adapter_alerts(db, *, cfg, now):
    from . import release_cutoff, staging_executor, vm_adapter
    events = storage.of(db).events
    ticks = events.recent_type(vm_adapter.WORKER_TICK_EVENT, 60, 1,
                               object='vm-adapter:worker')
    # No global alert on meshes that have never used this optional adapter.
    if not ticks and not vm_adapter.Queue(db).observations():
        return []
    attested = events.latest_type(release_cutoff.STAGING_EVENT, 60, LIMIT)
    repos = ancestry_repos(cfg)
    return vm_adapter_findings(ticks[0] if ticks else None, attested,
                               staging_executor.canon_commit(cfg), now=now,
                               descends=vm_adapter_descends(repos),
                               tag=release_tag_of(repos,
                                                  _newest_staging_sha(attested)))


def vm_checks_findings(attested, rereads=()) -> list[dict]:
    """#9623: root VM controls left behind by the deployed commit.

    The staging sequence does not install `/opt/ameesh-vm-adapter`; it records
    a `controles-vm` verdict per host in its attestation, with the lots whose
    delivered change sits in the stale file (lot/host/file link).  A `retard`
    there is a durable fact (a fix merged in `checks/health.py` stays inactive
    until the office replays the root gesture), so it surfaces as an alert
    until a newer attestation reports the copies caught up.  The alert names
    those lots: they are not active, hence not done (canon §5), while host
    activation itself is not withheld (canon §3).  `absent` (adapter never
    installed) and a missing field (older launcher) raise nothing.

    #9845: `rereads` (`staging.vm_checks_reread` data) are the reads made on
    a host after a declared root gesture; a newer conclusive read of the same
    commit replaces that host's verdict, so the alert clears without waiting
    for the next staging run and keeps the hosts still behind.
    """
    from . import vm_checks_reread
    completes = [row for row in attested or ()
                 if not _attestation_partielle(row.get('data') or {})]
    newest = max(completes, key=lambda row: int(row.get('id') or 0), default={})
    data = newest.get('data') or {}
    controles = data.get('controles_vm')
    if not isinstance(controles, dict) or controles.get('verdict') != 'retard':
        return []
    # A callable is read only here: no history read while nothing is stale.
    controles = vm_checks_reread.overlay(
        controles, data.get('sha'), newest.get('id'),
        rereads() if callable(rereads) else rereads)
    if not isinstance(controles, dict) or controles.get('verdict') != 'retard':
        return []
    hotes = controles.get('hotes')
    if not isinstance(hotes, dict):
        return []
    en_retard = sorted(hote for hote, fiche in hotes.items()
                       if isinstance(fiche, dict) and fiche.get('verdict') == 'retard')
    if not en_retard:
        return []
    lots = set()
    for hote in en_retard:
        fiche = hotes[hote]
        for lot in fiche.get('lots') or ():
            if isinstance(lot, str) and lot.startswith('#'):
                lots.add(lot)
        fichiers = fiche.get('fichiers')
        if isinstance(fichiers, dict):
            for detail in fichiers.values():
                if not isinstance(detail, dict) or detail.get('verdict') != 'retard':
                    continue
                for lot in detail.get('lots') or ():
                    if isinstance(lot, str) and lot.startswith('#'):
                        lots.add(lot)
    lots = sorted(lots, key=lambda lot: int(lot[1:]) if lot[1:].isdigit() else 0)
    details = '; '.join(
        '%s: %s' % (hote, (hotes[hote].get('detail') or 'copie en retard'))
        for hote in en_retard)
    sha = str(data.get('sha') or '')
    texte = ('VM root controls (/opt/ameesh-vm-adapter) are stale '
             'at %s: %s. ' % (sha[:12] if sha else 'inconnu', details))
    texte += ('No lot touching these files is active while the copy is stale '
              '(do not declare one done, canon §5). ')
    if lots:
        texte += 'Lots named by the history: %s. ' % ', '.join(lots)
    if not controles.get('lots_complets', True):
        texte += ('The lot list is incomplete (an uninstalled fix names no lot '
                  'or the history walk is bounded). ')
    texte += ('Operator with root on the host: replay the root installation '
              'from the deployed commit, check the health receipt, then run '
              '`ameesh staging-vm-reread --reason <lot>` on that host '
              '(read-only) to clear it before the next staging run. '
              'Staging host activation is not withheld (canon §3).')
    inactifs = [entree for entree in (controles.get('lots_inactifs') or ())
                if isinstance(entree, dict) and entree.get('lot')]
    return [dict(schema='ameesh-alert/1', type='vm_checks_stale', agent=None,
                 since=None, value=None, threshold=None, host=None,
                 reason='vm-checks', sha=sha, urgent=False, hosts=en_retard,
                 lots=lots, lots_inactifs=inactifs, detail=texte)]


def executor_alerts(db, *, now: float, cfg) -> list[dict]:
    """#7164: `executor_version_findings` over the shared log.
    #11284: and `executor_probe_findings` for the pinned quiescence probe."""
    from . import release_cutoff
    attested = storage.of(db).events.latest_type(
        release_cutoff.STAGING_EVENT, 60, LIMIT)
    versions = executor_versions(db)
    ticks = executor_ticks(db)
    descends = git_descends(ancestry_repos(cfg))
    return (executor_version_findings(
        versions, now=now, attested=attested,
        descends=descends, ticks=ticks)
        + executor_probe_findings(
            versions, now=now, ticks=ticks, descends=descends))


def alerts(db, *, now: float, cfg=None) -> list[dict]:
    # Do not swallow a read failure: the caller must keep the alert family
    # unreadable instead of resolving an existing alert through absence.
    events = storage.of(db).events
    rows = events.latest_type(EVENT, 60, LIMIT)
    if len(rows) >= LIMIT:
        raise RuntimeError("staging history truncated; resolution unobservable")
    from . import release_cutoff
    attested = events.latest_type(release_cutoff.STAGING_EVENT, 60, LIMIT)
    if len(attested) >= LIMIT:
        raise RuntimeError("staging attestations truncated; resolution unobservable")
    # The latest request per key only names the keys; the read of the history
    # itself is per key, on the partial (type, object, id) index. Reading one
    # latest row per key was the bug: a later partial hid an older failure
    # (#4898, P3/N3).
    latest_requests = events.latest_type("staging.request", 60, LIMIT)
    if len(latest_requests) >= LIMIT:
        raise RuntimeError("staging requests truncated; resolution unobservable")
    requests = []
    for row in latest_requests:
        key = row.get("object")
        if not key:
            continue
        # Escalate the window instead of refusing when a busy key grows: a
        # fixed 200-row read made the whole alert family unreadable after
        # about a month of normal releases (#4898 B2). At the cap the newest
        # rows are still read; only history older than the cap is not.
        limit = HISTORY_LIMIT
        while True:
            history = events.recent_type("staging.request", 60, limit,
                                         object=key)
            if len(history) < limit or limit >= HISTORY_MAX:
                break
            limit = min(limit * 2, HISTORY_MAX)
        requests.extend(history)
    # #5558: the host's clones, not this module's path: the sealed venv's
    # site-packages is not a repository.
    from . import vm_checks_reread
    descends = git_descends(ancestry_repos(cfg))
    return (findings(rows, now=now, attested=attested, descends=descends)
            + request_findings(requests, now=now, attested=attested,
                               sequences=rows, descends=descends)
            + vm_checks_findings(
                attested, lambda: vm_checks_reread.stored(db)))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", help="public staging snapshot, JSON")
    parser.add_argument("--exclusive", action="store_true",
                        help="refuse (exit 75) while another run is in flight")
    parser.add_argument("--supersede", action="append", default=[],
                        help="previous run whose stop was proved")
    args = parser.parse_args(argv)
    from ameesh import config, db as db_mod
    conn = db_mod.connect(config.load())
    try:
        record(conn, json.loads(args.snapshot), exclusive=args.exclusive,
               supersede=[run for run in args.supersede if run])
    except Busy as exc:
        reason_path = os.environ.get("STAGING_BUSY_REASON")
        if reason_path:
            try:
                Path(reason_path).write_text(str(exc), encoding="utf-8")
            except OSError:
                pass
        print(exc, file=sys.stderr)
        return BUSY
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
