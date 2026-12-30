# SPDX-License-Identifier: AGPL-3.0-only
"""`ameesh offload`: run a heavy command (full suite, e2e, Postgres suites,
builds) on a lending VM instead of the workstation (lot L159b, mode b1 of the
L159 study).

  ameesh offload run [--host H] [--profile P] [--repo NAME] [--timeout S]
        [--wait-timeout S] [--snapshot SHA] [--ready-file PATH]
        [--prepare-file PATH] [--prepare-timeout S] [--env K=V]...
        [--fallback local|none] -- <command...>
  ameesh offload status [--host H] [<job>]
  ameesh offload cancel [--host H] <job>

`run`:
1. takes an exact snapshot of the working tree (tracked and untracked files,
   ignored ones excluded) through a temporary index, `git write-tree` and
   `git commit-tree`: neither the agent's index nor its refs move. The
   snapshot has no parent: no history travels;
2. asks the VM for its recent snapshots, and sends a thin pack of what they
   lack;
3. runs the command there, in a throwaway checkout of the snapshot, in the
   same subdirectory. Output and exit code come back unchanged.

`--snapshot SHA` fige le contenu envoyé : le commit donné (déjà présent ici)
part tel quel au lieu d'une photographie de l'arbre de travail. Un appelant
qui doit garantir le contenu exécuté — la prévalidation du gel (#1770) — le
construit avec `snapshot_with()` puis le nomme, au lieu de dépendre de l'état
local (fichiers non suivis, flags `assume-unchanged`/`skip-worktree`).

The host is `--host` or `AMEESH_OFFLOAD_HOST` (an SSH destination, an alias
of ~/.ssh/config being the simplest). Without a host, when the VM is
unreachable before the job starts, or when it refuses or stops the job
(gate not `available`), the command runs on the workstation (`--fallback
local`, the default). A timeout, a cancel or a connection lost during the
job is never rerun: the suite may still be running on the VM.

#8553: the guest job is a run of the lending host, so `run` first reads that
host's `host_lifecycle` row from the mesh database: the row must be
`available` with claims open (no row: never withdrawn). `draining`,
`returning`, `lost` and `idle-drained` refuse before the snapshot is built —
a return or a reconciliation never races a guest job. When the row cannot be
proven — a mediated backend only admits `host_lifecycle.claims_open` for the
executor's own host, or a direct read fails — the host is refused and the
fallback runs locally; the read's cause is kept in the refusal note, and the
guest gate never decides alone. A database without the lifecycle table (older
schema) has no return to read and lets the run through. The read is bounded
by [`LIFECYCLE_CONNECT_TIMEOUT_S`].

The deciding read is the guest admission (`host_lifecycle.guest_admit`): under
the per-host guest lock (`host_lifecycle.guest_lock_key`, shared, one short
transaction) it refuses a host whose drain is pending or whose row is not
open, else records a guest lease. The lease, not a database session, protects
the job: the client renews it every [`GUEST_RENEW_S`] and cancels the job on
the VM when it can no longer renew it for [`GUEST_UNPROVEN_S`], well before
the lease expires ([`GUEST_LEASE_TTL_S`]); a drain proceeds only without a
live lease, so it never starts under a running guest job, even when the
client's connection is lost. A drain deferred by a lease leaves a pending
marker that refuses every new admission (the running jobs finish); a forced
drain revokes the leases and each client cancels its job at its next renewal.
Several guest jobs share the host's slots.

A suspended client can neither renew its lease nor cancel its job (#8553 B of
cx2), so the lender enforces the lease itself: the client passes
[`GUEST_WATCHDOG_S`] to the guest shell and sends it a `renew` line on the
run's session every [`GUEST_RENEW_S`]. Without one the shell stops the job on
its own, before the mesh lease can expire — a drain that sees no live lease
therefore never starts under a job that still runs. A guest shell that does
not know the option refuses the run (the client falls back locally): an
unprotected guest job is never started.

During the N-1 deployment (B of cx2 on f9829ad5), an old client and an old
shell can still start a job with no admission and no lease; the database
alone cannot see it. The drain therefore also requires the lender's own fresh
reading: the same sample must count no live guest shell or job
(`guest_jobs`) and prove that the installed shell enforces the lease — its
exact digest (`guest_shell`) or, since #9585, a protocol at least
`LEASE_PROTOCOL` (`guest_shell_protocol`), so a shell from a neighbouring
release does not block every return during a staggered deployment. An old job
keeps the count non-zero, a shell from before the lease carries no such
protocol, and an old runner proves neither: the drain is deferred (and keeps
refusing new guest jobs) until the host is updated and the old jobs are gone,
or the operator forces it with a reason. The deferral's cause is kept in
`guest_drain_requests.reason` (`ameesh host status`) and journaled as
`host.drain_deferred` when it changes. See `deploy/guest/README.md`.

`--timeout` bounds the guest job's command from the `start` of its slot; it
does not bound the client's wait for a slot, the transport or the snapshot.
`--wait-timeout` bounds that whole local wait (snapshot construction and push
included): at the deadline the client asks the VM to cancel the job, closes
the session and exits 124; the guest shell also cancels a job whose session
is gone. No local rerun. `--ready-file` (#11540) is written at the guest's
`start` (slot held, preparation done, command about to run), so the caller
arms its series bound there. `--prepare-file` / `--prepare-timeout` (#11555)
mark the guest's `prepare` phase (checkout, dependency cache of the profile,
before hook) and give that preparation its own wait bound, excluded from the
series bound; its duration is logged separately.

`AMEESH_OFFLOAD_SSH` replaces the `ssh` command (tests, or extra options).
The VM side is `ameesh.platform.offload_shell` (forced command of the SSH key).
"""
from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .platform.offload_shell import NONCE_RE, PREFIX, result_mac

#: exit code when the VM refused or stopped the job and no fallback is allowed
EX_TEMPFAIL = 75
#: once the result is in, how long the session may take to end (then closed)
RESULT_GRACE_S = 10.0
#: bounds of the short calls (`put --have`, `cancel`, `status`) and of the
#: snapshot's upload
CALL_TIMEOUT_S = 60.0
PUT_TIMEOUT_S = 1800.0
#: #8553: the lifecycle read before a guest job is bounded: the mesh database
#: answers in tens of milliseconds, and a host whose state cannot be proven
#: open must not receive a job during a return or a drain.
LIFECYCLE_CONNECT_TIMEOUT_S = 3.0
#: #8553: a guest lease expires this long after its last renewal; a drain
#: waits for it, never for a database session.
GUEST_LEASE_TTL_S = 90.0
#: #8553 B (cx2): the lender enforces the lease itself. The client renews
#: this watchdog on the run's SSH session (`renew` lines, see
#: [`_LeaseBeat`]); without one the guest shell stops the job. It must expire
#: well before the mesh lease ([`GUEST_LEASE_TTL_S`]) so a suspended client
#: (which can neither renew nor cancel) leaves no job under a drain.
GUEST_WATCHDOG_S = 45.0
#: #8553: the client renews its lease at this interval (one short connection
#: each time, no session held through the job).
GUEST_RENEW_S = 5.0
#: #8553: without a proven renewal for this long, the job is cancelled on the
#: VM: with [`GUEST_CANCEL_TIMEOUT_S`] it ends before the lease can expire.
GUEST_UNPROVEN_S = 20.0
GUEST_CANCEL_TIMEOUT_S = 30.0
#: #8553 N (auditeur): one cancel is not a proof. A VM that ignores the first
#: ask (timeout, refused exit) would let the job survive past its lease, so
#: the cancel is retried in short bounded attempts until the window of
#: [`GUEST_CANCEL_TIMEOUT_S`] closes — itself under [`GUEST_LEASE_TTL_S`].
GUEST_CANCEL_ATTEMPT_TIMEOUT_S = 5.0
GUEST_CANCEL_RETRY_S = 1.0
GUEST_CANCEL_ATTEMPTS = 5
#: answer of a database without the lease table (older schema): admitted
#: without a lease, like a database without the lifecycle table.
GUEST_SCHEMA_OLD = "schema without guest leases"
#: #8553: eligibility cannot be proven — a mediated backend's closed contract
#: only serves `host_lifecycle.claims_open`, forced to the executor's own host,
#: so the lending host's row is out of reach: the host is refused and the job
#: falls back locally, never a guest job on an unproven host.
LIFECYCLE_UNPROVEN = "eligibility unavailable"
#: prefix of an unreadable direct database: the caller refuses the host under
#: [`LIFECYCLE_UNPROVEN`] and keeps this cause in the note — a read failure
#: proves nothing, so no guest job leaves on it (the guest gate does not
#: consult the lifecycle itself).
LIFECYCLE_UNREADABLE = "unreadable: "
#: snapshot identity: fixed, so that the same tree gives the same commit id
SNAP_ENV = {"GIT_AUTHOR_NAME": "ameesh offload", "GIT_AUTHOR_EMAIL": "offload@ameesh",
            "GIT_COMMITTER_NAME": "ameesh offload", "GIT_COMMITTER_EMAIL": "offload@ameesh"}


#: `snapshot_with` et le pack envoyé lisent les objets sans `refs/replace`
#: (#1819) : un remplacement local changerait l'arbre envoyé sans changer le
#: SHA nommé
NO_REPLACE = ("--no-replace-objects",)
NO_REPLACE_ENV = {"GIT_NO_REPLACE_OBJECTS": "1"}


class OffloadError(Exception):
    """The offload could not happen (local git, or the VM is unreachable)."""


class ClientTimeout(OffloadError):
    """The client's own wait budget expired: the job is stopped, never rerun."""


class SnapshotTimeout(OffloadError):
    """The client's wait budget expired while building the snapshot (#2665)."""


def _left(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _bounded(cap: float, deadline: float | None) -> float:
    """Le plafond d'un appel réseau, jamais au-delà de l'échéance locale."""
    left = _left(deadline)
    if left is None:
        return cap
    if left <= 0:
        raise ClientTimeout("client wait budget exhausted before the snapshot push")
    return min(float(cap), left)


def _note(text: str) -> None:
    sys.stderr.write("ameesh offload: %s\n" % text)
    sys.stderr.flush()


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())[:160]


def _control_refusal(source, host: str) -> str:
    """#8553: the host row read from `source` (connection or transaction).

    A database without the lifecycle table (older schema) has no return to
    read and lets the run through, like an absent row. Every other error is
    raised: the caller turns it into an unproven host, never a silent pass.
    """
    from . import db as db_mod, host_lifecycle, storage

    try:
        row = storage.of(source).host_lifecycle.get(host)
    except db_mod.DbError as exc:
        if _missing_relation(exc, "host_lifecycle"):
            return ""
        raise
    return host_lifecycle.guest_refusal(row)


def _missing_relation(exc, table: str) -> bool:
    """An older schema without `table`: SchemaMissing, or the plain DbError
    (42P01) the psql driver reports for a missing relation."""
    from . import db as db_mod

    if isinstance(exc, db_mod.SchemaMissing):
        return True
    return isinstance(exc, db_mod.DbError) and (
        getattr(exc, "sqlstate", None) == "42P01"
        or ("does not exist" in str(exc) and table in str(exc)))


def _lifecycle_refusal(host: str) -> str:
    """#8553: why `host` cannot take a guest job now, "" when it may.

    The rule names `host_lifecycle`: the row must be `available` with claims
    open (no row: the host was never withdrawn, same reading as
    `host_lifecycle.closed_hosts`). A mediated backend cannot read that row
    (its contract only admits `host_lifecycle.claims_open`, forced to the
    executor's own host): it returns [`LIFECYCLE_UNPROVEN`] and the caller
    refuses the host, so the fallback runs locally — a guest job never leaves
    on an unproven host. A direct database without the lifecycle table (older
    schema) cannot carry a return and lets the run through. An unreadable
    direct database is returned under [`LIFECYCLE_UNREADABLE`]: the caller
    refuses the host as unproven and replays the cause in its note, so a read
    failure never lets a guest job leave.
    """
    try:
        import dataclasses

        from . import config, db as db_mod, host_lifecycle, storage

        cfg = config.load()
        if getattr(cfg, "backend", "") == "mediated":
            # No local mesh database: the closed contract cannot answer for
            # the lending host at all. Prove nothing, refuse the host.
            return LIFECYCLE_UNPROVEN
        timeout = float(getattr(cfg, "connect_timeout", 0.0)
                        or LIFECYCLE_CONNECT_TIMEOUT_S)
        cfg = dataclasses.replace(
            cfg, connect_timeout=max(1.0, min(timeout, LIFECYCLE_CONNECT_TIMEOUT_S)))
        conn = db_mod.connect(cfg, writer=False)
        try:
            if storage.is_remote(conn):
                # A mediated connection reaches the same closed contract even
                # when the configuration does not say `mediated` (#8553 B1).
                return LIFECYCLE_UNPROVEN
            return _control_refusal(conn, host)
        finally:
            conn.close()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - unreadable is said, not fatal
        return LIFECYCLE_UNREADABLE + _one_line(str(exc) or type(exc).__name__)


def _guest_call(operation) -> str:
    """#8553: one guest lease operation on a short connection of its own.

    Same proof rules as [`_lifecycle_refusal`]: a mediated backend cannot
    reach the lending host's lease ([`LIFECYCLE_UNPROVEN`]); any failure is
    returned under [`LIFECYCLE_UNREADABLE`], never a silent pass. Connection
    and statements are bounded, so a renewal never hangs past its window."""
    try:
        import dataclasses

        from . import config, db as db_mod, storage

        cfg = config.load()
        if getattr(cfg, "backend", "") == "mediated":
            return LIFECYCLE_UNPROVEN
        timeout = float(getattr(cfg, "connect_timeout", 0.0)
                        or LIFECYCLE_CONNECT_TIMEOUT_S)
        statement_ms = float(getattr(cfg, "statement_timeout_ms", 0.0) or 0.0)
        cap_ms = GUEST_RENEW_S * 2000.0
        cfg = dataclasses.replace(
            cfg, connect_timeout=max(1.0, min(timeout, LIFECYCLE_CONNECT_TIMEOUT_S)),
            statement_timeout_ms=min(statement_ms, cap_ms) if statement_ms > 0 else cap_ms)
        conn = db_mod.connect(cfg)
        try:
            if storage.is_remote(conn):
                return LIFECYCLE_UNPROVEN
            return operation(storage.of(conn).host_lifecycle) or ""
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unproven, never a silent pass
        if _missing_relation(exc, "guest_"):
            # An older schema has no guest lease and no drain that waits for
            # one, as it has no lifecycle row: nothing to hold.
            return GUEST_SCHEMA_OLD
        return LIFECYCLE_UNREADABLE + _one_line(str(exc) or type(exc).__name__)
    except SystemExit as exc:
        return LIFECYCLE_UNREADABLE + _one_line(str(exc) or type(exc).__name__)


def _cancel_bounded(remote, job: str, *,
                    timeout: float = GUEST_CANCEL_TIMEOUT_S) -> bool:
    """#8553 N: ask the VM to cancel `job`, bounded and retried.

    A single cancel is not a proof: a VM that ignores it (timeout, refused
    exit) would let the guest job outlive its lease. Short attempts are
    retried while the `timeout` window lasts; the whole window is bounded by
    [`GUEST_CANCEL_TIMEOUT_S`], which the lease budget already leaves below
    [`GUEST_LEASE_TTL_S`] ([`GUEST_UNPROVEN_S`] + cancel < TTL). True when an
    attempt was acknowledged, False when the window closed without one. Never
    raises: the caller is a watchdog thread or a run loop that must go on.
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    attempts = 0
    while attempts < GUEST_CANCEL_ATTEMPTS:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        attempts += 1
        attempt = max(0.1, min(GUEST_CANCEL_ATTEMPT_TIMEOUT_S, left))
        try:
            acknowledged = remote.cancel(job, timeout=attempt)
        except Exception:  # noqa: BLE001 - run_remote also closes the session
            acknowledged = False
        if acknowledged:
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(GUEST_CANCEL_RETRY_S, left))
    if attempts:
        _note("%s: cancel of job %s not acknowledged after %d attempt(s)"
              % (getattr(remote, "host", "the VM"), job, attempts))
    return False


class _GuestAdmission:
    """#8553: the guest lease of one job on the lending host.

    `__enter__` asks for the lease (`host_lifecycle.guest_admit`): a pending
    drain or a closed host row refuses, and the refusal word is returned. An
    admitted job is supervised: the lease is renewed every [`GUEST_RENEW_S`];
    a revoked or expired lease, or a host row that no longer admits guests
    (forced drain, loss), cancels the job on the VM — bounded and retried
    ([`_cancel_bounded`], #8553 N); a renewal that cannot be proven
    (connection lost, database down) is retried, and past
    [`GUEST_UNPROVEN_S`] without proof the job is cancelled too. `lost` is
    also read by [`run_remote`]'s loop, so a stuck renewal thread does not
    keep the job alive. `__exit__` hands the lease back only on a proof that
    the job ended — an authenticated result, or no session at all; a cancel,
    even acknowledged, is not one (the VM sends SIGTERM and returns without
    waiting). Otherwise the lease is kept and expires by itself, after the
    lender's watchdog ([`GUEST_WATCHDOG_S`], counted from the beat stopped at
    the loss) has stopped the job and before the lease TTL — so a drain never
    overlaps a guest job the VM may still be running (#8553 B de cx2,
    #49546/#49547).
    """

    def __init__(self, host: str, *, remote=None, state: dict | None = None):
        import secrets

        self.host = host
        self.remote = remote
        self.state = state if state is not None else {}
        self.token = secrets.token_hex(16)
        self.admitted = False
        self.lost_reason = ""
        self._lost = False
        self._last_ok = 0.0
        self._stop = threading.Event()
        self._thread = None
        self._mutex = threading.Lock()

    @property
    def lost(self) -> bool:
        if self._lost:
            return True
        if self.admitted and not self._stop.is_set() and (
                time.monotonic() - self._last_ok > GUEST_UNPROVEN_S):
            self.lost_reason = self.lost_reason or (
                "lease not renewed for %ds" % int(GUEST_UNPROVEN_S))
            return True
        return False

    def __enter__(self) -> str:
        refusal = _guest_call(lambda api: api.guest_admit(
            self.host, self.token, ttl_s=GUEST_LEASE_TTL_S))
        if refusal == GUEST_SCHEMA_OLD:
            return ""
        if refusal:
            return refusal
        self.admitted = True
        self._last_ok = time.monotonic()
        self._thread = threading.Thread(target=self._watch, daemon=True,
                                        name="guest-admission")
        self._thread.start()
        return ""

    def _watch(self) -> None:
        while not self._stop.wait(GUEST_RENEW_S):
            refusal = _guest_call(lambda api: api.guest_renew(
                self.host, self.token, ttl_s=GUEST_LEASE_TTL_S))
            if self._stop.is_set():
                return
            if not refusal:
                self._last_ok = time.monotonic()
                continue
            transient = (refusal == LIFECYCLE_UNPROVEN
                         or refusal.startswith(LIFECYCLE_UNREADABLE))
            if transient and time.monotonic() - self._last_ok <= GUEST_UNPROVEN_S:
                continue
            self._abandon(refusal[len(LIFECYCLE_UNREADABLE):]
                          if refusal.startswith(LIFECYCLE_UNREADABLE) else refusal)
            return

    def _abandon(self, reason: str) -> None:
        self.lost_reason = reason or "unproven"
        self._lost = True
        self.cancel_job()

    def cancel_job(self, *, timeout: float = GUEST_CANCEL_TIMEOUT_S) -> bool:
        """Cancel the announced job, bounded and retried, once (#8553 N).

        Whoever notices the loss first sends the attempts; a concurrent
        caller waits for their outcome instead of returning on an unproven
        stop (the mutex covers the attempts). True when the VM acknowledged
        the cancel. A VM that ignores the asks cannot leave the job alive
        past its lease: the retries close the window, and without an
        acknowledgement [`__exit__`] keeps the lease until it expires, so a
        drain never overlaps a job the watchdog may still be stopping."""
        job = (self.state or {}).get("job")
        if not job or self.remote is None:
            return False
        with self._mutex:
            if self.state.get("cancel_sent") == job:
                return bool(self.state.get("cancel_acked"))
            self.state["cancel_sent"] = job
            acknowledged = _cancel_bounded(self.remote, job, timeout=timeout)
            self.state["cancel_acked"] = bool(acknowledged)
            return acknowledged

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            # one renewal at most is in flight, bounded by its connection and
            # statement timeouts
            thread.join(timeout=LIFECYCLE_CONNECT_TIMEOUT_S + 2 * GUEST_RENEW_S)
        if not self.admitted:
            return
        if self.state.get("result_seen") or not self.state.get("session_started"):
            # a result proves the job ended (it is emitted after the run); no
            # session started means no guest job either. Both are safe to
            # hand back.
            _guest_call(lambda api: (api.guest_release(self.host, self.token)
                                     and ""))
            return
        # #8553 B de cx2 (#49546/#49547): a cancel, even acknowledged, is not
        # a proof of stop (the VM writes the marker and sends SIGTERM without
        # waiting), and the job id may never have arrived. Keep the lease: it
        # expires after GUEST_LEASE_TTL_S, while the lender's watchdog
        # (GUEST_WATCHDOG_S, counted from the beat stopped at the loss) stops
        # the shell's job first — so a drain cannot overlap a live job.
        _note("%s: no result proving the end of job %s; lease kept until it"
              " expires" % (self.host, self.state.get("job") or "?"))


def _git(repo: str, *args: str, env: dict | None = None, input: str | None = None,
         deadline: float | None = None) -> str:
    """Un appel git local, borné par ``deadline`` quand elle est fournie."""
    left = _left(deadline)
    if left is not None and left <= 0:
        raise SnapshotTimeout("snapshot budget exhausted before git %s" % args[0])
    try:
        res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                             env=env, input=input, timeout=left)
    except subprocess.TimeoutExpired:
        raise SnapshotTimeout("snapshot budget exhausted during git %s"
                              % args[0]) from None
    if res.returncode != 0:
        raise OffloadError("git %s: %s" % (args[0], res.stderr.strip()))
    return res.stdout.strip()


def snapshot(top: str, *, deadline: float | None = None) -> str:
    """Commit id of the exact working tree. The agent's index is copied to a
    temporary one (its stat cache keeps `git add -A` fast), never written."""
    git_dir = _git(top, "rev-parse", "--absolute-git-dir", deadline=deadline)
    with tempfile.TemporaryDirectory(prefix="ameesh-offload-") as tmp:
        index = os.path.join(tmp, "index")
        env = dict(os.environ, GIT_INDEX_FILE=index, **SNAP_ENV)
        try:
            with open(os.path.join(git_dir, "index"), "rb") as src, open(index, "wb") as dst:
                dst.write(src.read())
        except FileNotFoundError:
            pass
        # exactly the working tree: a skip-worktree entry (sparse checkout,
        # absent from disk) or an assume-unchanged one (contents not looked
        # at) of the copied index would otherwise travel as the index has it
        full = ("-c", "core.sparseCheckout=false", "-c", "index.sparse=false")
        entries = _git(top, *full, "ls-files", "-v", "-z", env=env,
                       deadline=deadline).split("\0")
        # one flag per call: update-index applies only the last of the two
        for flag, flagged in (
                ("--no-skip-worktree", [e[2:] for e in entries if e[:1] in ("S", "s")]),
                ("--no-assume-unchanged", [e[2:] for e in entries if e[:1].islower()])):
            if flagged:
                _git(top, *full, "update-index", flag, "-z", "--stdin", env=env,
                     input="\0".join(flagged) + "\0", deadline=deadline)
        _git(top, *full, "add", "-A", env=env, deadline=deadline)
        tree = _git(top, *full, "write-tree", env=env, deadline=deadline)
    # no parent: the history (a secret deleted since, or now ignored) never
    # travels; fixed date: the same tree always gives the same snapshot
    env = dict(os.environ, GIT_AUTHOR_DATE="@0 +0000", GIT_COMMITTER_DATE="@0 +0000",
               **SNAP_ENV)
    return _git(top, "commit-tree", tree, "-m", "ameesh offload snapshot", env=env,
                deadline=deadline)


def snapshot_with(top: str, commit: str, files: dict[str, str], *,
                  deadline: float | None = None) -> str:
    """Commit id de l'arbre de `commit` plus `files` (chemin dépôt -> contenu).

    Même identité que `snapshot()` : aucun parent, mêmes auteur et dates figés,
    donc le même commit pour le même contenu. Là où `snapshot()` photographie
    l'arbre de travail, celle-ci **construit** l'arbre voulu : un appelant qui
    doit garantir ce qui part sur la VM (prévalidation du gel, #1770) calcule
    ici « SHA candidat + ses propres fichiers » puis le passe à
    `run --snapshot`. Rien de l'état local ne peut s'y glisser — ni fichier non
    suivi, ni flag `assume-unchanged`/`skip-worktree` que `git status` masque.
    Avec ``deadline``, chaque git local est borné par le temps qui reste (#2665).
    """
    with tempfile.TemporaryDirectory(prefix="ameesh-offload-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"), **SNAP_ENV,
                   **NO_REPLACE_ENV)
        _git(top, "read-tree", commit, env=env, deadline=deadline)
        for rel, content in files.items():
            blob = _git(top, "hash-object", "-w", "--stdin", env=env, input=content,
                        deadline=deadline)
            _git(top, "update-index", "--add", "--cacheinfo",
                 "100644,%s,%s" % (blob, rel), env=env, deadline=deadline)
        tree = _git(top, "write-tree", env=env, deadline=deadline)
    env = dict(os.environ, GIT_AUTHOR_DATE="@0 +0000", GIT_COMMITTER_DATE="@0 +0000",
               **SNAP_ENV)
    return _git(top, "commit-tree", tree, "-m", "ameesh offload snapshot", env=env,
                deadline=deadline)


def known_locally(top: str, shas: list[str], *,
                  deadline: float | None = None) -> list[str]:
    """The commits of `shas` this repository has (earlier snapshots stay as
    loose objects until git prunes them)."""
    if not shas:
        return []
    left = _left(deadline)
    if left is not None and left <= 0:
        raise ClientTimeout("client wait budget exhausted before the snapshot pack")
    try:
        res = subprocess.run(["git", "-C", top, "cat-file",
                              "--batch-check=%(objectname) %(objecttype)"],
                             input="\n".join(shas) + "\n", capture_output=True,
                             text=True, timeout=left)
    except subprocess.TimeoutExpired:
        raise ClientTimeout("client wait budget exhausted during the snapshot pack") \
            from None
    return [line.split()[0] for line in res.stdout.splitlines()
            if line.endswith(" commit")]


def repo_name(top: str) -> str:
    """The mirror's name on the VM: `owner-repo` of origin, else the folder."""
    url = subprocess.run(["git", "-C", top, "remote", "get-url", "origin"],
                         capture_output=True, text=True).stdout.strip()
    match = re.search(r"([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    name = "%s-%s" % match.groups() if match else os.path.basename(top)
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).lstrip(".-")[:100] or "repo"


class Remote:
    def __init__(self, host: str):
        self.host = host
        self.ssh = shlex.split(os.environ.get("AMEESH_OFFLOAD_SSH") or "ssh")

    def argv(self, *words: str) -> list[str]:
        return [*self.ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=30", self.host, shlex.join(words)]

    def call(self, *words: str, input: bytes | None = None, stdin=None,
             capture: bool = True, timeout: float = CALL_TIMEOUT_S
             ) -> subprocess.CompletedProcess:
        """One bounded ssh call: OffloadError when it outlasts `timeout`."""
        try:
            return subprocess.run(self.argv(*words), input=input, stdin=stdin,
                                  capture_output=capture, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise OffloadError("%s: `%s` got no answer within %ds"
                               % (self.host, words[0], int(timeout))) from None

    def cancel(self, job: str, *, timeout: float = CALL_TIMEOUT_S) -> bool:
        """Asks the VM to cancel `job` once, bounded; never raises.

        True when the VM acknowledged the cancel (exit 0). The caller decides
        whether to retry: [`_cancel_bounded`] does, [`run_remote`]'s own
        deadline path keeps its single bounded ask."""
        try:
            res = self.call("cancel", job, timeout=timeout)
        except OffloadError as exc:
            _note(str(exc))
            return False
        if res.returncode != 0:
            detail = (res.stderr or b"").decode(errors="replace").strip()
            _note("%s: cancel of %s refused (exit %d)%s"
                  % (self.host, job, res.returncode,
                     (": " + _one_line(detail)) if detail else ""))
            return False
        return True


def push(remote: Remote, top: str, repo: str, snap: str, *,
         deadline: float | None = None) -> None:
    # the VM lists its recent snapshots: the pack leaves out what they hold
    try:
        res = remote.call("put", repo, "--have", input=b"",
                          timeout=_bounded(CALL_TIMEOUT_S, deadline))
    except ClientTimeout:
        raise
    except OffloadError as exc:
        if deadline is not None and (_left(deadline) or 0.0) <= 0:
            raise ClientTimeout("client wait budget exhausted during the "
                                "snapshot push") from exc
        raise
    if res.returncode != 0:
        raise OffloadError("VM unreachable or refused (put --have, exit %d): %s"
                           % (res.returncode, res.stderr.decode(errors="replace").strip()))
    present = res.stdout.decode().split()
    if snap in present:
        return
    bases = known_locally(top, present, deadline=deadline)
    revs = snap + "\n" + "".join("^%s\n" % sha for sha in bases)
    # --shallow: the bases share no history with the snapshot, so git must
    # treat every one of them as an edge to leave out the objects they hold
    pack = subprocess.Popen(["git", "-C", top, *NO_REPLACE, "pack-objects", "--revs", "--thin",
                             "--shallow", "--stdout", "-q", "--delta-base-offset"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    writer = threading.Thread(target=lambda: (pack.stdin.write(revs.encode()),
                                              pack.stdin.close()))
    writer.start()
    try:
        sent = remote.call("put", repo, snap, stdin=pack.stdout,
                           timeout=_bounded(PUT_TIMEOUT_S, deadline))
    except ClientTimeout:
        pack.kill()
        raise
    except OffloadError as exc:
        pack.kill()
        if deadline is not None and (_left(deadline) or 0.0) <= 0:
            raise ClientTimeout("client wait budget exhausted during the "
                                "snapshot upload") from exc
        raise
    pack.stdout.close()
    writer.join()
    if pack.wait() != 0:
        raise OffloadError("git pack-objects failed")
    if sent.returncode != 0:
        raise OffloadError("VM refused the snapshot (exit %d): %s"
                           % (sent.returncode, sent.stderr.decode(errors="replace").strip()))


class _LeaseBeat:
    """#8553 B (cx2): the client's side of the lender-enforced guest lease.

    One `renew` line on the run's stdin every [`GUEST_RENEW_S`] pushes back
    the guest shell's watchdog. The line carries nothing: the SSH session
    authenticates the client and the shell only counts renewals. A client
    that stops beating (suspended, frozen, killed) is caught by the shell,
    which stops the job before the mesh lease expires — a frozen client
    cannot cancel its own job, so this is the only side that can.
    """

    def __init__(self, proc: subprocess.Popen, interval: float = GUEST_RENEW_S):
        self.proc = proc
        self.interval = max(0.1, float(interval))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="guest-lease-beat")

    def start(self) -> "_LeaseBeat":
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.proc.stdin.write(b"renew\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                return
            if self._stop.wait(self.interval):
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass


def run_remote(remote: Remote, words: list[str], *,
               deadline: float | None = None,
               wait_budget: float = 0.0,
               guard=None,
               job_state: dict | None = None,
               lease_ttl: float = 0.0,
               ready_file: str = "",
               prepare_file: str = "",
               prepare_timeout: float = 0.0) -> tuple[int, dict | None, str | None]:
    """Runs `run …` on the VM: stdout passes through, stderr too except the
    protocol lines. Returns (ssh exit code, result object or None, job id
    or None).

    `deadline` is the client's monotonic budget, started before the snapshot
    push (slot, transport): at the deadline the job is cancelled on the VM,
    the session is closed, and a `timeout` result is returned when none
    arrived. `wait_budget` only labels that budget in the note.

    `guard` (#8553) is the guest lease ([`_GuestAdmission`]); `job_state`
    shares the parsed job id with it. When `guard.lost` turns true, the job is
    cancelled and reported as `guard-lost` — the caller never reruns it
    locally.

    `lease_ttl` (#8553 B of cx2) is the lender-side watchdog: the VM shell
    receives it in `words` and renews it from this session's stdin
    ([`_LeaseBeat`]). A lost guard before the session starts means no job at
    all: a lease that could not be kept must never start a run.

    #11540: with `ready_file`, the file is written when the guest announces
    `start` (slot held, setup done, command about to run). Before that `start`,
    the absolute `deadline` (snapshot push, transport, slot, setup) still
    bounds the wait; once `start` arrives, the client's `wait_budget` starts
    then, not during the slot/setup wait.

    #11555: with `prepare_file`, the file is written when the guest announces
    `prepare` (slot held, preparation starting: checkout, dependency cache,
    before hook). With `prepare_timeout`, that preparation phase gets its own
    wait budget, excluded from the series bound; `start` then starts the
    command's `wait_budget` as before.
    """
    if guard is not None and getattr(guard, "lost", False):
        return 0, {"outcome": "guard-lost", "job": None,
                   "reason": "guest lease lost before the job started (%s)"
                             % (getattr(guard, "lost_reason", "") or "unproven")}, None
    # the command's stderr shares the stream: only lines tagged with the
    # session's nonce are protocol, a look-alike printed by the command is
    # relayed as output and never taken for a result. The VM shell draws the
    # nonce and announces it first (`N session`), before any job starts; no
    # announce, no protocol at all (no result: never a local rerun). The
    # result carries an HMAC keyed by the nonce: a result line that fails it
    # is no result either
    proc = subprocess.Popen(remote.argv(*words),
                            stdin=subprocess.PIPE if lease_ttl else subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    if guard is not None:
        # from here a guest job may exist even if its id never reaches us: the
        # lease is only handed back on a result proving the end (#8553 B de
        # cx2, #49546)
        guard.state["session_started"] = True
    beat = _LeaseBeat(proc).start() if lease_ttl else None
    state: dict = {"job": None, "result": None, "timed_out": False}

    def relay() -> None:
        tag = nonce = None
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode(errors="replace")
            if tag is None:
                tag = ""
                head, _, kind = line[len(PREFIX):].rstrip("\n").partition(" ")
                if line.startswith(PREFIX) and NONCE_RE.match(head) and kind == "session":
                    tag, nonce = "%s%s " % (PREFIX, head), head
                    continue
            if not tag or not line.startswith(tag):
                sys.stderr.write(line)
                sys.stderr.flush()
                continue
            kind, _, rest = line[len(tag):].rstrip("\n").partition(" ")
            if kind == "job":
                state["job"] = rest
                if job_state is not None:
                    job_state["job"] = rest
                if guard is not None:
                    # the admission must know the job it has to stop, even
                    # when its state is not the caller's `job_state`
                    guard.state["job"] = rest
            elif kind == "result":
                try:
                    result = json.loads(rest)
                except ValueError:
                    result = None
                if (isinstance(result, dict) and isinstance(result.get("mac"), str)
                        and hmac.compare_digest(result["mac"], result_mac(nonce, result))):
                    state["result"] = result
                    if guard is not None:
                        # the only proof that the guest job ended (#49546)
                        guard.state["result_seen"] = True
                else:
                    _note("result line without a valid MAC, ignored")
            elif kind == "prepare":
                state["prepared_at"] = time.monotonic()
                if prepare_file:
                    try:
                        with open(prepare_file, "w", encoding="utf-8") as handle:
                            handle.write("prepare\n")
                    except OSError:
                        pass
                if deadline is not None and prepare_timeout:
                    state["deadline"] = (time.monotonic()
                                         + max(1.0, float(prepare_timeout)))
                    state["budget_label"] = prepare_timeout
            elif kind == "start":
                state["started_at"] = time.monotonic()
                payload = {}
                try:
                    payload = json.loads(rest) if rest else {}
                except ValueError:
                    payload = {}
                if isinstance(payload, dict):
                    prepare_s = payload.get("prepare_s")
                    setup_s = payload.get("setup_s")
                    if (isinstance(prepare_s, (int, float))
                            and not isinstance(prepare_s, bool)):
                        state["prepare_s"] = float(prepare_s)
                        state["setup_s"] = float(setup_s) \
                            if isinstance(setup_s, (int, float)) \
                            and not isinstance(setup_s, bool) else 0.0
                        _note("preparation on %s: %.1f s (dependency cache "
                              "%.1f s), excluded from the series bound"
                              % (remote.host, state["prepare_s"],
                                 state["setup_s"]))
                if ready_file:
                    try:
                        with open(ready_file, "w", encoding="utf-8") as handle:
                            handle.write("start\n")
                    except OSError:
                        pass
                # #11555 (relecture): only a caller that excluded the slot or
                # the preparation from its bound restarts it at `start`;
                # without them `--wait-timeout` bounds the whole wait (#2665)
                if deadline is not None and (ready_file or prepare_timeout):
                    state["deadline"] = (time.monotonic()
                                         + max(1.0, float(wait_budget or 1.0)))
                    state["budget_label"] = wait_budget
            elif kind == "waiting":
                _note("all slots of %s are busy, waiting…" % remote.host)
            elif kind == "setup":
                _note("building the dependency cache on %s (%s)" % (remote.host, rest))
            elif kind in ("refused", "error"):
                _note("%s: %s" % (kind, rest))

    reader = threading.Thread(target=relay, daemon=True)
    reader.start()

    def finish(grace: float) -> int:
        try:
            return proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()

    def await_result(grace: float) -> None:
        # #11527: an acknowledged cancel makes the shell stop the job and
        # emit its result on this session; closing it at once lost that
        # proof and kept the lease until it expired (h-20261230-08). Bounded.
        end = time.monotonic() + grace
        while state["result"] is None and time.monotonic() < end:
            try:
                proc.wait(timeout=min(0.2, max(0.0, end - time.monotonic())))
                reader.join(timeout=max(0.0, end - time.monotonic()))
                return
            except subprocess.TimeoutExpired:
                pass

    def wait() -> int:
        # the result says how the job ended: a session that lingers after it
        # (a helper holding the stream, a stuck sshd) is closed, bounded
        while True:
            try:
                return proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            if state["result"] is not None:
                try:
                    return proc.wait(timeout=RESULT_GRACE_S)
                except subprocess.TimeoutExpired:
                    _note("the session to %s did not end after the result: closed"
                          % remote.host)
                    return finish(0)
            if guard is not None and getattr(guard, "lost", False):
                state["guard_lost"] = True
                _note("guest lease lost (%s): cancelling job %s"
                      % (getattr(guard, "lost_reason", "") or "unproven",
                         state["job"] or "?"))
                # #8553 B de cx2 (#49547): the lender's watchdog counts from
                # the last beat; stop it before the bounded cancel attempts,
                # so it fires (GUEST_WATCHDOG_S) well inside the lease TTL
                # even when the VM refuses every cancel.
                if beat is not None:
                    beat.stop()
                # the guard cancels, bounded and retried; a concurrent
                # caller waits for the same outcome, and the lease is only
                # handed back on a result proving the end (#8553 B de cx2)
                guard.cancel_job()
                proc.send_signal(signal.SIGTERM)
                return finish(RESULT_GRACE_S)
            effective_deadline = state.get("deadline", deadline)
            if effective_deadline is not None and time.monotonic() >= effective_deadline:
                state["timed_out"] = True
                # #8553 B de cx2 (#49547): the watchdog counts from the last
                # beat, stopped here before the bounded cancel, so it fires
                # inside the kept lease's TTL.
                if beat is not None:
                    beat.stop()
                if state["job"]:
                    budget_label = state.get("budget_label", wait_budget)
                    _note("no result within %ds: cancelling job %s"
                          % (int(budget_label), state["job"]))
                    # le nettoyage garde son propre budget, sous le nôtre
                    cleanup_timeout = min(CALL_TIMEOUT_S,
                                          max(1.0, budget_label))
                    if guard is not None:
                        acknowledged = guard.cancel_job(timeout=cleanup_timeout)
                    else:
                        acknowledged = remote.cancel(state["job"],
                                                     timeout=cleanup_timeout)
                    if acknowledged:
                        await_result(RESULT_GRACE_S)
                proc.send_signal(signal.SIGTERM)
                return finish(RESULT_GRACE_S)

    try:
        rc = wait()
    except KeyboardInterrupt:
        if beat is not None:
            # #8553 B de cx2 (#49547): same watchdog countdown
            beat.stop()
        if state["job"]:
            _note("cancelling job %s" % state["job"])
            if guard is not None:
                guard.cancel_job()
            else:
                remote.cancel(state["job"])
        proc.send_signal(signal.SIGTERM)
        rc = finish(RESULT_GRACE_S)
        reader.join(timeout=5)
        return rc, state["result"] or {"outcome": "cancelled", "job": state["job"]}, state["job"]
    finally:
        # #8553: the watchdog lines stop with the session; closing stdin here
        # is only cleanup (the shell ignores EOF and keeps its own deadline).
        if beat is not None:
            beat.stop()
    reader.join(timeout=5)
    result = state["result"]
    if state["timed_out"]:
        # a result that arrives after our own wait deadline is the guest's
        # reaction to the cancel we just sent: the client's bound expired, so
        # it is a timeout, not a green run that outlived its budget.
        result = {"outcome": "timeout", "job": state["job"],
                  "reason": "no result within %ds; job cancelled"
                            % int(state.get("budget_label", wait_budget))}
    lost = state.get("guard_lost") or (
        guard is not None and getattr(guard, "lost", False)
        and (result or {}).get("outcome") != "done")
    if lost:
        # the lease was lost: the job has been cancelled, whatever the shell
        # answers afterwards; a guest job never outlives its lease. A job
        # whose result arrived first did finish: its result stands.
        result = {"outcome": "guard-lost", "job": state["job"],
                  "reason": "guest lease lost (%s); job cancelled"
                            % (getattr(guard, "lost_reason", "") or "unproven")}
    return rc, result, state["job"]


def run_local(argv: list[str]) -> int:
    try:
        return subprocess.call(argv)
    except FileNotFoundError:
        _note("command not found: %s" % argv[0])
        return 127
    except KeyboardInterrupt:
        return 130


def cmd_run(opts: dict, argv: list[str]) -> int:
    fallback = opts["fallback"] == "local"
    host = opts["host"]

    def fall_back(why: str, code: int = EX_TEMPFAIL) -> int:
        if not fallback:
            _note("%s; no fallback (--fallback none)" % why)
            return code
        _note("%s; running on this machine" % why)
        return run_local(argv)

    if not host:
        return fall_back("no AMEESH_OFFLOAD_HOST")
    # #8553: the guest job is a run of the lending host; never start one while
    # that host is returning, draining or otherwise closed. This early read
    # spares the snapshot; an unreadable lifecycle refuses the host too.
    refusal = _lifecycle_refusal(host)
    if refusal.startswith(LIFECYCLE_UNREADABLE):
        # A failed read proves nothing: refuse the host and run here, with the
        # cause, rather than let the guest gate decide on an unproven host.
        return fall_back("refused on %s: host %s (%s)"
                         % (host, LIFECYCLE_UNPROVEN,
                            refusal[len(LIFECYCLE_UNREADABLE):]))
    if refusal:
        return fall_back("refused on %s: host %s" % (host, refusal))
    deadline = (time.monotonic() + opts["wait_timeout"]
                if opts["wait_timeout"] > 0 else None)
    try:
        top = _git(os.getcwd(), "rev-parse", "--show-toplevel", deadline=deadline)
        rel = os.path.relpath(os.getcwd(), top)
        repo = opts["repo"] or repo_name(top)
        if opts.get("snapshot"):
            # contenu figé par l'appelant : il doit exister ici, et c'est lui
            # qui part — pas une photographie de l'arbre de travail
            snap = opts["snapshot"]
            _git(top, "cat-file", "-e", "%s^{commit}" % snap, deadline=deadline)
        else:
            snap = snapshot(top, deadline=deadline)
        remote = Remote(host)
        push(remote, top, repo, snap, deadline=deadline)
    except (ClientTimeout, SnapshotTimeout) as exc:
        _note("%s; no local rerun" % exc)
        return 124
    except OffloadError as exc:
        return fall_back(str(exc))
    words = ["run", repo, snap, "--profile", opts["profile"], "--cwd", rel]
    if opts["timeout"]:
        words += ["--timeout", str(opts["timeout"])]
    for item in opts["env"]:
        words += ["--env", item]
    # #8553 B (cx2): the lender stops the job itself when the client stops
    # renewing this watchdog (a suspended client cannot cancel). It is shorter
    # than the mesh lease below, so the drain only finds a dead job.
    words += ["--lease-ttl", str(int(GUEST_WATCHDOG_S))]
    # #8553: the first read above is only an early refusal. The deciding one
    # is the guest admission: a pending drain or a closed row refuses, else a
    # lease is recorded and renewed through the job; a drain proceeds only
    # without a live lease. The lease is handed back before any local
    # fallback runs.
    job_state: dict = {}
    admission = _GuestAdmission(host, remote=remote, state=job_state)
    cancelled = False
    with admission as refusal:
        if refusal:
            refused = refusal
            rc, result, job = 0, None, None
        else:
            refused = ""
            rc, result, job = run_remote(remote, words + ["--"] + argv,
                                         deadline=deadline,
                                         wait_budget=opts["wait_timeout"],
                                         guard=admission, job_state=job_state,
                                         lease_ttl=GUEST_WATCHDOG_S,
                                         ready_file=opts.get("ready_file", ""),
                                         prepare_file=opts.get("prepare_file", ""),
                                         prepare_timeout=opts.get(
                                             "prepare_timeout", 0))
            if result is None and job:
                # no result line: the connection broke (ssh 255) or the shell
                # is not ours. Ask through the admission, before it hands the
                # lease back (#8553 B de cx2): an unacknowledged stop keeps
                # the lease until it expires, never a drain over a possibly
                # live job.
                cancelled = admission.cancel_job()
    if refused:
        if refused.startswith(LIFECYCLE_UNREADABLE):
            return fall_back("refused on %s: host %s (%s)"
                             % (host, LIFECYCLE_UNPROVEN,
                                refused[len(LIFECYCLE_UNREADABLE):]))
        return fall_back("refused on %s: host %s" % (host, refused))
    if result is None:
        # no result line: the suite may still run there, never rerun it here
        # as well (two heavy suites at once); the VM side cancels a job whose
        # session is gone, and the admission asked it too, bounded, retried
        # and acknowledged before the lease was handed back (#8553 N).
        _note("lost the connection to %s (ssh exit %d)%s; not rerun on this machine"
              % (host, rc,
                 ", job %s cancelled" % job if cancelled
                 else (", job %s not acknowledged" % job if job else "")))
        return EX_TEMPFAIL
    outcome = result.get("outcome")
    if outcome == "guard-lost":
        # the job was cancelled because its lease could not be kept (forced
        # drain, host closed, renewal unproven): never rerun it locally as
        # well. The note is a gate stop for prevalidation (`gate-preempted`).
        _note("stopped on %s: host lease lost (%s); not rerun on this machine"
              % (host, result.get("reason") or outcome))
        return EX_TEMPFAIL
    if outcome == "done":
        # from the result (authenticated), not from ssh: a session closed
        # after the result has no exit code of its own
        code = result.get("exit")
        if isinstance(code, int):
            return code if 0 <= code < 256 else 128 + (-code)
        return rc
    reason = result.get("reason") or outcome
    if outcome in ("refused", "stopped"):
        return fall_back("%s on %s: %s" % (outcome, host, reason))
    _note("job %s %s on %s: %s" % (result.get("job"), outcome, host, reason))
    # fixed codes: ssh's own (255 when it is interrupted) says nothing here
    return {"timeout": 124, "cancelled": 130}.get(outcome, rc or 70)


def cmd_status(host: str, args: list[str]) -> int:
    try:
        return Remote(host).call("status", *args, capture=False).returncode
    except OffloadError as exc:
        _note(str(exc))
        return EX_TEMPFAIL


def cmd_cancel(host: str, args: list[str]) -> int:
    if len(args) != 1:
        print(__doc__)
        return 2
    try:
        return Remote(host).call("cancel", args[0], capture=False).returncode
    except OffloadError as exc:
        _note(str(exc))
        return EX_TEMPFAIL


def parse(args: list[str]) -> tuple[dict, list[str]]:
    opts = {"host": os.environ.get("AMEESH_OFFLOAD_HOST", ""), "profile": "default",
            "repo": "", "timeout": 0, "wait_timeout": 0, "env": [],
            "fallback": "local", "snapshot": "", "ready_file": "",
            "prepare_file": "", "prepare_timeout": 0}
    rest: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return opts, rest + args[i + 1:]
        key = arg[2:] if arg.startswith("--") else None
        if key in ("host", "profile", "repo", "timeout", "wait-timeout", "env",
                   "fallback", "snapshot", "ready-file", "prepare-file",
                   "prepare-timeout"):
            if i + 1 >= len(args):
                raise ValueError("%s needs a value" % arg)
            val = args[i + 1]
            if key == "env":
                opts["env"].append(val)
            elif key == "timeout":
                opts["timeout"] = int(val)
            elif key == "wait-timeout":
                opts["wait_timeout"] = max(0, int(val))
            elif key == "fallback" and val not in ("local", "none"):
                raise ValueError("--fallback local|none")
            elif key == "ready-file":
                opts["ready_file"] = val
            elif key == "prepare-file":
                opts["prepare_file"] = val
            elif key == "prepare-timeout":
                opts["prepare_timeout"] = max(0, int(val))
            else:
                opts[key] = val
            i += 2
            continue
        rest.append(arg)
        i += 1
    return opts, rest


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    verb, args = argv[0], argv[1:]
    if verb == "run" and "--" not in args:
        print("ameesh offload run: put `--` before the command", file=sys.stderr)
        return 2
    head = args[:args.index("--")] if "--" in args else args
    if "-h" in head or "--help" in head:
        print(__doc__)
        return 0
    try:
        opts, rest = parse(args)
    except ValueError as exc:
        print("ameesh offload: %s" % exc, file=sys.stderr)
        return 2
    if verb == "run":
        if not rest:
            print("ameesh offload run: no command after `--`", file=sys.stderr)
            return 2
        return cmd_run(opts, rest)
    if verb in ("status", "cancel"):
        if not opts["host"]:
            print("ameesh offload: no host (--host or AMEESH_OFFLOAD_HOST)", file=sys.stderr)
            return 2
        return (cmd_status if verb == "status" else cmd_cancel)(opts["host"], rest)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
