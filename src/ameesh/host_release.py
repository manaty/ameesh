# SPDX-License-Identifier: AGPL-3.0-only
"""#4148 (B of #3167): strict busy/draining/idle-drained transitions of a host.

The driver is read-only here: every effect on the machine belongs to an
external adapter declared by `lifecycle_hook` (host card or configuration).
ameesh calls `<command> <state> <host>` and waits for its exit code; it holds
no cluster or cloud credential.

* release: a burst host proven idle for `idle_after_s` is drained through the
  existing L232e request (claims closed first), the `draining` hook is
  acknowledged, then no turn/lease remains and `idle-drained` may be emitted.
  The adapter then releases the resource (evictable pod, stopped VM);
* return: the `busy` hook must answer before any claim reopens. After a host
  that was actually released, a *new* reading must also exist (the VM booted);
  a host that was only draining accepts a fresh post-withdrawal reading;
  #8419: an automatic withdrawal also comes back for the first unassigned lot
  the debit calls startable, when only stopped hosts hold a free agent for it
  (one host per project, no idle capacity already open elsewhere);
* runs: they come from the host measure of part A (#4147, §2.1), never from
  the hook (`busy`, `draining`, `idle-drained` only, owner decision §3.3).
  A host declares them through `runs_interface` (Host card or the
  `runs_interfaces` configuration, #5905): `none` makes zero a known count;
  `guest` (#7687) counts the live offloaded jobs of a lending host, and only
  a fresh reading with a readable count proves zero. A lending host that
  declares no interface, an undeclared host, a stale or unreadable count
  keeps a placeholder source that is unknown, never zero, and forbids both
  the automatic drain and the idle-drained proof; the scanner reports it
  (`host_release_no_runs`);
* failures keep the previous acknowledged state and the closed claims, and
  raise `host_release_failed` / `host_release_overdue`.
* #5932: an adapter that accepts the transition asynchronously (the VM queue
  hook exits `ADAPTER_WAIT_CODE`) is waiting, not failing. The scanner records
  `hook_wait_*`, keeps the previous acknowledged state and the closed claims,
  and raises `host_release_adapter_stalled` only when the queued worker stops
  ticking, keeps a durable poweroff intent too long, or leaves an obsolete
  intent; #6074: also at once for a halt past its deadline, an archive the
  provider does not allow, a `locked` VM or a `stopped in place` VM without
  a halt intent of the wave.
* #8459: a replica's failed standby exit (`mode-veille.sh sortir`) leaves the
  hub's synchronous list empty; the VM adapter keeps the debt on the control
  and replays it, and this pass raises `host_release_standby_exit_failed`
  until the list is restored.

The scanner is serialised per host (`host_release_locks`): the many runners of
a host do not each call the adapter. The expensive idle projection is spaced
by `host_release_interval`; transitions and the automatic return are checked
at every pass.
"""
from __future__ import annotations

import functools
import os
import shlex
import subprocess
import sys
import time

from . import host_lifecycle, host_idle, projects as projects_mod, resources, storage
from . import host_holds, host_return_wake
from . import work_lifecycle as lifecycle

#: the only states the owner decided the hook receives (§3.3)
STATES = ("busy", "draining", "idle-drained")
#: #9984: a burst host the VM adapter actually stopped is off, like the
#: workstation; a staging proof may report it with this exact prefix. Only the
#: predicate below emits it, and every consumer checks the prefix.
STAGING_OFF_MARKER = "burst idle-drained"
#: #5932: exit code of an adapter that QUEUED the transition asynchronously.
#: It is neither an acknowledgement (exit 0) nor a failure: the worker owns
#: the completion, claims stay closed and the scanner records a wait.
ADAPTER_WAIT_CODE = 75
# #6074: VM adapter request markers (`ameesh.vm_adapter`). The first ones age
# against the stall bound (an archive still `stopping` refreshes its row); the
# halt phase has its own enrolled deadline; the last ones alert at once.
ADAPTER_AGING = ("poweroff intent", "archive intent", "poweroff sent")
ADAPTER_HALTING = ("halt intent", "halt sent", "halt deadline passed",
                   "archive intent", "archive refused")
ADAPTER_IMMEDIATE = {"halt deadline passed": "halt_deadline",
                     "archive refused": "archive_refused"}
# #8126: the adapter's canon refusals alert at once too, but keep their cause
# apart: an absent `canons` key is a configuration to write (the GitHub watch
# reads the same file), an unreadable canon is one to synchronize. They stay
# out of ADAPTER_IMMEDIATE, which #6074 keeps within the halt phases.
ADAPTER_CANON = {"canon unavailable": "canon_unavailable",
                 "no canon configured": "canon_not_configured"}
# #6080: a return blocked in standby (poweron not allowed) ages against the
# stall bound from its first refusal.
ADAPTER_POWERON_REFUSED = "poweron refused"
#: #8031: beyond this silence the measured CI queue proves nothing. Same bound
#: as `exploitation.CI_GUARD_FRESH_S` (an interrupted reading no longer founds
#: an alert): the wake does not act on it, and the stop is refused.
CI_WAKE_FRESH_S = 1800.0
#: bounded text kept from a hook
DETAIL_MAX = 400
#: a run count is usable only when A published a real source
RUNS_UNKNOWN_SOURCES = ("", host_idle.RUNS_UNDECLARED, "inconnue")
#: #10018: hosts drained in the same short window belong to the same release
#: wave. Their stalled-adapter alerts are merged into one alert per wave (and
#: therefore one mail per recipient listing the hosts), instead of one mail per
#: host: on 08/12 three hosts and three pilots produced nine wakes in 4 s.
WAVE_WINDOW_S = 60.0


def _bounded(text, limit=DETAIL_MAX):
    return " ".join(str(text or "").split())[:limit]


def _wave_of(control, since, now):
    """#10018/#10126: the drain instant that starts a host's release wave.

    The drain request starts the wave. Hosts drained by the same release are
    gathered by proximity in `_merge_wave_alerts`; the wave's identity is the
    first drain of the group. A legacy control without `requested_ts` falls
    back to the alert's own start.
    """
    stamp = resources.finite_float((control or {}).get("requested_ts"))
    if stamp is None:
        stamp = resources.finite_float(since)
    if stamp is None:
        stamp = now
    return float(stamp)


def _wave_groups(items, anchors=()):
    """#10126: group `(wave, alert)` by drain proximity, not a fixed bucket.

    A fixed `stamp // WAVE_WINDOW_S` bucket cuts one release wave in two when
    the drains straddle a minute boundary (08/12: three hosts 4 s apart, two
    alerts, two mails per recipient). Sorting the drains and opening a new wave
    only when the gap exceeds the window keeps that wave whole.

    `anchors` are the durable drain instants of every host control, not only
    the hosts still alerting: a host that recovers keeps its `requested_ts`, so
    the wave identity (its first drain) survives that host leaving the group
    and the remaining hosts keep the same mail episode (#10126 B).
    """
    stamps = sorted({float(stamp) for stamp, _row in items}
                    | {float(anchor) for anchor in anchors})
    group_of: dict[float, float] = {}
    previous = None
    first = None
    for stamp in stamps:
        if previous is None or stamp - previous > WAVE_WINDOW_S:
            first = stamp
        group_of[stamp] = first
        previous = stamp
    groups: dict[float, list[dict]] = {}
    order: list[float] = []
    for wave, alert in sorted(items, key=lambda item: (
            float(item[0]), str((item[1] or {}).get("host") or ""))):
        key = group_of[float(wave)]
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(alert)
    return [(key, groups[key]) for key in order]


def _merge_wave_alerts(items, anchors=()):
    """#10018: one `host_release_adapter_stalled` alert per release wave.

    `items` is `[(wave, alert)]`; `anchors` are the durable drain instants of
    every host control (see `_wave_groups`). A wave of one host keeps its alert
    as is; a larger one becomes one alert listing every host, its state and its
    reason. Both carry the wave identity of the group (its first drain, even
    when that host has already recovered), so `ameesh alerts` and `--follow`
    still name each host while the mail stays single per recipient.
    """
    from .exploitation import _alert
    out = []
    for wave, alerts in _wave_groups(items, anchors):
        if len(alerts) == 1:
            alerts[0]["wave"] = wave
            out.append(alerts[0])
            continue
        ordered = sorted(alerts, key=lambda row: str(row.get("host") or ""))
        hosts = list(dict.fromkeys(
            str(row.get("host")) for row in ordered if row.get("host")))
        starts = [float(row["since"]) for row in ordered
                  if row.get("since") is not None]
        since = min(starts) if starts else None
        detail = (
            "%d hosts have a VM adapter request stalled in the same release "
            "wave (%s). Claims stay closed and each host keeps its acknowledged "
            "state; do not clear the hook while a VM may be stopped.\n%s"
            % (len(hosts), ", ".join(hosts),
               "\n".join("- %s" % (row.get("detail") or "") for row in ordered)))
        causes = [{"host": row.get("host"), "state": row.get("state"),
                   "generation": row.get("generation"),
                   "release_epoch": row.get("release_epoch"),
                   "reason": row.get("reason"),
                   "since": (round(float(row["since"]))
                             if row.get("since") is not None else None)}
                  for row in ordered]
        out.append(_alert(
            "host_release_adapter_stalled", None, since,
            max(float(row.get("value") or 0.0) for row in ordered),
            max(float(row.get("threshold") or 0.0) for row in ordered),
            detail, host=None, hosts=hosts, wave=wave, grouped=True,
            reason="wave", causes=causes,
            orchestrators=list(ordered[0].get("orchestrators") or ())))
    return out


def _canon_read(cfg):
    """(canons, unknown): `unknown` is a configured canon that did not load.

    An empty canons list may mean "no canon" (no card can declare a hook) or
    "the canon is unreadable" (its Host card may hold the only hook). The two
    must not lead to the same decision: the second never reopens a claim.
    A duplicate canon id is skipped by `load_configured` and is NOT a failure;
    a `CanonError`, an unexpected read error or `canon.readable=False` is.
    """
    from . import canon as canon_mod
    try:
        entries = canon_mod.configured(cfg)
    except Exception:
        return [], True
    if not entries:
        return [], False
    try:
        canons = canon_mod.load_configured(cfg)
    except Exception:
        return [], True
    if len(canons) == len(entries) and all(
            getattr(canon, "readable", True) is not False for canon in canons):
        return canons, False
    # Count the real failures entry by entry: the fast path skips a duplicate
    # id too, which is not an unreadable canon.
    out, unknown = [], False
    for index, entry in enumerate(entries):
        try:
            canon = (canon_mod.from_config(cfg) if index == 0
                     else canon_mod.from_config(cfg, entry=entry))
        except canon_mod.CanonError:
            unknown = True
            continue
        except Exception:
            unknown = True
            continue
        if getattr(canon, "readable", True) is False:
            unknown = True
        if any(getattr(c, "id", None) == getattr(canon, "id", None) for c in out):
            continue
        out.append(canon)
    return out, unknown


#: #10374: freshness of the provider observation that carries a stop of an
#: earlier release epoch (the worker observes a draining host every tick).
STAGING_OFF_OBSERVATION_FRESH_S = 900.0


def staging_off_reason(cfg, db, host, *, canons=None,
                       include_pending: bool = False) -> str | None:
    """#9984: why a burst host is off for staging, or None (still required).

    A burst host drained and actually stopped by the VM adapter emits no
    reading and refuses ssh: it is a powered-off workstation, not a missing
    agent VM. The proof is the settled stop request of the current generation
    and release epoch (`idle-drained` `done`, #5932), read on a host the canon
    classes `burst`, with claims closed, a `draining` lifecycle, no wake
    requested and no power-on committed (`poweron_at` unset, #51971): a `lost`
    host, a committed wake or any unreadable evidence is doubt and keeps the
    host required. #10374: a draining request that opens a new release
    epoch on a host already stopped keeps the settled stop of an earlier
    epoch of the same generation as proof, only while the fresh provider
    observation reads `stopped` continuously since that stop. #10661: the
    staging CLI also accepts a `pending` stop request of the current
    generation/epoch (`include_pending=True`): the sequence defers the host
    ("updated on its return, never below") instead of keeping it required
    while the adapter is about to stop it. Alerts and reports keep the default
    (`done` only) so a pending request stays doubtful evidence there. The
    returned reason starts with the exact `STAGING_OFF_MARKER` prefix, the
    only value consumers trust."""
    try:
        if canons is None:
            canons, unknown = _canon_read(cfg)
            if unknown:
                return None
        classes, _costs = host_idle.capacities(canons, [host])
        if classes.get(host) != "burst":
            return None
        control = storage.of(db).host_lifecycle.get(host)
        if not control or str(control.get("mode") or "") != "draining":
            return None
        if control.get("release_state") != "idle-drained":
            return None
        if control.get("claims_open"):
            return None
        # A wake already requested keeps the host required: the stop request
        # may still read `done` while the VM starts again.
        if control.get("return_requested_ts") is not None:
            return None
        generation = control.get("generation")
        epoch = control.get("release_epoch")
        from .storage.postgres.vm_adapter import Queue
        queue = Queue(db)
        # A power-on intent already committed keeps the host required: the
        # stop request may still read `done` while the VM boots. The adapter
        # commits `poweron_at` with the intent, before its provider command
        # (#51971), and clears it once the host answers.
        if queue.powering(host):
            return None
        status = queue.status(host, generation, epoch, "idle-drained")
        if status == "done":
            return ("%s: stop request done (generation %s, release epoch %s), "
                    "claims closed" % (STAGING_OFF_MARKER, generation, epoch))
        if include_pending and status == "pending":
            return ("%s: stop request pending (generation %s, release epoch %s), "
                    "claims closed" % (STAGING_OFF_MARKER, generation, epoch))
        # #10374: a draining request of a new epoch on a host already stopped
        # opens that epoch without a stop of its own; the settled stop of an
        # earlier epoch of the same generation still holds while the fresh
        # provider observation says stopped continuously since it.
        held = queue.stopped_since_done(
            host, generation, epoch, max_age_s=STAGING_OFF_OBSERVATION_FRESH_S)
        # Only an integer epoch before the current one is a proof; any other
        # value read is doubt.
        if (isinstance(held, bool) or not isinstance(held, int)
                or not isinstance(epoch, int) or held >= epoch):
            return None
        return ("%s: stop request done (generation %s, release epoch %s), "
                "provider stopped since, release epoch %s, claims closed"
                % (STAGING_OFF_MARKER, generation, held, epoch))
    except Exception:  # noqa: BLE001 - unreadable evidence is doubt, not proof
        return None


#: #8537 : prévalidation due — un gel vivant sans rapport sur sa tête, assez
#: récent pour la borne du canon, réveille l'hôte que le canon lui donne.
@functools.lru_cache(maxsize=256)
def _prevalidation_block_at(repo: str, commit: str, project: str):
    """Un canon relu à son commit exact -> ``("block", (hôtes, délai))`` ou
    ``("absent",)``.

    Une lecture impossible **lève** : `lru_cache` ne retient pas l'échec, donc
    une panne passagère (dépôt en cours de synchronisation) ne condamne pas
    l'hôte au doute jusqu'au prochain redémarrage. Aucun repli : un commit
    mobile ou un projet sans bloc ne devinent rien.
    """
    from . import mechanics

    document = mechanics.load(repo, commit, project)
    block = getattr(document, "prevalidation", None)
    if block is None:
        return ("absent",)
    return ("block", tuple(block.hosts or ()), int(block.timeout_seconds))


def prevalidation_block(canons, project):
    """#8537 : le bloc `prevalidation` effectif du projet, relu au canon.

    Le premier canon lisible qui porte un bloc pour ce projet le donne, comme
    `prevalidation_calls.parameters` ; le bloc du projet remplace le bloc
    global en entier (le lecteur l'applique). Rend
    ``{"state": "block", "hosts": (...), "timeout_seconds": n}``,
    ``{"state": "absent"}`` quand les canons se lisent et ne soumettent pas ce
    projet, ou ``{"state": "unknown", "reason": ...}`` au moindre doute (canon
    illisible, source sans commit exact) : un doute ne réveille pas et
    interdit l'arrêt.
    """
    project = str(project or "").strip()
    if not project:
        return {"state": "unknown", "reason": "projet du lot illisible"}
    errors: list[str] = []
    for canon in canons or ():
        for source in getattr(canon, "sources", ()) or ():
            if (getattr(source, "mode", "") != "git"
                    or not getattr(source, "repo", "")
                    or not getattr(source, "commit", "")):
                errors.append("%s: source de canon sans commit exact"
                              % (getattr(canon, "root", "") or "canon"))
                continue
            if getattr(source, "prefix", ""):
                errors.append("%s: canon sous un sous-répertoire"
                              % getattr(source, "repo", ""))
                continue
            try:
                found = _prevalidation_block_at(
                    str(source.repo), str(source.commit), project)
            except Exception as exc:  # noqa: BLE001 - un canon illisible ne prouve rien
                errors.append("%s@%s: %s: %s" % (
                    source.repo, str(source.commit)[:12],
                    type(exc).__name__, str(exc)[:200]))
                continue
            if found[0] == "block":
                return {"state": "block", "hosts": found[1],
                        "timeout_seconds": found[2]}
    if errors:
        return {"state": "unknown", "reason": "; ".join(errors[:4])}
    return {"state": "absent"}


def prevalidation_wake_evidence(cfg, db, host, *, now, canons=None,
                                limit: int = 100):
    """#8537 : une demande de prévalidation vivante attend-elle `host` ?

    La demande est matérialisée par l'appel du gel (`open_demand`, ligne
    `waiting-host`), qui la lève à sa sortie quelle que soit l'issue : sans
    appelant, pas de demande, donc pas de réveil. `due_demands` ne rend que
    les lignes `waiting-host` non expirées d'un lot encore en `qa`, sur sa
    tête encore gelée (`waiting_until`, l'échéance réelle de l'appelant,
    jamais une durée en dur) ; une demande interrompue expire à cette
    échéance. Reste à vérifier que `host` est bien l'hôte que le bloc
    `prevalidation` effectif du projet déclare.

    Lecture seule, jamais fatale : un stockage ou un canon illisible est
    ``unknown`` — pas de réveil, arrêt interdit (règle de #8031) ; un domaine
    absent est ``inert`` (l'exécuteur médié) ; rien de dû est ``idle`` ; une
    demande due est ``waiting``, la plus proche échéance nommée.
    """
    try:
        store = storage.of(db)
        domain = getattr(store, "prevalidation", None)
        if domain is None:
            return {"state": "inert"}
        rows = domain.due_demands(float(now), limit=int(limit))
        if not isinstance(rows, (list, tuple)):
            raise TypeError("unreadable demand list")
    except Exception as exc:  # noqa: BLE001 - le doute, jamais un crash
        return {"state": "unknown", "reason": "prevalidation queue unreadable (%s)"
                % type(exc).__name__}
    if not rows:
        return {"state": "idle"}
    if canons is None:
        canons, unknown = _canon_read(cfg)
        if unknown:
            return {"state": "unknown",
                    "reason": "prevalidation canon unreadable"}
    if not canons:
        return {"state": "unknown", "reason": "no canon configured"}
    blocks: dict[str, dict] = {}
    unknown = False
    due: list[dict] = []
    for row in rows or ():
        project = str(row.get("app") or "").strip()
        head = str(row.get("head_sha") or "").strip().lower()
        until = resources.finite_float(row.get("waiting_until"))
        if not project or not head or until is None:
            unknown = True
            continue
        if float(now) > until:
            #: demande périmée (l'appelant a rendu la main) : sans effet.
            continue
        block = blocks.get(project)
        if block is None:
            block = prevalidation_block(canons, project)
            blocks[project] = block
        if block.get("state") == "unknown":
            unknown = True
            continue
        if block.get("state") != "block":
            continue
        if host not in (block.get("hosts") or ()):
            continue
        due.append({"lot": int(row.get("work_item_id") or 0), "sha": head,
                    "project": project, "waiting_until": until})
    if due:
        oldest = min(due, key=lambda item: (item["waiting_until"], item["lot"]))
        return {"state": "waiting", "lot": oldest["lot"], "sha": oldest["sha"],
                "project": oldest["project"], "waiting_until": oldest["waiting_until"]}
    if unknown:
        return {"state": "unknown",
                "reason": "prevalidation due unreadable"}
    return {"state": "idle"}


def hook_for(cfg, canons, host, *, global_hook=True):
    """The adapter command of `host`, or None.

    Precedence: the per-host configuration, then the Host card, then the
    global configuration. Two different Host cards for one host are a
    configuration error: a hook is never chosen by canon order.
    `global_hook=False` (#8443) skips the global configuration."""
    per_host = getattr(cfg, "lifecycle_hooks", None) or {}
    if isinstance(per_host, dict):
        value = per_host.get(host)
        if isinstance(value, str) and value.strip():
            return value.strip()
    cards = []
    for canon in canons or ():
        for card in getattr(canon, "hosts", ()) or ():
            if getattr(card, "title", None) != host:
                continue
            value = getattr(getattr(card, "policy", None), "lifecycle_hook", None)
            if isinstance(value, str) and value.strip():
                cards.append(value.strip())
    cards = list(dict.fromkeys(cards))
    if len(cards) > 1:
        raise ValueError("host %s declares %d different lifecycle hooks" % (host, len(cards)))
    if cards:
        return cards[0]
    if not global_hook:
        return None
    value = getattr(cfg, "lifecycle_hook", "") or ""
    return value.strip() or None


def _argv(command):
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError("lifecycle hook is not a command line: %s" % _bounded(exc)) from None
    if not argv or any("\x00" in part for part in argv):
        raise ValueError("lifecycle hook is not a command line")
    # Use the scanner runtime, independent of PATH and installation layout.
    if argv[0] == "@ameesh-python":
        argv[0] = sys.executable
    return argv


def run_hook(cfg, command, state, host, *, generation=None, runner=None,
             timeout=None, clock=time.time):
    """Run one adapter verb. Never raises for the adapter's own failure."""
    timeout = float(getattr(cfg, "lifecycle_hook_timeout", 300.0)
                    if timeout is None else timeout)
    runner = runner or subprocess.run
    started = clock()
    result = {"state": state, "host": host, "generation": generation,
              "ok": False, "code": None, "stdout": "", "stderr": "",
              "duration_s": 0.0, "command": ""}
    try:
        argv = _argv(command)
        result["command"] = os.path.basename(argv[0])
        env = dict(os.environ)
        env.update({
            "AMEESH_HOST": host,
            "AMEESH_RELEASE_STATE": state,
            "AMEESH_LIFECYCLE_ACTION": state,
            "AMEESH_HOST_GENERATION": "" if generation is None else str(generation),
        })
        # The installed child filter strips database credentials from Python
        # children. Grant them only to the built-in adapter, not arbitrary
        # lifecycle hooks declared by a host.
        if shlex.split(command) == ["@ameesh-python", "-m", "ameesh.vm_adapter", "request"]:
            from .platform import child_environment
            env = child_environment.grant(env, child_environment.MESH_CREDENTIALS)
        proc = runner(argv + [state, host], capture_output=True, text=True,
                      timeout=timeout, env=env)
        result.update(ok=proc.returncode == 0, code=proc.returncode,
                      stdout=_bounded(proc.stdout), stderr=_bounded(proc.stderr))
    except subprocess.TimeoutExpired:
        result["stderr"] = "timeout after %gs" % timeout
    except (OSError, ValueError) as exc:
        result["stderr"] = _bounded("%s: %s" % (type(exc).__name__, exc))
    result["duration_s"] = max(0.0, clock() - started)
    return result


def hook_error(result):
    """The bounded failure text kept in the control and the alert."""
    code = result.get("code")
    tail = result.get("stderr") or result.get("stdout") or "no output"
    return _bounded("%s %s (exit %s): %s" % (
        result.get("command") or "hook", result.get("state") or "?", code, tail))


def runs_evidence(footprint):
    """(known, count, source) of the A measurement's run field.

    #4148 guard: the adapter does not declare runs (owner decision §3.3).
    A's placeholder `runs=0` with `aucune interface de déclaration` is NOT a
    measurement of zero: it stays unknown until the host declares a
    `runs_interface` (#5905)."""
    footprint = footprint or {}
    source = str(footprint.get("runs_source") or "")
    runs = footprint.get("runs")
    if runs is None or source.strip() in RUNS_UNKNOWN_SOURCES \
            or source.startswith("aucune interface"):
        return False, None, source.strip() or "inconnue"
    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 0:
        return False, None, source.strip()
    return True, runs, source.strip()


def _host_footprint(cfg, db, canons, host, reading, listing, controls, now):
    """One host's A projection, used only for its run declaration."""
    try:
        return host_idle.snapshot(cfg, db, canons, {host: reading or {}},
                                  now=now, listing=listing,
                                  controls=controls).get(host)
    except Exception:
        return None


def _attempt_bound(cfg):
    """How long an external adapter call is presumed alive (same as begin)."""
    return float(cfg.lifecycle_hook_timeout) + 120.0


def _fresh_reading(cfg, db, host, *, now, after=None):
    """The host's latest reading when it is fresh (and not before `after`)."""
    try:
        row = storage.of(db).hosts.latest(host)
    except Exception:
        return None
    if not row:
        return None
    sampled = resources.finite_float(row.get("sampled_ts"))
    if sampled is None or sampled > now + 5:
        return None
    if now - sampled > host_lifecycle.staleness_s(cfg.resource_interval):
        return None
    if after is not None and sampled < float(after):
        return None
    return row


#: #10935: prefix of the refusal recorded when a host holds a governance role
#: with no ready candidate on another host; `alerts()` matches it too.
GOVERNANCE_BLOCKED_PREFIX = "governance: "
#: #11710: prefix of the refusal recorded when the only agent carrying a
#: declared role or capability (e.g. the delegated composer `composition` /
#: `integrate`) lives on the host about to be stopped; it must be moved first.
UNIQUE_CAPACITY_BLOCKED_PREFIX = "unique role/capacity: "

#: #11710: tokens whose unique holder must stay reachable across a drain even
#: when idle (composition/integrate, the delegated composer). An incidental
#: unique token (release-notes, bureau, github-watch) only holds the drain
#: while its holder still owes work on the host (auditeur, #11710 review).
CONTINUOUS_CAPACITY_TOKENS = frozenset({"composition", "integrate"})


def _reading_is_fresh(cfg, reading, now):
    """Whether `reading` is a fresh host sample for `cfg` at `now`."""
    if not isinstance(reading, dict):
        return False
    sampled = resources.finite_float(reading.get("sampled_ts"))
    if sampled is None or sampled > now + 5:
        return False
    try:
        staleness = host_lifecycle.staleness_s(getattr(cfg, "resource_interval", None))
    except Exception:  # noqa: BLE001 - unreadable interval is no proof
        return False
    return now - sampled <= staleness


def _has_lifecycle_hook(host, *, cfg, canons):
    """Whether `host` declares an active lifecycle hook, or False on doubt."""
    try:
        return bool(_scanner_hook(cfg, canons, host))
    except Exception:  # noqa: BLE001 - ambiguous hook or unreadable canon: no proof
        return False


def _burst_with_hook(host, *, cfg, canons):
    """Whether `host` is a burst host with an active lifecycle hook (#11098)."""
    try:
        classes, _costs = host_idle.capacities(canons, [host])
        if classes.get(host) != "burst":
            return False
        return _has_lifecycle_hook(host, cfg=cfg, canons=canons)
    except Exception:  # noqa: BLE001 - ambiguous hook or unreadable canon: no proof
        return False


def _intermittent_host(canons, host):
    """Whether every Host card of `host` declares it intermittent (#5207)."""
    cards = [card for canon in canons or ()
             for card in getattr(canon, "hosts", ()) or ()
             if getattr(card, "title", None) == host]
    return bool(cards) and all(
        getattr(getattr(card, "policy", None), "intermittent", False) is True
        for card in cards)


def _stopped_burst_proof(cfg, db, host, *, canons):
    """#9984/#11098: positive proof that `host` is a stopped burst host, or
    None.

    `staging_off_reason` is the settled-stop proof already trusted by staging
    and exploitation: canon class `burst`, lifecycle `draining` with
    `idle-drained` release state, claims closed, no wake requested, no
    committed power-on, and the current generation/epoch stop request settled
    `done` (or an earlier-epoch stop held by a fresh provider `stopped`
    observation). A lifecycle hook only proves a configuration, not that the
    host is stopped and reachable for wake. Missing or unreadable evidence is
    doubt, never proof.
    """
    try:
        return staging_off_reason(cfg, db, host, canons=canons)
    except Exception:  # noqa: BLE001 - unreadable evidence is doubt, not proof
        return None


def _candidate_sleeping(db, host, reading, *, cfg, canons, now):
    """Whether `host` is provably stopped and can be woken (#11098).

    A burst host with an active lifecycle hook is a wakeable successor only
    when its settled stop is positively proven (`staging_off_reason`) and its
    telemetry is no longer fresh. The hook alone proves a configuration: a
    partitioned or silent host could still be unavailable or active. Absent or
    stale telemetry without the settled stop proof is doubt.
    """
    if not _burst_with_hook(host, cfg=cfg, canons=canons):
        return False
    if _reading_is_fresh(cfg, reading, now):
        return False
    return _stopped_burst_proof(cfg, db, host, canons=canons) is not None


def _mesh_rest_blocker(cfg, db, canons, *, listing, readings, controls, now):
    """Why the mesh is not provably at rest, or None (#11098).

    Same reading as `host_idle`: no ready lot (unassigned startable or ready
    basket) and, on every host with a fresh reading, no active turn, lease,
    actionable lot, unread mail, pending prompt or wake hold, and no declared
    run in progress. A host without a fresh reading is accepted only when it
    is provably dormant: a burst host with its settled stop proof
    (`staging_off_reason`, #9984: `idle-drained`, claims closed, no wake
    requested, no committed power-on, stop request `done`), a canon-declared
    intermittent host whose control is `lost` (owner workstation switched
    off), or a `capacity: none|services` host that admits no agent. A
    lifecycle hook alone or unexplained silence (including a bursting host
    with a hook) is doubt. A running, leased or turn-marked agent on any host
    still refuses, as does an unexplained lost host. Any unreadable source is
    doubt and returns a refusal reason.
    """
    if canons is None:
        return "rest unreadable: canon unavailable"
    if listing is None:
        return "rest unreadable: agent activity unreadable"
    try:
        startable = host_idle.view_startable(db, now)()
    except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
        return "rest unreadable: ready lots: %s" % exc
    if startable is None:
        return "rest unreadable: ready lots unreadable"
    if startable:
        return "mesh not at rest: %d ready lot(s) waiting" % len(startable)
    controls = controls or {}
    readings = readings or {}
    names = set(readings) | set(controls)
    for canon in canons or ():
        for card in getattr(canon, "hosts", ()) or ():
            title = getattr(card, "title", None)
            if title:
                names.add(str(title))
    active = {}
    for agent in listing or ():
        host = agent.get("host")
        if not host:
            continue
        host = str(host)
        names.add(host)
        if (agent.get("status") in ("running", "working")
                or host_idle._turn_open(agent)
                or (agent.get("lease_live") is True
                    and agent.get("session_lot_state") in lifecycle.ACTIVE)):
            active.setdefault(host, []).append(str(agent.get("name") or "?"))
    try:
        classes, _costs = host_idle.capacities(canons, sorted(names))
    except Exception as exc:  # noqa: BLE001 - unreadable class is doubt
        return "rest unreadable: host capacity: %s" % exc
    fresh = {}
    for name in sorted(names):
        if active.get(name):
            return "mesh not at rest: host %s has active agent(s) %s" % (
                name, ", ".join(sorted(active[name])))
        reading = readings.get(name)
        control = controls.get(name)
        mode = control.get("mode") if isinstance(control, dict) else None
        if mode == "lost":
            # `lost` is never a release (exploitation #9981): an intermittent
            # workstation switched off is the one expected lost silence.
            if not _reading_is_fresh(cfg, reading, now) \
                    and _intermittent_host(canons, name):
                continue
            return "rest unreadable: host %s is lost" % name
        if _reading_is_fresh(cfg, reading, now):
            fresh[name] = reading
            continue
        if _stopped_burst_proof(cfg, db, name, canons=canons):
            continue
        if mode == "returning" and control.get("claims_open"):
            return "mesh not at rest: host %s is returning" % name
        if classes.get(name) in ("none", "services"):
            # No agent is admitted on these hosts (#7727/#8030): their silence
            # cannot hide an agent turn or a governance lease. The listing
            # above still refuses any active agent attached to them.
            continue
        if mode in ("draining", "returning"):
            return "mesh not at rest: host %s is %s" % (name, mode)
        return ("rest unreadable: host %s has no fresh reading or settled"
                " stop proof" % name)
    try:
        footprints = host_idle.snapshot(cfg, db, canons, fresh, now=now,
                                        listing=listing, controls=controls)
    except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
        return "rest unreadable: host idle projection: %s" % exc
    if not isinstance(footprints, dict):
        return "rest unreadable: host idle projection missing"
    for name, footprint in footprints.items():
        if not isinstance(footprint, dict):
            return "rest unreadable: host %s projection missing" % name
        if footprint.get("unknown"):
            return "rest unreadable: host %s: %s" % (
                name, "; ".join(str(item) for item in footprint["unknown"]))
        state = footprint.get("state")
        if state not in ("idle", "idle-drained"):
            return "mesh not at rest: host %s is %s" % (name, state)
        if state == "idle-drained":
            if footprint.get("active_turns") or footprint.get("leases"):
                return ("mesh not at rest: host %s is idle-drained with"
                        " activity" % name)
            continue
        known, runs, source = runs_evidence(footprint)
        if known:
            if runs > 0:
                return "mesh not at rest: host %s has %d run(s) (%s)" % (
                    name, runs, source)
        elif footprint.get("capacity") == "burst":
            return "rest unreadable: host %s declared runs unknown: %s" % (
                name, source)
    return None


def governance_drain_blocker(db, host, *, cfg=None, canons=None, listing=None,
                             controls=None, readings=None, holds=None,
                             now=None):
    """#10935/#11098: why draining `host` would leave a governance role
    without a successor, or None.

    Canon §11: a mesh never stops with a host; each governance role has
    several candidate hosts and relief takes less than 5 min. Governance
    roles are the `releve: election` roles elected by availability (#7059);
    a `preference` avatar is not one. A role blocks only while its live lease
    is on `host`, the role is not stopped, and no candidate on another host
    is `ready` in `election.status` (fresh standing, placement, canon, open
    gate and fresh reading). #11098: when the mesh is at rest (same reading
    as `host_idle`: no ready lot, no turn or job in progress), a candidate on
    a burst host with an active lifecycle hook and positive settled-stop
    proof (`staging_off_reason`, #9984: `idle-drained`, claims closed, no wake
    requested, no committed power-on, stop request `done`) and no fresh
    telemetry is accepted too: the drain releases the lease cleanly (epoch
    incremented) and the existing #8028 wake path restarts that candidate on
    the first mail or governance lot. The hook alone proves a configuration,
    never the stop or effective wakeability; unexplained silence is doubt.
    Off rest, the ready-candidate guard of #10935 is unchanged. Unreadable
    election, rest or stop proof evidence is doubt and refuses the drain.

    Returns a readable reason naming the role(s) and candidate diagnostics,
    or None when every held role has a successor elsewhere.
    """
    from . import election
    now = time.time() if now is None else float(now)
    try:
        names = election.governance_names(db)
    except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
        return GOVERNANCE_BLOCKED_PREFIX + "roles unreadable: %s" % exc
    rest_checked = False
    rest_reason = None
    if cfg is not None and canons is None:
        try:
            canons, canon_unknown = _canon_read(cfg)
        except Exception:  # noqa: BLE001 - doubt refuses the drain
            canons, canon_unknown = None, True
        if canon_unknown:
            canons = None
    blocked = []
    for name in names:
        try:
            status = election.status(db, name)
        except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
            return (GOVERNANCE_BLOCKED_PREFIX
                    + "role %s unreadable: %s" % (name, exc))
        if status.get("stopped") or status.get("holder") != host:
            continue
        others = [item for item in status.get("candidates") or ()
                  if item.get("host") != host]
        if any(item.get("ready") for item in others):
            continue
        if cfg is not None and not rest_checked:
            rest_checked = True
            try:
                store = storage.of(db)
                if listing is None:
                    listing = store.operations.listing()
                if controls is None:
                    controls = {str(row.get("host")): row
                                for row in store.host_lifecycle.listing() or ()
                                if row.get("host")}
                elif not isinstance(controls, dict):
                    controls = {str(row.get("host")): row
                                for row in controls or () if row.get("host")}
                if readings is None:
                    readings = {str(row.get("host")): row
                                for row in store.hosts.current(None, now=now) or ()
                                if row.get("host")}
                elif not isinstance(readings, dict):
                    readings = {str(row.get("host")): row
                                for row in readings or () if row.get("host")}
            except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
                rest_reason = "rest unreadable: %s" % exc
            else:
                rest_reason = _mesh_rest_blocker(
                    cfg, db, canons, listing=listing, readings=readings,
                    controls=controls, now=now)
        if rest_checked and rest_reason is None:
            wakeable = [item for item in others
                        if item.get("declared") is not False
                        and item.get("admitted") is not False
                        and item.get("host") not in (holds or {})
                        and _candidate_sleeping(
                            db, item.get("host"),
                            (readings or {}).get(item.get("host")),
                            cfg=cfg, canons=canons, now=now)]
            if wakeable:
                continue
        seen = "; ".join(
            "%s: %s" % (item.get("host") or "?",
                        item.get("diagnostic") or "not ready")
            for item in others) or "no candidate declared"
        note = ""
        if rest_checked:
            if rest_reason is not None:
                note = "; %s" % rest_reason
            else:
                note = ("; no wakeable candidate (need a burst host with a"
                        " lifecycle hook and positive settled-stop proof)")
        blocked.append("%s (epoch %s; %s%s)" % (
            name, status.get("epoch"), seen, note))
    if not blocked:
        return None
    return (GOVERNANCE_BLOCKED_PREFIX
            + "no ready candidate elsewhere for role(s) held on %s: %s"
            % (host, "; ".join(blocked)))


def _declared_tokens(value) -> set:
    """Read a registry `roles`/`capabilities` projection as lowercase tokens."""
    if value is None:
        return set()
    if isinstance(value, str):
        import json
        text = value.strip()
        if not text:
            return set()
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = [part for part in text.split(",")]
        value = parsed
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip().lower() for item in value
                if str(item).strip()}
    return set()


def _canon_declared_tokens(canons) -> dict:
    """`{token: [agent names]}` declared by the canon Agent cards (#11710).

    The canon is the declaration source (a registry row is only its synced
    projection): a test or a local registry without Agent cards declares no
    unique role or capability. Duplicate cards of the same agent count once.
    """
    holders: dict = {}
    for canon in canons or ():
        for agent in getattr(canon, "agents", ()) or ():
            name = str(getattr(agent, "title", "") or "").strip()
            if not name:
                continue
            tokens = set()
            for value in (getattr(agent, "roles", None),
                          getattr(agent, "capabilities", None)):
                tokens |= _declared_tokens(value)
            for token in tokens:
                holders.setdefault(token, set()).add(name)
    return {token: sorted(names) for token, names in holders.items()}


def _relay_host_available(host, controls, holds):
    """#11710: is `host` an operational relay target, proven by its control?

    An admitted host is not a placement: only a control row reading an open
    host (not draining/lost, not held, not stopped/idle-drained) proves the
    role can run there. No control evidence is doubt and refuses the relay.
    """
    if not host or host in (holds or {}):
        return False
    if controls is None:
        return False
    control = controls.get(host)
    if not isinstance(control, dict):
        return False
    mode = str(control.get("mode") or "")
    if mode and mode not in ("available", "returning"):
        return False
    if mode == "returning" and not control.get("claims_open"):
        return False
    for key in ("release_state", "hook_state"):
        if str(control.get(key) or "") in ("draining", "idle-drained"):
            return False
    if control.get("claims_open") is False:
        return False
    return True


def _unique_holder_due(name, rows, due):
    """#11710: does the holder still owe work on the drained host? Doubt counts."""
    if due is not None:
        if name not in due:
            return False
        value = due.get(name)
        if value is None:
            return True
        try:
            return bool(set(value))
        except TypeError:
            return True
    return any(int(row.get("actionable_lots") or 0) > 0
               for row in rows if isinstance(row, dict))


def unique_capacity_drain_blocker(db, host, *, listing=None, canons=(),
                                  controls=None, holds=None, due=None,
                                  now=None):
    """#11710: why draining `host` would leave a needed role or capability
    with no holder elsewhere, or None.

    Canon/mesh rule relayed by mesh-design: before stopping a host, ameesh
    verifies that no unique role or capability remains there (the example is
    the delegated composer `mty-amh-impl-01`, role `composition`, capability
    `integrate`, on AG1) and moves it first.

    A token is unique when exactly one Agent card of the canon declares it as
    a role or a capability. Its sole holder blocks the drain only while an
    active (non-retired, non-ephemeral, non-stopped) registry row of that
    holder is placed on `host` and the token matters:

    * a continuously available token (`CONTINUOUS_CAPACITY_TOKENS`) always
      matters while its holder is placed here;
    * an incidental unique token (release-notes, bureau) matters only while
      its holder still owes work (`actionable` / `author_due_lots`; unreadable
      is doubt and blocks).

    Admission on another host is not a move: the blocker lifts only on an
    active row of the same holder placed on another open host (its control is
    available/returning with claims open, not held, not draining/idle-drained).
    An unreadable listing or control read is doubt and refuses the drain; no
    loaded canon declares nothing unique.
    """
    if listing is None:
        try:
            from . import storage
            listing = storage.of(db).operations.listing()
        except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
            return (UNIQUE_CAPACITY_BLOCKED_PREFIX
                    + "listing unreadable: %s" % exc)
    host = str(host or "")
    declared = _canon_declared_tokens(canons)
    unique = {token: names[0] for token, names in declared.items()
              if len(names) == 1}
    if not unique:
        return None
    rows: dict = {}
    for row in listing or ():
        if not isinstance(row, dict):
            continue
        if row.get("retired_ts") is not None or row.get("ephemeral"):
            continue
        if str(row.get("status") or "").strip().lower() == "stopped":
            continue
        name = str(row.get("name") or "")
        if name:
            rows.setdefault(name, []).append(row)
    holders_on_host = {
        name: [row for row in rows.get(name, ())
               if str(row.get("host") or "") == host]
        for name in set(unique.values())
    }
    holders_on_host = {name: rrows for name, rrows in holders_on_host.items()
                       if rrows}
    if not holders_on_host:
        return None
    if controls is None and db is not None:
        try:
            from . import storage
            controls = {
                str(row.get("host")): row
                for row in storage.of(db).host_lifecycle.listing() or ()
                if isinstance(row, dict) and row.get("host")}
        except Exception as exc:  # noqa: BLE001 - doubt refuses the drain
            return (UNIQUE_CAPACITY_BLOCKED_PREFIX
                    + "host controls unreadable: %s" % exc)
    due_error = None
    if due is None and db is not None:
        try:
            from . import storage
            due = author_due_lots(storage.of(db), listing, host)
        except Exception as exc:  # noqa: BLE001 - doubt counts as due work
            due_error = exc
            due = {}
    relay_cache: dict = {}

    def relay_available(name):
        if name not in relay_cache:
            relay_cache[name] = any(
                str(row.get("host") or "") not in ("", host)
                and _relay_host_available(str(row.get("host") or ""),
                                          controls, holds)
                for row in rows.get(name, ()))
        return relay_cache[name]

    blocked = []
    for token, name in sorted(unique.items()):
        rrows = holders_on_host.get(name)
        if not rrows:
            continue
        if (token not in CONTINUOUS_CAPACITY_TOKENS
                and due_error is None
                and not _unique_holder_due(name, rrows, due)):
            continue
        if relay_available(name):
            continue
        blocked.append("%s=%s" % (token, name))
    if not blocked:
        return None
    suffix = ""
    if due_error is not None:
        suffix = "; due work unreadable: %s" % due_error
    return (UNIQUE_CAPACITY_BLOCKED_PREFIX
            + "only holder(s) on %s must be moved before the drain: %s%s"
            % (host, ", ".join(blocked), suffix))


def auto_drain_blocker(footprint, control, *, hook, held=None):
    """Why a burst host must not be drained automatically, or None.

    The order is intentional: an operator hold or an explicit baseline wins
    before any measurement; unknown runs are never an idle host (mesh-design's
    #4148 guard, read from A's measurement)."""
    if held:
        return "host on hold"
    if not hook:
        return "no lifecycle hook"
    if footprint is None:
        return "no footprint"
    if footprint.get("unknown"):
        return "unknown evidence: " + ", ".join(footprint["unknown"])
    if footprint.get("capacity") != "burst":
        return "host is %s" % footprint.get("capacity")
    if footprint.get("baseline_guard"):
        return "protected leader or reserve"
    if footprint.get("state") != "idle":
        return "host is %s" % footprint.get("state")
    if control is not None and control.get("mode") not in (None, "available"):
        return "host is in %s" % control.get("mode")
    known, runs, source = runs_evidence(footprint)
    if not known:
        return "declared runs unknown: " + source
    if runs > 0:
        return "%d declared run(s) (%s)" % (runs, source)
    return None


def release_blocker(control, listing, reading, *, footprint, cfg, now,
                    adapter_wait=False, ci=None, prevalidation=None,
                    release_roles=(), staging=None):
    """Why a draining host cannot yet be declared `idle-drained`, or None.

    `adapter_wait` (#5925) is only for the operator's already-queued release:
    billing hysteresis may outlast the drain bound. All live safety evidence
    still applies; the native scanner keeps its original timeout.

    `ci` (#8031) is the wake evidence of a CI host (`ci_wake_evidence`). A job
    waiting on the labels this host serves, or an unreadable/stale queue, keeps
    the host up: a VM is never stopped on a reading that cannot prove the CI
    queue empty.

    `prevalidation` (#8537) is the same evidence for a freeze waiting for the
    host's prevalidation: a due freeze keeps it up, and an unreadable reading
    forbids the halt (doubt) without ever waking it.

    `staging` (#9921) is `staging_watch.active_run`: a running sequence holds
    the mesh, so no halt (nor halt intent) until it ends; an unreadable
    sequence is doubt and forbids the halt too. #10661: a host the sequence
    itself reports absent and deferred is exempt from that hold.
    """
    if listing is None:
        return "agent activity unreadable"
    if any(row.get('name') in release_roles and row.get('host') == control.get('host')
           for row in listing):
        return "release cutoff has unpublished or unknown work"
    known, runs, source = runs_evidence(footprint)
    if not known:
        return "declared runs unknown: " + source
    if runs > 0:
        return "%d declared run(s) (%s)" % (runs, source)
    requested = resources.finite_float(control.get("requested_ts"))
    if requested is None:
        return "withdrawal time unreadable"
    if now - requested < cfg.host_release_settle:
        return "withdrawal just started"
    if not adapter_wait and now - requested > cfg.host_release_drain_bound:
        return "drain is overdue"
    if not reading:
        return "no host reading"
    sampled = resources.finite_float(reading.get("sampled_ts"))
    if sampled is None or sampled < requested:
        return "no reading after the withdrawal"
    if now - sampled > host_lifecycle.staleness_s(cfg.resource_interval):
        return "stale host reading"
    if reading.get("turns_in_progress") != 0:
        return "a turn is still in progress"
    # #7799: name the holders. This is the R1 entry guard: the operator sees
    # which placed agents still keep a lease after the withdrawal delay
    # instead of an anonymous refusal, and the sequence must not halt on it.
    # A runner at rest now returns its lease between turns; a busy one
    # finishes its turn first (its `turns_in_progress` is the earlier gate).
    held = sorted(str(a.get("name") or "?") for a in listing or ()
                  if a.get("host") == control.get("host") and a.get("lease_live"))
    if held:
        return "a lease is still held: %s" % ", ".join(held)
    # #8031: the CI queue is capacity evidence like a lease: a job that only
    # this host's runners can serve keeps it up, and an unreadable measurement
    # forbids the stop (doubt), never the wake.
    if ci and ci.get("state") == "waiting":
        return "CI job waiting for %s (%s)" % (
            ", ".join(ci.get("labels") or ()), ci.get("repo") or "?")
    if ci and ci.get("state") == "unknown":
        return "CI queue unreadable: %s" % (ci.get("reason") or "no measurement")
    # #8537: a live freeze without a report on its head is capacity evidence
    # too; its reading is canon-derived, so an unreadable canon is doubt.
    if prevalidation and prevalidation.get("state") == "waiting":
        return "prevalidation due for #%s (%s)" % (
            prevalidation.get("lot") or "?",
            str(prevalidation.get("sha") or "?")[:12])
    if prevalidation and prevalidation.get("state") == "unknown":
        return "prevalidation due unreadable: %s" % (
            prevalidation.get("reason") or "no measurement")
    if staging:
        state = staging.get("state")
        if state == "active":
            # #10661: a host the sequence reports absent and deferred (its
            # stop request is pending or settled) may still be stopped: the
            # sequence updates it on its return, never below.
            from . import staging_watch
            if control.get("host") not in staging_watch.deferred_hosts(staging):
                return "staging in progress (%s, %s)" % (
                    staging.get("run") or "run inconnu",
                    str(staging.get("sha") or "?")[:12])
        if state == "unknown":
            return "staging state unreadable: %s" % (
                staging.get("reason") or "no measurement")
    return None


def _open_hosts(controls, known_hosts, holds):
    closed = set(holds or ())
    for host, control in (controls or {}).items():
        if control.get("mode") in ("draining", "lost"):
            closed.add(host)
        elif control.get("mode") == "returning" and not control.get("claims_open"):
            closed.add(host)
    return set(known_hosts or ()) - closed


def _dated_manual_drain(control):
    """#8129: a manual drain (not `automatic`) still carrying its `return_at`
    is a promise to come back at that time. The storage clears `return_at`
    when it falls due (mode `returning`), so no clock is needed here."""
    return (control.get("mode") == "draining" and not control.get("automatic")
            and resources.finite_float(control.get("return_ts")) is not None)


def startable_unassigned_lots(db, lots, *, now=None, strict=False):
    """#8419: the unassigned lots the debit's own filter calls startable.

    The reads are the shared ones: `waiting_project_lots` (no assignee, no
    external executor, not a backlog item), `planned_waits` (dependency,
    engagement, scheduled start), then `footprint_blockers` (#3185/#4561) and
    `split_startable` (#4699). Using the debit's chain is the point: a lot the
    debit does not call startable must not wake a VM. Unreadable evidence
    returns `[]`: a wrong wake costs a host, a missed one is decided again at
    the next pass. `strict` (#8029) raises instead: for the shorter rest of an
    exhausted roadmap, an empty list must be proven, not a failed read.
    """
    from . import planned_waits, sous_utilisation, work_lifecycle as lifecycle
    try:
        # #8194: an open follow-up is neither a startable lot nor work in
        # progress for the debit; it must not wake a host either.
        lots = [lot for lot in lots or () if not lifecycle.is_follow_up(lot)]
        waiting = sous_utilisation.waiting_project_lots(lots)
        if not waiting:
            return []
        waits = planned_waits.read(db, waiting, now=now,
                                   dependencies=_chained_dependencies(db, waiting))
        footprint = sous_utilisation.footprint_blockers(db, waiting, lots)
        startable, _blocked = sous_utilisation.split_startable(waiting, waits,
                                                               footprint)
        return startable
    except Exception:  # noqa: BLE001 - a wake is never worth a crash or a guess
        if strict:
            raise
        return []


def _chained_dependencies(db, waiting):
    """#11418: under `chained_sublots`, the dependency edges of `waiting`
    with the frozen prerequisites a FREE agent may start on dropped
    (`blocking` false), or None (the plain read, no setting).

    The queue read under the setting (`unassigned_lots`) is the guard's own
    rule. A chained sub-lot reserved to its agent (`chain_owner`) stays
    waiting: a free agent cannot take it, so it must not wake a host. One
    whose frozen prerequisite was returned to the queue (its agent stopped:
    `feature_chain` handover) is startable by anyone, and is marked
    `chain_handover` for the footprint read. An unreadable setting falls back
    to the plain read (prerequisites wait), never to an empty list."""
    from . import feature_chain
    try:
        chain_kw = feature_chain.kwargs(getattr(db, "cfg", None))
    except Exception:  # noqa: BLE001 - the plain read is the stricter rule
        return None
    if not chain_kw:
        return None
    st = storage.of(db)
    ids = [int(lot["id"]) for lot in waiting]
    free = {int(row["id"]) for row in st.work.unassigned_lots(None, **chain_kw)
            if not str(row.get("chain_owner") or "").strip()}
    for lot in waiting:
        if int(lot["id"]) in free:
            lot["chain_handover"] = True
    return [dict(edge, blocking=False)
            if edge.get("blocking") and int(edge["work_item_id"]) in free else edge
            for edge in st.work_dependencies.for_items(ids)]


def _free_placed_agent(row):
    """#8419: a placed agent with no work of its own to give a lot to.

    On a stopped host the runner lease is gone, so this reads the registry
    row, unlike `idle_agents` (which requires a live lease). A reviewer or an
    elected role is not roadmap capacity; an auth-blocked agent takes no turn
    (`review_designation.AUTH_BLOCKED_PREFIX`, #8199).
    """
    from . import progress, review_designation as rd, sous_utilisation
    from .roles import CRITICAL_ROLES
    if row.get("mode") not in (None, "execute"):
        return False
    if row.get("releve") in ("election", "preference"):
        return False
    if row.get("ephemeral") or row.get("retired_ts") is not None:
        return False
    if rd.reviewer_role(row) or sous_utilisation.row_has_role(row, CRITICAL_ROLES):
        return False
    if progress.agent_state(row) != "idle":
        return False
    if str(row.get("status_text") or "").strip().lower().startswith(
            rd.AUTH_BLOCKED_PREFIX):
        return False
    return not (int(row.get("actionable_lots") or 0)
                or int(row.get("unread") or 0)
                or row.get("has_pending_prompt")
                or row.get("restart_requested_ts") is not None)


def _best_wake_host(counts, *, key=None):
    """The host to wake: placement priority first (`#11710`), then the most
    free agents for the project, then a stable name."""
    if not counts:
        return None
    if key is None:
        return sorted(counts, key=lambda host: (-counts[host], host))[0]

    def order(host):
        priority = key(host)
        # `key` is `(rank, load, name)` from `host_priority`
        return (priority[0], priority[1], -counts[host], priority[2])
    return sorted(counts, key=order)[0]


def _unassigned_wake_hosts(listing, controls, startable, *, known_hosts, holds,
                           governance=None, burst=None, loads=None):
    """#8419/#11710: `{project: host}` — the one host a startable lot wakes.

    A lot wakes **one** host, not every stopped host that could take it: among
    the automatic withdrawals holding a free placed agent for the lot's
    project, the host with the most such agents wins (a stable name breaks
    ties). An idle agent already on an open host is capacity for that project,
    so nothing is woken: the open host takes the lot.

    #11710: the governance host is woken first, then the other agent hosts,
    and a burst host only last; the host load breaks ties inside a class. The
    governance host is also readable from the listing itself (elected rows),
    and the burst classes / loads are passed when the caller read them.
    """
    from . import file_decoupage, host_priority, sous_utilisation
    if not startable:
        return {}
    if governance is None:
        governance = host_priority.governance_hosts_from_listing(listing)
    wake_key = host_priority.ranker(
        governance=governance, burst=burst or (), loads=loads or {})
    open_hosts = _open_hosts(controls, known_hosts, holds)
    # The open-capacity read must not count the drained hosts as open: they
    # are not in `_open_hosts`, and a host outside `known_hosts` still carries
    # a known control.
    closed = ({host for host in known_hosts if host not in open_hosts}
              | {host for host in (controls or {}) if host not in open_hosts}
              | set(holds or {}))
    # `wakeable` is the canon's capacity filter (no critical role, reviewer,
    # elected role, paused/stopped executor); the registry `roles` projection
    # is enough, no canon read here. `idle_agents` then keeps agents at rest.
    open_pool = file_decoupage.wakeable(listing, (), configured=False,
                                        closed_hosts=closed)
    idle_open = sous_utilisation.idle_agents(
        open_pool, 0.0, 0.0, waiting_free=True, actionable_idle=True)
    open_projects = set()
    for row in idle_open:
        open_projects.update(projects_mod.agent_projects(row))
    counts: dict = {}
    totals: dict = {}
    for row in listing or ():
        host = row.get("host")
        control = (controls or {}).get(host)
        if control is None or not control.get("automatic"):
            # A manual drain is an operator window; only #8129's own causes
            # (assigned work, mail) or `ameesh host undrain` end it.
            continue
        if control.get("mode") not in ("draining", "returning"):
            continue
        if host in (holds or {}) or not _free_placed_agent(row):
            continue
        admitted = [other for other in (row.get("admitted_hosts") or ()) if other]
        if not admitted or host not in admitted:
            continue
        if any(other in open_hosts and other != host for other in admitted):
            continue
        totals[host] = totals.get(host, 0) + 1
        for project in projects_mod.agent_projects(row):
            per_host = counts.setdefault(project, {})
            per_host[host] = per_host.get(host, 0) + 1
    chosen: dict = {}
    for lot in startable:
        project = projects_mod.lot_project(lot)
        if project is None:
            if not open_projects:
                chosen.setdefault(None, _best_wake_host(totals, key=wake_key))
        elif project not in open_projects:
            chosen.setdefault(project, _best_wake_host(counts.get(project, {}),
                                                       key=wake_key))
    return {project: host for project, host in chosen.items() if host}


def return_targets(control, listing, controls, *, known_hosts, holds,
                   startable=(), due=None, frozen_actions=None,
                   governance=None, burst=None, loads=None):
    """Agents whose pending work can only run on this withdrawn host.

    An elected role moves by election, never by waking a drained host. An
    agent admitted on another open host is left to the handoff/relocation
    path; waking the host for it would defeat the release.

    #8129: during a dated manual drain, unread mail calls the host back only
    when it is `--urgent`; ordinary mail waits for the announced return. An
    automatic drain (#8029) keeps waking on any mail, that is its purpose.

    #8419: `startable` (the unassigned lots of `startable_unassigned_lots`)
    is one more cause, for an **automatic** drain only: a free placed agent
    on the selected host for the lot's project wakes it when no open host
    already has idle capacity for that project. A manual drain stays the
    operator's window.

    #9718: `due` is the per-agent due-lot map of `author_due_lots`, the same
    reading `release_check` uses to accept a drain. A lot that does not owe
    its author a gesture (a build waiting on an open dependency, a `validated`
    lot waiting for its packet, an external wait or a future wake) must not
    wake the host: the drain was accepted because it was not due, and waking
    on the aggregate `actionable_lots` erased it without any work to do. An
    agent mapped to None is doubt and wakes; an agent absent from `due` keeps
    the historical `actionable_lots` reading. `due=None` keeps the old
    reading for every agent (callers without the per-lot view).

    #9781: an agent admitted on another open host is normally left to the
    handoff path. That only holds while some host can actually serve it: with
    no live lease, its active mail (or a pending prompt/restart) has no
    executor anywhere, and waking this host is the only automatic way to run
    that turn. Mail then wakes the withdrawn host even when the agent is
    admitted elsewhere and unleased; a live lease keeps the handoff reading
    (the running turn will read its mail).
    """
    if not control or control.get("mode") not in ("draining", "returning"):
        return []
    host = control.get("host")
    if host in (holds or {}):
        return []
    open_hosts = _open_hosts(controls, known_hosts, holds)
    mail_key = "urgent_unread" if _dated_manual_drain(control) else "unread"
    wake_projects: set = set()
    if control.get("automatic") and startable:
        chosen = _unassigned_wake_hosts(
            listing, controls, startable, known_hosts=known_hosts, holds=holds,
            governance=governance, burst=burst, loads=loads)
        wake_projects = {project for project, chosen_host in chosen.items()
                         if chosen_host == host}
    out = []
    for row in listing or ():
        if row.get("host") != host or row.get("releve") in ("election", "preference"):
            continue
        if row.get("mode") not in (None, "execute") or row.get("status") == "stopped":
            continue
        name = row.get("name")
        if due is None or name not in due:
            # #10759: only frozen wakes proven to contribute to
            # `actionable_lots` are subtracted from the aggregate fallback
            # (`host_release.release_check` counts them, not every gated lot:
            # a follow-up or non-actionable QA lot contributes zero and must
            # not mask another due lot or a due review).
            count = int(row.get("actionable_lots") or 0) - int((frozen_actions or {}).get(name, 0))
            lots_work = count > 0
        elif due[name] is None:
            # An unreadable per-lot view is doubt: keep the host for it.
            lots_work = True
        else:
            lots_work = bool(due[name])
        work = bool(lots_work or row.get(mail_key)
                    or row.get("has_pending_prompt")
                    or row.get("restart_requested_ts"))
        if not work and wake_projects:
            agent_projects = set(projects_mod.agent_projects(row))
            work = ((None in wake_projects or bool(agent_projects & wake_projects))
                    and _free_placed_agent(row)
                    and host in (row.get("admitted_hosts") or ()))
        if not work:
            continue
        admitted = [h for h in (row.get("admitted_hosts") or ()) if h]
        if not admitted:
            # admitted nowhere: not a host to wake for it
            continue
        if any(h in open_hosts and h != host for h in admitted):
            # #9781: a turn-requiring signal (mail, pending prompt, restart)
            # with no live lease has no executor anywhere: the other admitted
            # host only holds it by name. Wake this host for it; a live lease
            # means the turn is already running, so the handoff reading stays.
            waiting_turn = bool(row.get(mail_key) or row.get("has_pending_prompt")
                                or row.get("restart_requested_ts"))
            if not waiting_turn or row.get("lease_live"):
                continue
        out.append(row.get("name"))
    return sorted(out)


def _runner_labels(row):
    """The case-folded label set a measured runner carries (None: unreadable)."""
    labels = row.get("labels")
    if labels is None:
        return None
    return frozenset(str(label).strip().casefold() for label in labels
                     if str(label).strip())


def _host_runner(row, host):
    """Is this measured runner one of `host`'s? The fleet names them
    `<host>-<slot>` (`ameesh-ci-1-3`); a runner outside that convention is
    never evidence for the host, so no arbitrary registration wakes it."""
    return str(row.get("name") or "").startswith(str(host) + "-")


def ci_wake(host, runners, queues, waiting, *, now, released_ts=None,
            fresh_s=CI_WAKE_FRESH_S, after=None):
    """#8031: should `host` be woken for a CI job the measured queue holds?

    The queue is the **wake queue** measured by `ci.Watcher` in the same pass
    as `ci_queue_saturated` (#845/#7015/#7935), but narrower: it holds the jobs
    **no online runner** can serve. A job an online runner can take (free or
    merely busy) waits for that runner's next slot, not for a stopped VM. A CI
    VM is recognised by its **registered runners** (online or offline, GitHub
    keeps them while the VM is stopped): a runner named `<host>-<slot>` carries
    the labels the host serves. A waiting group whose labels one of those
    runners carries is a job only this host (or an identical one) can run now.

    Completeness is proven by the queue row itself: its `wait_seen_ts` must
    equal its `seen_ts` (the current pass stamped that it published the wake
    queue, even empty), and no group may be newer than that stamp. A row
    refreshed by an N-1 watcher, or left by an interrupted publication, is
    `unknown` — never a silent "nothing waits".

    Returns `{"state": "waiting", repo, labels, oldest_ts}` when the host must
    come back, `{"state": "inert"}` when the host has no measured runner (a
    non-CI host, or a fleet never enrolled: nothing changes), `{"state":
    "idle"}` when the measured queue holds nothing it can serve, and
    `{"state": "unknown", reason}` when the measurement cannot prove either
    way (stale/missing queue, unreadable labels). `unknown` never wakes: it
    only forbids a stop (`release_blocker`).

    A group measured at or before `released_ts` (the host's last release) is
    ignored: waking on the reading that preceded the stop would restart the
    VM in a loop. The next complete queue reading decides again.
    """
    host_runners = [row for row in runners or () if _host_runner(row, host)]
    if not host_runners:
        return {"state": "inert"}
    queues = {row.get("repo"): row for row in queues or ()}
    by_repo: dict[str, list] = {}
    for row in host_runners:
        by_repo.setdefault(row.get("repo"), []).append(row)
    wait_rows: dict[str, list] = {}
    for row in waiting or ():
        wait_rows.setdefault(row.get("repo"), []).append(row)
    due, unknown = [], []
    for repo in sorted(by_repo, key=lambda value: str(value)):
        queue = queues.get(repo)
        if not queue:
            unknown.append("%s: queue never measured" % repo)
            continue
        queue_seen = resources.finite_float(queue.get("seen_ts"))
        if queue_seen is None or now - queue_seen > fresh_s:
            unknown.append("%s: queue reading stale" % repo)
            continue
        # #8031 (B de revue) : la ligne de capacité ne vaut que si le relevé
        # courant a publié la file de réveil dans la même passe. Un veilleur
        # N-1 rafraîchit `ci_queue_state` sans toucher ce stamp ; une
        # publication interrompue laisse le stamp des groupes plus récent que
        # la file (ou absent). Le scan est écrit avec les groupes, même vides.
        wait_seen = resources.finite_float(queue.get("wait_seen_ts"))
        if wait_seen is None or abs(wait_seen - queue_seen) > 1e-6:
            unknown.append("%s: wake queue not published by this scan" % repo)
            continue
        scan_seen = resources.finite_float(queue.get("scan_seen_ts"))
        if scan_seen is None or now - scan_seen > fresh_s:
            unknown.append("%s: wake queue scan missing or stale" % repo)
            continue
        if after is not None and (queue_seen <= float(after) or scan_seen <= float(after)):
            unknown.append("%s: wake queue not measured after stop intent" % repo)
            continue
        if scan_seen > wait_seen + 1e-6:
            unknown.append("%s: wake queue published after the queue reading"
                           % repo)
            continue
        served = []
        for row in by_repo[repo]:
            labels = _runner_labels(row)
            if labels is None:
                unknown.append("%s: labels of %s unreadable"
                               % (repo, row.get("name") or "?"))
            elif labels:
                served.append(labels)
        for row in wait_rows.get(repo, ()):
            job = _runner_labels(row)
            if not job:
                continue  # no label proves no host able to serve it
            group_seen = resources.finite_float(row.get("seen_ts"))
            if group_seen is None or now - group_seen > fresh_s:
                unknown.append("%s: waiting jobs unreadable" % repo)
                continue
            if abs(group_seen - scan_seen) > 1e-6:
                unknown.append("%s: waiting jobs from another scan" % repo)
                continue
            if released_ts is not None and group_seen <= float(released_ts):
                # Measured before the host's last release: never a wake.
                continue
            if any(job <= labels for labels in served):
                due.append(dict(row, repo=repo))
    if due:
        row = min(due, key=lambda item: (
            resources.finite_float(item.get("oldest_ts")) or 0.0,
            str(item.get("repo")), str(item.get("labels"))))
        return {"state": "waiting", "repo": row.get("repo"),
                "labels": list(row.get("labels") or ()),
                "oldest_ts": resources.finite_float(row.get("oldest_ts"))}
    if unknown:
        return {"state": "unknown", "reason": unknown[0]}
    return {"state": "idle"}


class CiReservationError(ValueError):
    """#10634: fixed-motif refusal of CI reservation evidence.

    The message is a constant status motif, safe to publish in the adapter
    telemetry; it never carries an exception text, URL or secret.
    """


def ci_reservation_reason(exc):
    """Redacted fixed motif for a reservation evidence refusal (#10634)."""
    if isinstance(exc, CiReservationError):
        return str(exc)
    return 'CI reservation evidence unavailable'


def active_ci_label_reservations(events, *, now, ttl_s):
    """Return recent, unreleased CI request markers, grouped by lot and token.

    The caller must still establish repository and run visibility before using
    these as wake evidence. Event IDs order transitions; wall-clock timestamps
    are used only for the configured expiry, never to correlate GitHub runs.
    """
    from . import ci
    from .migrations import repo_key
    now = resources.finite_float(now)
    ttl_s = resources.finite_float(ttl_s)
    if now is None or ttl_s is None or ttl_s <= 0:
        raise CiReservationError('CI reservation window invalid')
    latest = {}
    for event in events:
        match = ci.REQUEST_RE.match((event.get('note') or '').strip())
        if not match:
            continue
        event_id, item_id = event.get('id'), event.get('work_item_id')
        timestamp = resources.finite_float(event.get('created_ts'))
        if (type(event_id) is not int or event_id < 1 or type(item_id) is not int
                or item_id < 1 or timestamp is None or timestamp > now):
            raise CiReservationError('CI reservation event invalid')
        marker = match.groupdict()
        marker['repo'] = repo_key(marker.get('repo') or '')
        marker.update(id=event_id, work_item_id=item_id, ts=timestamp)
        # A dispatch watermark refers to workflow_dispatch runs, not PR runs.
        marker['dispatch'] = (marker['state'] == 'applied' and
                              ': workflow dispatch intent:' in event['note'])
        marker['workflows'] = (event['note'].split(': workflow dispatch intent:', 1)[1].strip()
                               if marker['dispatch'] else '')
        marker['seen'] = int(marker['seen']) if marker['seen'] is not None else None
        key = (item_id, marker['token'])
        if key not in latest or event_id > latest[key]['id']:
            latest[key] = marker
    return [marker for marker in latest.values()
            if marker['state'] in ('reserve', 'applied') and now - marker['ts'] < ttl_s]


def ci_reservation_unmaterialized(marker, runs):
    """Keep a request pending until its matching composition has a visible run.

    The caller supplies runs already restricted to the request's repository,
    pull request, SHA and base. A reservation without an applied watermark
    cannot be correlated to a run and remains pending until expiry.
    """
    from . import ci
    return marker['state'] != 'applied' or not ci._materialized(marker, runs)


def ci_reservation_snapshot(db, cfg, *, now, ttl_s):
    """Read recent request markers and resolve their lots' repositories.

    #10634: a legitimate package request carries its repository in the marker
    before its mirror ticket (`issue_ref`) exists, so a worker configuration
    without `github.projects` can still resolve it. The lot metadata remains
    the fallback for older markers; a missing or conflicting repository is
    refused with a fixed motif, never guessed.
    """
    from . import work
    from .migrations import repo_key
    ttl = resources.finite_float(ttl_s)
    instant = resources.finite_float(now)
    if instant is None or ttl is None or ttl <= 0:
        raise CiReservationError('CI reservation window invalid')
    domain = storage.of(db).work
    events = domain.events_noted('ci-label ', instant - ttl)
    markers = active_ci_label_reservations(events, now=instant, ttl_s=ttl)
    repos = {}
    for item_id in {marker['work_item_id'] for marker in markers}:
        item = domain.get(item_id)
        if not item:
            raise CiReservationError('CI reservation lot missing')
        lot_repo = ''
        try:
            lot_repo = repo_key(work.lot_repository(item, cfg))
        except work.WorkError:
            lot_repo = ''
        marked = {repo_key(marker.get('repo')) for marker in markers
                  if marker['work_item_id'] == item_id and marker.get('repo')}
        if len(marked) > 1:
            raise CiReservationError('CI reservation repository ambiguous')
        marker_repo = next(iter(marked), '')
        if marker_repo and lot_repo and marker_repo != lot_repo:
            raise CiReservationError('CI reservation repository ambiguous')
        repo = marker_repo or lot_repo
        if not repo:
            raise CiReservationError('CI reservation repository unresolved')
        repos[item_id] = repo
    return markers, repos


def ci_reservation_pr_runs(read, repo, marker, branch):
    """Read visible PR runs for a request using the existing CI correlation."""
    from . import ci
    if not branch:
        raise CiReservationError('CI reservation branch missing')
    readable, _carried = ci._pr_request_runs(
        read, repo, int(marker['pr']), marker['sha'], branch)
    # A run whose title cannot be read has no provable base. It may suppress
    # a duplicate request, but cannot prove this reservation materialized for
    # a halt: it could belong to a different composition on the same head.
    return [(ci._run_id(row['row']), row['mode']) for row in readable
            if row['base'] == marker['base']]


def ci_reservation_dispatch_runs(read, repo, marker, branch):
    """Prove each selected workflow has a run newer than the dispatch watermark."""
    from . import ci
    workflows = [value.strip() for value in marker['workflows'].split(',')]
    if not branch or not workflows or any(not value for value in workflows):
        raise CiReservationError('CI dispatch scope missing')
    rows = ci._runs_of(read, repo, sha=marker['sha'], branch=branch,
                       event='workflow_dispatch', workflows=tuple(workflows))
    visible = {ci.workflow_of(row.get('path')) for row in rows
               if ci._run_id(row) > marker['seen']}
    return set(workflows) <= visible


def ci_reservation_waiting(markers, repos, host_repos, runs_for):
    """Find a pending request for a repository served by this host.

    `repos` maps each lot to its resolved repository. `runs_for` must return
    only runs matching the marker's repository and composition. Missing
    resolution or an unreadable run listing raises, so callers can fail closed.
    """
    for marker in markers:
        repo = repos[marker['work_item_id']]
        if not repo:
            raise CiReservationError('CI reservation repository unresolved')
        if repo not in host_repos:
            continue
        # A reserve has no watermark with which a run can be correlated.
        # Keep it waiting even if GitHub is unavailable, without an I/O call.
        if marker['state'] != 'applied' or marker.get('seen') is None:
            return {'state': 'waiting', 'repo': repo, 'labels': [],
                    'oldest_ts': marker['ts']}
        runs = runs_for(repo, marker)
        pending = (not runs if marker.get('dispatch')
                   else ci_reservation_unmaterialized(marker, runs))
        if pending:
            return {'state': 'waiting', 'repo': repo, 'labels': [],
                    'oldest_ts': marker['ts']}
    return None


def ci_reservation_observe(db, cfg, host, read, *, now, ttl_s):
    """Prepare reservation evidence before entering the controller transaction.

    The returned journal snapshot must be checked again under the decision
    gate: GitHub reads can take long enough for another request to be written.
    """
    markers, repos = ci_reservation_snapshot(db, cfg, now=now, ttl_s=ttl_s)
    store = storage.of(db)
    host_repos = {row.get('repo') for row in store.ci.all_runners()
                  if _host_runner(row, host)}
    branches = {marker['work_item_id']: (store.work.get(marker['work_item_id']) or {}).get('branch')
                for marker in markers}

    def runs_for(repo, marker):
        if marker.get('dispatch'):
            return ci_reservation_dispatch_runs(read, repo, marker, branches[marker['work_item_id']])
        return ci_reservation_pr_runs(read, repo, marker, branches[marker['work_item_id']])

    try:
        waiting = ci_reservation_waiting(markers, repos, host_repos, runs_for)
    except CiReservationError:
        raise
    except Exception:  # noqa: BLE001 - GitHub/read doubt, redacted fixed motif
        raise CiReservationError('CI reservation GitHub evidence unavailable') from None
    return {'markers': markers, 'repos': repos, 'branches': branches, 'host_repos': host_repos,
            'waiting': waiting}


def ci_reservation_validate(db, cfg, host, observation, *, now, ttl_s):
    """Reject evidence if its journal, repository or runner scope changed."""
    markers, repos = ci_reservation_snapshot(db, cfg, now=now, ttl_s=ttl_s)
    store = storage.of(db)
    branches = {marker['work_item_id']: (store.work.get(marker['work_item_id']) or {}).get('branch')
                for marker in markers}
    runners = store.ci.all_runners()
    host_repos = {row.get('repo') for row in runners if _host_runner(row, host)}
    if (markers != observation['markers'] or repos != observation['repos']
            or branches != observation['branches']
            or host_repos != observation['host_repos']):
        raise CiReservationError('CI reservation evidence changed')
    return observation['waiting']


def ci_wake_evidence(db, host, *, now, released_ts=None, after=None):
    """#8031: read the measured CI queue and decide for `host`.

    Read-only and never fatal to the caller: an error is `unknown` (no wake,
    no stop), not an exception. A storage backend without the CI domain (the
    mediated executor) is `inert`: the local adapter and scanner always read
    the real one, and a missing domain must not block every host life-cycle.

    Capacity row, scan stamp and waiting groups come from **one** storage
    query (`wake_queue`), hence one snapshot: a concurrent `observe_queue_wait`
    cannot pair one generation's timestamps with another's groups.
    """
    try:
        store = storage.of(db)
        ci = getattr(store, "ci", None)
        if ci is None:
            return {"state": "inert"}
        rows = ci.wake_queue()
        waiting = [{"repo": row.get("repo"), "labels": row.get("labels"),
                    "oldest_ts": row.get("wait_oldest_ts"),
                    "queued": row.get("wait_queued"),
                    "seen_ts": row.get("group_seen_ts")}
                   for row in rows if row.get("labels") is not None]
        return ci_wake(host, ci.all_runners(), rows, waiting,
                       now=now, released_ts=released_ts, after=after)
    except Exception as exc:  # noqa: BLE001 - doubt, never a crash
        return {"state": "unknown", "reason": "CI queue unreadable (%s)"
                % type(exc).__name__}


def ci_runner_activity(db, host, *, now, fresh_s=CI_WAKE_FRESH_S, after=None):
    """#8422: measured rest and return of a CI host's registered runners.

    Read-only and never fatal: an unreadable domain is `unknown` (doubt, never
    a stop or a return). A host with no measured runner is `inert` (a non-CI
    host, or a fleet never enrolled): the adapter requires `ok` for a `kind:
    ci` target, so inert never proves anything.

    * `busy` lists the runners a job still occupies; a stop is refused while
      one exists.
    * `last_busy_ts` is the last scan that saw any runner busy (the value
      survives the job's end, unlike `busy_since`). A stop needs it older than
      the quiet bound.
    * `online` is true when **every** registered runner of the host is
      connected. A CI host has no host reading nor probe agent; that reading,
      made after the power-on (`after`), is its return proof. An offline slot
      keeps the return open: the runner service of the VM is not back.
    * `state_seen_ts` dates `online` and `last_busy_ts`, in the same statement
      as `seen_ts`; it must equal `seen_ts`. A veilleur N-1 refreshes
      `seen_ts` without writing those facts, so the gap is doubt (never a
      return or a rest proof), like 0603's `wait_seen_at` for the wake queue.
    * `seen_ts` freshness bounds every fact: a reading older than `fresh_s` is
      `unknown`, never a silent idle or online.
    """
    try:
        store = storage.of(db)
        ci = getattr(store, "ci", None)
        if ci is None:
            return {"state": "inert"}
        rows = [row for row in ci.all_runners() if _host_runner(row, host)]
    except Exception as exc:  # noqa: BLE001 - doubt, never a crash
        return {"state": "unknown",
                "reason": "CI runners unreadable (%s)" % type(exc).__name__}
    if not rows:
        return {"state": "inert"}
    if any(row.get("seen_ts") is None or row.get("state_seen_ts") is None
           or float(row["state_seen_ts"]) != float(row["seen_ts"])
           for row in rows):
        return {"state": "unknown",
                "reason": "CI runner state not dated by this scan"}
    if any(now - float(row["state_seen_ts"]) > fresh_s for row in rows):
        return {"state": "unknown", "reason": "CI runner reading stale"}
    if after is not None and any(float(row["state_seen_ts"]) <= float(after)
                                 for row in rows):
        return {"state": "stale",
                "reason": "CI runners not measured since the wake"}
    busy = sorted(str(row.get("name") or "?") for row in rows if row.get("busy"))
    last_busy = max((float(row["last_busy_ts"]) for row in rows
                     if row.get("last_busy_ts") is not None), default=None)
    return {"state": "ok", "runners": len(rows),
            "online": all(bool(row.get("online")) for row in rows),
            "busy": busy, "last_busy_ts": last_busy}


def _author_busy(row, held=()):
    """#9696: the agent is working now, whatever its lot: a turn, a running
    status, or a lease on a lot that still asks work from its holder. Same
    rule as `host_idle.snapshot` (#8536): a runner's lease lives between
    turns, and a lease on a `qa`/`validated`/`blocked`/`waiting_human` lot
    reserves nothing. #10763: a lease whose session lot is parked under an
    active hold reserves nothing either, like `project`'s lot lease."""
    session = row.get("session_work_item")
    try:
        parked_session = session is not None and int(session) in held
    except (TypeError, ValueError):
        parked_session = False
    return bool(row.get("turn_started_ts")
                or row.get("status") in ("running", "working")
                or (row.get("lease_live")
                    and row.get("session_lot_state") in lifecycle.ACTIVE
                    and not parked_session))


def due_without_parked(due, parked):
    """#10763: the per-agent due map without the lots parked under a hold.

    The runner's own resume queue (`lot_sessions.actionable`) already reads
    holds, but its SQL heuristic and `planned_waits.active_holds` can differ
    (a plain assignee note, a pilot hold). The host retention and wake
    decisions use the one hold reading, so a parked lot never holds a drain
    nor wakes a host. `None` (unreadable per-lot view) stays doubt."""
    if due is None or not parked:
        return due
    out = {}
    for name, ids in due.items():
        if ids is None:
            out[name] = None
            continue
        try:
            out[name] = {int(ident) for ident in ids} - parked
        except (TypeError, ValueError):
            out[name] = ids
    return out


def author_due_lots(store, listing, host):
    """#9696: per placed agent of `host`, the ids of the lots that still owe
    it a gesture, read by `lot_sessions.actionable` (the runner's own resume
    queue: `intake`/`build`, or `qa` with a freeze or a fix due; neither
    dated later, waiting on a decision, an open blocking lot, a `hold:` note
    nor a future wake). An agent whose reading fails maps to None: doubt,
    all its open lots hold the drain."""
    out = {}
    for row in listing or ():
        name = row.get("name")
        if row.get("host") != host or not name:
            continue
        try:
            out[name] = {int(lot["id"]) for lot in store.lot_sessions.actionable(name)
                         if lot.get("id") is not None}
        except Exception:  # noqa: BLE001 - doubt, never a crash
            out[name] = None
    return out


def due_map(store, listing, host):
    """#9718: the per-lot due map of a host, read only when it can matter.

    `author_due_lots` reads the runner resume queue per placed agent. A host
    whose aggregate `actionable_lots` are all zero takes the same decision
    with an empty map (fallback to that zero), so the expensive per-lot read
    is skipped on a quiet pass. Doubt from the per-lot read only makes a
    difference when the aggregate saw work; a drain is then held by
    `release_check` before this point."""
    for row in listing or ():
        if row.get("host") == host and row.get("actionable_lots"):
            return author_due_lots(store, listing, host)
    return {}


#9961: the drain window `release_check` reads when the caller names none,
# the bureau's usual `--for 2h`.
DRAIN_WINDOW_S = 7200


def drain_wake_until(now, duration, idle_after_s):
    """#9961: the last instant a scheduled wake still ends the drain window:
    the requested duration (`DRAIN_WINDOW_S` without one) plus the quiet
    interval the host must hold before it can rest."""
    return now + float(duration or DRAIN_WINDOW_S) + float(idle_after_s)


def release_check(host, listing, lots, *, controls, holds, due=None,
                  wake_until=None, frozen=None, now=None, held_lots=()):
    """#7874: the R1 entry guard of deploy/vm-adapter, read before a drain.

    `blockers` are the open lots assigned to an agent placed on `host` (its
    registry row, elected roles excepted) that still owe a gesture of that
    agent: each one must be finished or moved first, or the adapter's
    `wake_due` asks for the return at its first pass. #9696: `due` maps a
    placed agent to the ids of its lots with author work due
    (`author_due_lots`); a lot outside it (`validated` waiting for its
    packet, an external wait, a dependency) is listed in `waiting` and does
    not hold the drain, unless its agent is working now (`_author_busy`).
    Without `due`, or for an agent mapped to None, every open lot holds.
    #9961: with `wake_until` (`drain_wake_until`), a lot whose `wake_ts`
    falls before it holds the drain even when it waits on someone else: the
    `host_idle.wake_holds` rule turns the host busy and `wake_due` brings it
    back inside the window. Its entry carries `wake_ts`.
    #10759: a due wake deferred by an open human gate (`frozen`, mapping or
    set from `planned_waits.frozen_wakes`) no longer holds the drain or
    counts as a blocker; the lot is reported as waiting with its gate. Every
    other past or near wake keeps the #9961 rule, as does an unreadable gate
    (the caller then passes no frozen id). The shared 24 h ceiling
    (`planned_waits.frozen_beyond`) is checked against `wake_until`: a
    backstop falling inside the drain window keeps the ordinary wake hold.
    #10763: a lot in `held_lots` (under an active hold, `host_idle.held_lots`)
    is parked; its scheduled wake, its due gesture and a lease on it do not
    hold the drain, only a turn in progress or a running status does. #10759
    real wakes stay: a live claim, a backstop inside the window or a frozen
    gate all keep the 24 h/wake rule; parked lots still subtract their proven
    contribution from the aggregate fallback of `return_targets`.
    # Only quiesced (frozen or parked) wakes that actually contribute to
    `actionable_lots` (`planned_waits.actionable_contribution`) are subtracted
    from the aggregate fallback of `return_targets`.
    `return_targets` names the placed agents whose pending work would wake the
    host right away, read as if `host` were already draining (the branch that
    decided the R1 return of 19/11). Read only; the adapter is unchanged."""
    from . import planned_waits
    now = time.time() if now is None else float(now)
    raw_parked = {int(ident) for ident in (held_lots or ())
                  if str(ident).lstrip('-').isdigit()}
    parked = host_idle.parked_lots(lots, raw_parked, now=now,
                                   horizon=wake_until)
    due = due_without_parked(due, parked)
    placed = {row.get("name"): row for row in listing or ()
              if row.get("host") == host and row.get("releve") not in ("election", "preference")
              and row.get("mode") in (None, "execute")}
    def frozen_gate(ident):
        if not frozen or ident is None or isinstance(ident, bool):
            return None
        try:
            key = int(ident)
        except (TypeError, ValueError):
            return None
        if hasattr(frozen, "get"):
            return frozen.get(key) or None
        return True if key in frozen else None
    blockers, waiting = [], []
    frozen_actions = {}
    for lot in lots or ():
        row = placed.get(lot.get("assignee"))
        if row is None or lot.get("state") in host_idle.DONE:
            continue
        ident = None
        try:
            ident = int(lot["id"]) if lot.get("id") is not None else None
        except (TypeError, ValueError):
            ident = None
        owed = None if due is None else due.get(lot.get("assignee"))
        parked_lot = ident is not None and ident in parked
        woken = wake_until is not None and host_idle.wake_holds(lot, wake_until)
        gate = frozen_gate(ident) if woken else None
        if gate is not None and not planned_waits.frozen_beyond(lot, wake_until):
            # The 24 h backstop falls inside the drain window: the deferred
            # wake would deliver before the host could rest (#9961 holds).
            gate = None
        if gate is not None:
            woken = False
        if parked_lot:
            woken = False
        if ((parked_lot or gate is not None)
                and planned_waits.actionable_contribution(lot, now=now)):
            frozen_actions[lot.get("assignee")] = frozen_actions.get(lot.get("assignee"), 0) + 1
        busy = _author_busy(row, parked)
        holds_drain = (busy if parked_lot else
                       (owed is None or woken or busy
                        or (ident is not None and ident in owed)))
        entry = {"id": ident if ident is not None else lot.get("id"),
                 "state": lot.get("state"),
                 "assignee": lot.get("assignee"), "title": lot.get("title") or ""}
        if woken:
            entry["wake_ts"] = resources.finite_float(lot.get("wake_ts"))
        if gate is not None and not holds_drain:
            entry["frozen_gate"] = gate
        (blockers if holds_drain else waiting).append(entry)
    order = lambda lot: (str(lot["assignee"]), lot["id"] or 0)  # noqa: E731
    blockers.sort(key=order)
    waiting.sort(key=order)
    known = {h for row in listing or () for h in (row.get("admitted_hosts") or ())}
    control = dict((controls or {}).get(host) or {}, host=host, mode="draining", claims_open=False)
    wake = return_targets(control, listing, dict(controls or {}, **{host: control}),
                          known_hosts=known, holds={h: v for h, v in (holds or {}).items() if h != host},
                          due=due, frozen_actions=frozen_actions)
    return {"host": host, "ok": not blockers, "blockers": blockers, "waiting": waiting,
            "return_targets": wake}


def release_check_text(result):
    """#8384: the operator text of `release_check`, shared by the command and
    by the drain refusal (the two must name the same lots, word for word)."""
    host = result["host"]
    if result["ok"]:
        lines = ["%s : aucun lot d'agent placé ne doit de geste à son auteur" % host]
    else:
        lines = ["%s : %d lot(s) ouvert(s) d'agents placés, à finir ou déplacer "
                 "avant la vidange :" % (host, len(result["blockers"]))]
        for lot in result["blockers"]:
            lines.append("  #%s %-10s %-20s %s" % (lot["id"], lot["state"],
                                                   lot["assignee"], lot["title"][:70]))
            if lot.get("wake_ts") is not None:
                lines.append("    réveil programmé %s dans la fenêtre : choisir une "
                             "fenêtre après ce réveil ou le déplacer (#9961)"
                             % time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(lot["wake_ts"])))
    plain_waiting = [lot for lot in result.get("waiting") or ()
                     if not lot.get("frozen_gate")]
    if plain_waiting:
        lines.append("en attente d'autrui, sans retenue (#9696) : %s"
                     % ", ".join("#%s %s" % (lot["id"], lot["state"])
                                 for lot in plain_waiting))
    deferred = [lot for lot in result.get("waiting") or ()
                if lot.get("frozen_gate")]
    if deferred:
        lines.append("réveil différé par une porte humaine (#8285, #10759) : %s"
                     % ", ".join("#%s %s" % (lot["id"], lot["state"])
                                 for lot in deferred))
    if result["return_targets"]:
        lines.append("réveil immédiat (return_targets) : %s"
                     % ", ".join(result["return_targets"]))
    return "\n".join(lines)


def _scanner_hook(cfg, canons, host):
    """#8443: the hook of `host` as its own release scanner reads it.

    Only the runner of a host starts its automatic withdrawal (`once`,
    `local_host`), with its own configuration. For its own host a reader
    uses `hook_for` unchanged. For another host, the mesh-wide
    `lifecycle_hook` of the reader's configuration says nothing: it makes the
    reader withdrawable, not the other host (the hub's notifier and the
    runner of AG2 must read AG1 alike). The Host card and an explicit
    `lifecycle_hooks[host]` entry are kept; the card is the shared
    declaration (vm-adapter README, #7656)."""
    own = host == (getattr(cfg, "host", None) or None)
    return hook_for(cfg, canons, host, global_hook=own)


def _auto_drain_due(cfg, db, canons, host, *, hook, control, listing, holds,
                    now, controls=None):
    """#8443: True when `_auto_drain` would withdraw `host` now or within
    `host_release_settle` (the hysteresis `idle_after_s` is reached).

    Same reads as `_auto_drain`: a fresh reading, the guarded idle
    projection, `auto_drain_blocker`. Any unreadable evidence is no drain
    (the scanner refuses it too), so it never closes the take."""
    if control is not None and control.get("mode") not in (None, "available"):
        return False
    reading = _fresh_reading(cfg, db, host, now=now)
    if reading is None:
        return False
    try:
        footprint = host_idle.snapshot(cfg, db, canons, {host: reading},
                                       now=now, listing=listing, guards=True,
                                       hosts=[host]).get(host)
    except Exception:  # noqa: BLE001 - the scanner refuses the drain as well
        return False
    if not footprint or footprint.get("unknown"):
        return False
    since = resources.finite_float(footprint.get("idle_since"))
    if since is None:
        return False
    margin = float(getattr(cfg, "host_release_settle", 60.0) or 0.0)
    # #8029: the footprint carries the rest it applied (shorter for an
    # exhausted roadmap), so the take closes on the same hysteresis.
    rest = resources.finite_float(footprint.get("idle_after_s"))
    if now - since < (float(cfg.idle_after_s) if rest is None else rest) - margin:
        return False
    if auto_drain_blocker(dict(footprint, state="idle"), control,
                          hook=hook, held=(holds or {}).get(host)) is not None:
        return False
    # #10935/#11098: a held governance role without a successor elsewhere (or,
    # at mesh rest, a stopped/idle-drained burst candidate with a lifecycle
    # hook) is no automatic withdrawal due either: the scanner would refuse it
    # too.
    if governance_drain_blocker(
            db, host, cfg=cfg, canons=canons, listing=listing, holds=holds,
            now=now) is not None:
        return False
    return unique_capacity_drain_blocker(
        db, host, listing=listing, canons=canons,
        controls=controls, holds=holds, now=now) is None


def adapter_lot_hosts(cfg, db, listing, *, canons, now=None):
    """#8384, #8443: hosts where L165 must not open a team lot now.

    A host with a lifecycle hook is closed to the automatic take only while
    a window is open or imminent, never permanently: a host woken by #8419
    for a startable lot must be able to take it, or it rests, is withdrawn
    again after `idle_after_s` and woken at the next pass (#8443). The
    windows are:

    * a drain in progress (`draining`, `lost`; also in `closed_hosts`,
      repeated here so the guard stands alone). A manual drain is the
      operator's announced window; the gate's own drain request (`ameesh
      guard drain`) closes the host through `closed_hosts`;
    * `returning` with claims closed: only its probe may claim, and giving
      it a lot would stop the health turn;
    * an automatic withdrawal whose hysteresis is reached (`_auto_drain_due`):
      the R1 v3 race of 27/11, a lot taken minutes before the withdrawal.

    The R1 entry guard of `host drain` (#8384) stays the protection of a
    manual window. Explicit assignment still places work; reviews and mail
    are unchanged. The hook is read as the host's own scanner reads it
    (`_scanner_hook`), so every runner and the notifier decide alike.

    Returns `{host: reason}`. An ambiguous hook (two Host cards) is a reason
    to refuse, never to guess; an unreadable control read is no extra host
    (the caller already read the same listing for `closed_hosts`).
    """
    now = time.time() if now is None else float(now)
    out = {}
    try:
        controls = {str(row["host"]): row
                    for row in storage.of(db).host_lifecycle.listing() or ()}
    except Exception:  # noqa: BLE001 - the caller's own control read decides
        controls = {}
    for host, control in controls.items():
        mode = control.get("mode")
        if mode in ("draining", "lost"):
            out[host] = "host window open (%s)" % mode
        elif mode == "returning" and not control.get("claims_open"):
            out[host] = "host returning with claims closed"
    holds = None
    for host in sorted({str(row.get("host")) for row in listing or ()
                        if row.get("host")}):
        if host in out:
            continue
        try:
            hook = _scanner_hook(cfg, canons, host)
        except ValueError:
            out[host] = "host lifecycle hook ambiguous"
            continue
        if not hook:
            continue
        if holds is None:
            try:
                holds = host_holds.live(db)
            except Exception:  # noqa: BLE001 - a held host is closed elsewhere
                holds = {}
        if _auto_drain_due(cfg, db, canons, host, hook=hook,
                           control=controls.get(host), listing=listing,
                           holds=holds, now=now, controls=controls):
            out[host] = "automatic withdrawal due"
    return out


def window_probe_agents(db):
    """#8384: `({identities}, erreur)` d'une fenêtre d'hôte ouverte.

    Ce sont les identités qu'une fenêtre fermée admet seules (retour fermé ou
    clôture L232b vivante). Elles ne reçoivent jamais de lot pris
    automatiquement, même si un appelant lit l'hôte comme ouvert (le tour de
    santé ou de passation doit rester libre). Même lecture que le #8072 du
    découpeur (`window_probes`).

    Une lecture en échec rend l'erreur, jamais un ensemble vide : la sonde
    d'une fenêtre peut se cacher derrière un fence illisible, et la prise
    automatique doit alors se fermer (le doute ne donne aucun lot)."""
    from .file_decoupage import window_probes
    return window_probes(db)


def _known_hosts(canons, listing):
    names = {row.get("host") for row in listing or () if row.get("host")}
    for canon in canons or ():
        names |= {getattr(card, "title", None) for card in getattr(canon, "hosts", ()) or ()}
    names.discard(None)
    return names


def _run_transition(cfg, api, canons, row, state, *, actor, runner=None,
                    clock=time.time):
    host, generation = row["host"], row["generation"]
    epoch = int(row.get("release_epoch") or 1)
    previous = row.get("hook_state")
    attempt = api.begin_transition(
        host, generation, state, release_epoch=epoch, actor=actor,
        stale_after=_attempt_bound(cfg),
        retry_after=float(cfg.host_release_retry))
    if attempt is None:
        return None
    command = hook_for(cfg, canons, host)
    if not command:
        return api.finish_transition(host, generation, state, release_epoch=epoch,
                                     actor=actor, detail={},
                                     error="no lifecycle hook")
    result = run_hook(cfg, command, state, host, generation=generation,
                      runner=runner, clock=clock)
    detail = {"command": result.get("command"), "code": result.get("code"),
              "duration_s": round(float(result.get("duration_s") or 0.0), 3),
              "previous_hook_state": previous,
              "stdout": result.get("stdout"), "stderr": result.get("stderr")}
    if result.get("code") == ADAPTER_WAIT_CODE:
        # #5932: the adapter queued the transition; its worker will journal the
        # completion. Do not acknowledge, do not fail, and never reopen: only
        # the explicit wait is recorded. stdout/stderr stay out of the event.
        return api.wait_transition(
            host, generation, state, release_epoch=epoch, actor=actor,
            detail={"command": result.get("command"),
                    "code": result.get("code"),
                    "duration_s": detail["duration_s"],
                    "previous_hook_state": previous})
    error = None if result.get("ok") else hook_error(result)
    return api.finish_transition(host, generation, state, release_epoch=epoch,
                                 actor=actor, detail=detail, error=error)


def _busy_sample_ok(cfg, api, db, row, *, now):
    """After a `busy` acknowledgement, which reading allows claims to reopen?

    The `busy` journal must be newer than *every* `idle-drained` entry of the
    host, whatever its generation or epoch: a stale hook that released the
    host after a busy acknowledgement still counts. A host that was actually
    released also needs a reading after that `busy` acknowledgement (the VM
    booted); a merely draining host requires a fresh post-ack reading too.
    A migrated `busy` (never released, no journal) is its own proof."""
    requested = resources.finite_float(row.get("requested_ts"))
    released_ts = resources.finite_float(row.get("released_ts"))
    journal = api.transition_journal(row["host"])
    busy = [item for item in journal if item.get("state") == "busy"]
    released = [item for item in journal if item.get("state") == "idle-drained"]
    latest_busy_ts = max((float(item.get("created_ts") or 0) for item in busy),
                         default=None)
    latest_release_ts = max((float(item.get("created_ts") or 0) for item in released),
                            default=None)
    legacy = (row.get("hook_state") == "busy" and released_ts is None
              and latest_busy_ts is None and latest_release_ts is None)
    if latest_release_ts is not None:
        if latest_busy_ts is None or latest_busy_ts <= latest_release_ts:
            return None
        after = latest_busy_ts
    elif released_ts is not None:
        # released but no journal (edge): the busy must postdate the release
        if latest_busy_ts is None or latest_busy_ts < released_ts:
            return None
        after = max(latest_busy_ts, released_ts)
    elif latest_busy_ts is not None:
        after = latest_busy_ts
    elif legacy:
        after = requested
    else:
        return None
    return _fresh_reading(cfg, db, row["host"], now=now, after=after)


def _draining_acknowledged(api, row):
    """#7913: was `draining` acknowledged for this withdrawal (generation)?"""
    return any(item.get("state") == "draining"
               and item.get("generation") == row.get("generation")
               for item in api.transition_journal(row["host"]))


def _advance(cfg, api, db, row, *, controls, listing, canons, canon_unknown,
             holds, known, actor, runner, now, clock, startable=()):
    """One transition decision for a controlled host. Returns a short reason."""
    host = row["host"]
    mode = row.get("mode")
    if canon_unknown:
        # A configured canon did not load: its Host card may declare the only
        # hook. Never open a claim or emit a release without knowing it.
        return "canon unreadable"
    try:
        hook = hook_for(cfg, canons, host)
    except ValueError:
        return "hook configuration ambiguous"
    if not hook:
        # No adapter: keep the historical L232e behaviour. A return opened by
        # an operator still reopens claims; nothing is released.
        if mode == "returning" and not row.get("claims_open"):
            # No adapter: a first drain (or a migrated row) has hook_state
            # NULL; there is no `busy` answer to wait for.
            api.open_claims(host, row["generation"], require_busy=False,
                            release_epoch=row.get("release_epoch"),
                            attempt_stale_after=_attempt_bound(cfg))
        return "no hook"
    if mode == "returning":
        if row.get("claims_open"):
            return "returning"
        if row.get("hook_state") == "busy":
            if _busy_sample_ok(cfg, api, db, row, now=now):
                api.open_claims(host, row["generation"],
                                release_epoch=row.get("release_epoch"),
                                attempt_stale_after=_attempt_bound(cfg))
                return "claims open"
            return "waiting for a fresh reading"
        _run_transition(cfg, api, canons, row, "busy", actor=actor,
                        runner=runner, clock=clock)
        return "busy"

    # mode == draining
    if row.get("claims_open"):
        # A hook configured after the drain (or a late canon read): close the
        # durable gate before asking the adapter for `draining`.
        if not api.close_claims(host, row["generation"], row["release_epoch"]):
            return "claims already closed"
        row = api.get(host) or row
    released = row.get("release_state") == "idle-drained"
    # #8031: the measured CI queue is a wake cause and a stop blocker for the
    # host whose registered runners serve the waiting labels. Read here, once,
    # so the return decision and the stop proof see the same evidence.
    ci = ci_wake_evidence(db, host, now=now,
                          released_ts=resources.finite_float(row.get("released_ts")))
    #: #8537: same read once for the return decision and the stop proof.
    prevalidation = prevalidation_wake_evidence(cfg, db, host, now=now,
                                                canons=canons)
    # #9718: the return decision reads the same per-lot due map as the drain
    # guard. The aggregate `actionable_lots` counts lots that do not owe the
    # agent a gesture, and waking on them cancels an accepted drain.
    due = due_map(storage.of(db), listing, host)
    from . import host_priority
    placement = host_priority.priority(
        None, db=db, cfg=cfg, canons=canons, listing=listing, hosts=known,
        now=now)
    targets = return_targets(row, listing, controls, known_hosts=known,
                             holds=holds, startable=startable, due=due,
                             governance=placement["governance"],
                             burst=placement["burst"],
                             loads=placement["loads"])
    # #10053: a dated manual drain is an operator window, like the ordinary
    # mail rule of #8129. The two capacity causes a packet can create -- a CI
    # job waiting on this host's runners, a prevalidation demand on its freeze
    # -- wait for the announced return instead of cancelling the window. The
    # scheduled return itself (`return_at` falls due) and every other cause
    # (due work, urgent mail, pending prompt, restart) still wake the host; an
    # automatic drain keeps waking on all of them.
    manual_window = _dated_manual_drain(row)
    # #10765: une intention de retour automatique du scanner dont toutes les
    # causes ont disparu (prévalidation expirée, file CI vidée, plus de
    # travail dû) ne doit pas rester collée : elle réveillerait un hôte burst
    # éteint pour rien et ferait lire sa preuve d'arrêt comme douteuse au
    # staging. Les intentions posées par l'adaptateur VM (role élu à relever,
    # échéance de réveil planifiée) portent des causes que ce scanner ne voit
    # pas : il ne les retire jamais.
    if (released
            and row.get("return_requested_ts") is not None
            and row.get("return_requested_automatic")
            and row.get("return_requested_by") != "vm-adapter"
            and not targets
            and ci.get("state") in ("idle", "inert")
            and prevalidation.get("state") in ("idle", "inert")):
        withdraw = getattr(api, "withdraw_automatic_return", None)
        if withdraw is not None:
            dropped = withdraw(
                host, generation=row.get("generation"),
                release_epoch=row.get("release_epoch"), actor=actor,
                reason="automatic return cause gone")
            if isinstance(dropped, dict):
                row = api.get(host) or row
    need_return = (targets
                   or row.get("return_requested_ts") is not None
                   or (not manual_window and ci.get("state") == "waiting")
                   or (not manual_window
                       and prevalidation.get("state") == "waiting"))
    if need_return and row.get("return_requested_ts") is None:
        # #9718: the automatic cancels the drain too, so it is journaled with
        # the same event as an operator return: who cancelled, and why. The
        # storage writes it once, when the intent first appears; a later pass
        # keeps that trace and does not touch the row again.
        causes = []
        if targets:
            causes.append("work due: " + ", ".join(targets))
        if ci.get("state") == "waiting" and not manual_window:
            causes.append("CI queue waiting")
        if prevalidation.get("state") == "waiting" and not manual_window:
            causes.append("prevalidation waiting")
        requested = api.note_return_request(
            host, actor=actor,
            reason="; ".join(causes) or "return requested",
            automatic=True,
            # #10174: the causes above were computed on this snapshot. If an
            # operator converts the automatic drain meanwhile, the intent no
            # longer applies; the storage CAS refuses it and this pass stands
            # down instead of replaying `busy` on the manual window.
            expect_generation=row.get("generation"),
            expect_release_epoch=row.get("release_epoch"),
            expect_automatic=bool(row.get("automatic")))
        if requested is None:
            return "control moved"
    reading = _fresh_reading(cfg, db, host, now=now,
                             after=row.get("requested_ts"))
    footprint = _host_footprint(cfg, db, canons, host, reading, listing,
                                controls, now)
    runs_known, runs_count, _runs_source = runs_evidence(footprint)
    if released:
        # #10053: `idle-drained` is the adapter's proof that the host is
        # stopped; the A reading then necessarily goes stale (and a lending
        # host's `runs_interface: guest` can no longer produce a fresh count).
        # `not runs_known` used to ask for `busy` right after the stop and the
        # adapter powered the VM back on (AG1, 08/12 15:45:57Z: busy 3 s after
        # the idle-drained acknowledgement). The zero-runs proof was taken
        # before the halt; after it, only a *measured* positive count wakes
        # the host, or a fresh reading whose runs stay unreadable (the host is
        # up again: doubt). A missing reading is the expected stopped state,
        # not a wake cause.
        runs_wake = (runs_count or 0) > 0 if runs_known else reading is not None
        if need_return or runs_wake:
            _run_transition(cfg, api, canons, row, "busy", actor=actor,
                            runner=runner, clock=clock)
            return "busy"
        return "idle-drained"
    if row.get("hook_state") == "draining":
        if need_return:
            _run_transition(cfg, api, canons, row, "busy", actor=actor,
                            runner=runner, clock=clock)
            return "busy"
        if not _draining_acknowledged(api, row):
            # #7913: this `draining` was acknowledged by an earlier generation
            # (a return reopened without any `busy` answer, e.g. no adapter
            # then). It says nothing of this withdrawal: resync with `busy`
            # first, then `draining`, before any `idle-drained`. The resync
            # keeps the release state, so it never reads as a return.
            _run_transition(cfg, api, canons, row, "busy", actor=actor,
                            runner=runner, clock=clock)
            return "busy"
        from . import release_progress
        try:
            release_roles, _ = release_progress.due_roles(
                cfg, db, now=now, horizon=max(float(cfg.idle_after_s), 600.0))
        except Exception:
            release_roles = ()
        # #9921: do not declare `idle-drained` while a staging sequence is
        # running; the adapter would refuse the halt at effect time anyway,
        # and the next pass declares it once the sequence is over.
        from . import staging_watch
        staging = staging_watch.active_run(db)
        blocker = release_blocker(row, listing, reading,
                                  footprint=footprint, cfg=cfg, now=now, ci=ci,
                                  prevalidation=prevalidation,
                                  release_roles=release_roles,
                                  staging=staging)
        if blocker is not None:
            return blocker
        _run_transition(cfg, api, canons, row, "idle-drained", actor=actor,
                        runner=runner, clock=clock)
        return "idle-drained"
    if row.get("hook_state") == "busy":
        if row.get("release_state") == "busy":
            # A busy acknowledgement for a return (idle-drained host woken for
            # work or for declared runs): reopen claims once a fresh reading
            # proves the host is back.
            if _busy_sample_ok(cfg, api, db, row, now=now):
                api.reopen_return(host, generation=row["generation"],
                                  release_epoch=row["release_epoch"], actor=actor,
                                  attempt_stale_after=_attempt_bound(cfg))
                return "returning"
            return "waiting for a fresh reading"
        # A new withdrawal: busy is where we start, draining is the next step.
        _run_transition(cfg, api, canons, row, "draining", actor=actor,
                        runner=runner, clock=clock)
        return "draining"
    if row.get("hook_state") == "idle-drained":
        # A stale release state on a host that is publishing again: restore
        # the non-evictable state before anything else.
        _run_transition(cfg, api, canons, row, "busy", actor=actor,
                        runner=runner, clock=clock)
        return "busy"
    # legacy row without an acknowledged state
    _run_transition(cfg, api, canons, row, "draining", actor=actor,
                    runner=runner, clock=clock)
    return "draining"


def _staging_hold(db):
    """#10031: live staging activity also forbids the automatic drain.

    #9921 already refuses the halt and the halt intent while a sequence holds
    the mesh. The withdrawal start must be refused too: it closes the host's
    claims, and started in the middle of the rolling restart it keeps the
    restarted runner from taking its lease back. The sequence then rolls back
    a healthy restart (AG2, 08/12 05:05Z: a runner restarted, read itself
    idle, and closed the host's claims eleven seconds later). The hold covers
    the request before the first sequence snapshot as well: a drain opened
    while the executor prepares leaves the host merely `draining`, which
    `staging-off` does not report, so the sequence keeps it and hits the same
    closed claims. Unreadable staging history is doubt and never authorizes
    the drain, exactly as for the halt.
    """
    from . import staging_watch
    return (staging_watch.refusal_text(staging_watch.active_run(db))
            or staging_watch.request_refusal_text(
                staging_watch.active_request(db)))


def _auto_drain(cfg, api, db, host, *, owner, listing, canons, holds, controls,
                actor, now, runner, clock):
    control = controls.get(host)
    if control is not None and control.get("mode") not in (None, "available"):
        api.note_release_blocked(host, owner=owner)
        return None
    if control is not None and control.get("release_state") == "idle-drained":
        # A stale release state on a host that publishes again: make it
        # non-evictable before any new withdrawal.
        api.note_release_blocked(host, owner=owner)
        _run_transition(cfg, api, canons, control, "busy", actor=actor,
                        runner=runner, clock=clock)
        return None
    if holds.get(host):
        api.note_release_blocked(host, owner=owner)
        return None
    staging = _staging_hold(db)
    if staging:
        api.note_release_blocked(host, owner=owner, reason=staging)
        return None
    try:
        hook = hook_for(cfg, canons, host)
    except ValueError:
        return None
    if not hook:
        api.note_release_blocked(host, owner=owner)
        return None
    reading = _fresh_reading(cfg, db, host, now=now)
    if reading is None:
        return None
    try:
        # #5914: explicit baseline cards never lift the elected-role guard.
        footprints = host_idle.snapshot(cfg, db, canons, {host: reading},
                                        now=now, listing=listing, guards=True)
    except Exception:
        return None
    footprint = footprints.get(host)
    blocker = auto_drain_blocker(footprint, control, hook=hook,
                                 held=holds.get(host))
    if blocker is not None:
        if blocker.startswith("declared runs unknown"):
            _known, _runs, source = runs_evidence(footprint)
            api.note_release_blocked(host, owner=owner, reason=blocker,
                                     source=source)
        else:
            api.note_release_blocked(host, owner=owner)
        return None
    # #10935/#11098: never withdraw the last candidate of a governance role;
    # at mesh rest a wakeable stopped/idle-drained burst candidate suffices.
    governance = governance_drain_blocker(
        db, host, cfg=cfg, canons=canons, listing=listing, controls=controls,
        holds=holds, now=now)
    if governance is not None:
        api.note_release_blocked(host, owner=owner, reason=governance,
                                 source="governance")
        return None
    unique = unique_capacity_drain_blocker(
        db, host, listing=listing, canons=canons,
        controls=controls, holds=holds, now=now)
    if unique is not None:
        api.note_release_blocked(host, owner=owner, reason=unique,
                                 source="unique-capacity")
        return None
    api.note_release_blocked(host, owner=owner)
    # #8553 (B de cx2): a declared lending host proves its guest shell and
    # jobs from its own reading; the storage gate also applies that proof when
    # a reading carries the measure, even if this host is not declared.
    interface, _origin = host_idle.runs_interface(cfg, canons, host)
    guest_lending = interface in (host_idle.RUNS_GUEST, host_idle.RUNS_LENDING)
    try:
        row = api.drain(host, actor=actor, automatic=True, close_claims=True,
                        critical=host_lifecycle.critical_names(cfg, db),
                        guest_lending=guest_lending,
                        guest_evidence_age_s=host_lifecycle.staleness_s(
                            getattr(cfg, 'resource_interval', None)))
    except Exception:
        return None
    controls[host] = row
    # Emit the draining acknowledgement now; a failure keeps claims closed.
    # #7913: a `draining` inherited from an earlier generation is resynced
    # with `busy` first; the scanner then sends `draining`, claims closed.
    first = "draining"
    if row.get("hook_state") == "draining" and not _draining_acknowledged(api, row):
        first = "busy"
    _run_transition(cfg, api, canons, row, first, actor=actor,
                    runner=runner, clock=clock)
    return row


def enter_draining(cfg, db, host, *, actor, runner=None, clock=time.time):
    """Acknowledge a fresh withdrawal with the adapter (`busy` first if the
    last acknowledged state was idle-drained)."""
    api = storage.of(db).host_lifecycle
    row = api.get(host)
    if row is None or row.get("mode") not in ("draining", "returning"):
        return row
    canons, canon_unknown = _canon_read(cfg)
    if canon_unknown:
        return row
    try:
        hook = hook_for(cfg, canons, host)
    except ValueError:
        return row
    if not hook:
        return row
    # #10174: a manual drain that converted an automatic withdrawal already
    # in progress (same generation) must not replay `busy` on a host the
    # automatic drain had released: that call would wake the machine. The
    # `draining` of this generation is already journaled, so the withdrawal
    # needs no resync; only a fresh withdrawal (a new generation, whose
    # `draining` is not acknowledged) keeps the `busy`-first order of #7913.
    acknowledged = (row.get("mode") == "draining"
                    and _draining_acknowledged(api, row))
    converted = acknowledged and row.get("hook_state") == "idle-drained"
    busy_first = (row.get("hook_state") == "idle-drained" or (
        row.get("hook_state") == "draining" and row.get("mode") == "draining"
        and not acknowledged))
    if busy_first and not converted:
        # #7913: a `draining` of an earlier generation is resynced too.
        _run_transition(cfg, api, canons, row, "busy", actor=actor,
                        runner=runner, clock=clock)
    elif row.get("hook_state") in (None, "busy"):
        _run_transition(cfg, api, canons, row, "draining", actor=actor,
                        runner=runner, clock=clock)
    return api.get(host)


def request_return(cfg, db, host, *, actor, runner=None, now=None, clock=time.time,
                   reason=None):
    """Explicit return request: `busy` first, then claims reopen.

    Used by `ameesh host undrain`; the automatic return uses the same ordered
    steps from `once`. `reason` is journaled once with the return intent
    (#9718). Returns the current control row (a busy hook may leave it
    draining until a fresh reading proves the host is back)."""
    api = storage.of(db).host_lifecycle
    row = api.get(host)
    if row is None:
        return None
    if row.get("mode") == "lost":
        raise ValueError("lost host requires verified recovery before return "
                         "(`ameesh host reconcile`); a heartbeat does not reopen it")
    if row.get("mode") == "available":
        return row
    # Persist the explicit intent BEFORE any busy attempt: an idle-drained
    # hook in flight may refuse the busy call, but the return must survive it.
    requested = api.note_return_request(host, actor=actor, reason=reason)
    if requested is not None:
        row = requested
    canons, canon_unknown = _canon_read(cfg)
    if canon_unknown:
        # A configured but unreadable canon may hold the only Host-card hook:
        # keep the claims closed and the return intent durable for the next
        # pass, never take the "no adapter" branch. The command fails loudly.
        raise ValueError(
            "return refused: a configured canon is unreadable, so the adapter "
            "is unknown; claims stay closed and the return intent is kept "
            "(retry after the canon loads)")
    try:
        hook = hook_for(cfg, canons, host)
    except ValueError:
        return api.get(host)
    now = clock() if now is None else float(now)
    if not hook:
        if row.get("mode") == "returning" and not row.get("claims_open"):
            api.open_claims(host, row["generation"], require_busy=False,
                            release_epoch=row.get("release_epoch"),
                            attempt_stale_after=_attempt_bound(cfg))
        else:
            api.undrain(host, actor=actor, claims_open=True,
                        generation=row["generation"],
                        release_epoch=row.get("release_epoch"),
                        attempt_stale_after=_attempt_bound(cfg))
        return api.get(host)
    if row.get("mode") == "returning" and row.get("claims_open"):
        return row
    if row.get("hook_state") != "busy":
        _run_transition(cfg, api, canons, row, "busy", actor=actor,
                        runner=runner, clock=clock)
        row = api.get(host)
    if row is None or row.get("release_error_ts"):
        return row
    # B2: never open a claim without a valid `busy` proof. If another
    # transition (an idle-drained hook) is in flight, begin_transition returns
    # None and the row stays draining; the scanner retries after it finishes.
    if not _busy_sample_ok(cfg, api, db, row, now=now):
        return row
    api.reopen_return(host, generation=row["generation"],
                      release_epoch=row["release_epoch"], actor=actor,
                      attempt_stale_after=_attempt_bound(cfg))
    return api.get(host)


def once(cfg, db, *, local_host=None, actor="", now=None, runner=None,
         clock=time.time, hosts=None):
    """One release-scanner pass; never raises (the runner thread must live).

    `local_host` is the host of the calling runner: only it may start an
    automatic withdrawal (a host knows its own quiet window best). Controlled
    hosts are advanced from any runner, serialised by the per-host lock.
    `hosts` restricts the controlled hosts advanced by this pass (the mediated
    server only scans the hosts it mediates); None keeps every one.
    """
    now = clock() if now is None else float(now)
    api = storage.of(db).host_lifecycle
    # The full control map is kept for the return targets: a host outside the
    # pass may still be closed, and it must not be read as an open host.
    controls = {row["host"]: row for row in api.listing()}
    wanted = None if hosts is None else set(hosts)
    owners = []
    for host, control in controls.items():
        if control.get("mode") in ("draining", "returning") \
                and (wanted is None or host in wanted):
            owners.append(host)
    if local_host and (wanted is None or local_host in wanted):
        owners.append(local_host)
    owners = sorted(set(owners))
    # #11700: a host reopened straight to `available` (`reconcile_loss`, a
    # mediated host with no runner of its own) is in no lock loop: its
    # return wake is served after the loop, without taking its scan lock
    # (that would spend its idle-scan slot). `updated_ts` only preselects;
    # the `host.claims_reopened` event stays the proof.
    returned_open = sorted(
        host for host, control in controls.items()
        if control.get("mode") == "available" and host not in owners
        and (wanted is None or host in wanted)
        and control.get("updated_ts") is not None
        and now - float(control["updated_ts"])
        <= host_return_wake.RETURN_WAKE_WINDOW_S)
    if not owners:
        _wake_returned_open(db, returned_open, now=now, actor=actor, cfg=cfg)
        return {"now": now, "hosts": []}
    # #4148: the release scanner runs on every agent runner, every minute.
    # The expensive work views are read only when a controlled host needs them
    # or the local idle scan is due, never on a quiet pass.
    cache = {"listing": None, "canons": None, "canon_unknown": False,
             "holds": None, "known": None, "startable": None}

    def _listing():
        if cache["listing"] is None:
            try:
                cache["listing"] = storage.of(db).operations.listing()
            except Exception:
                cache["listing"] = None
        return cache["listing"]

    def _startable():
        """#8419: the unassigned startable lots, read once per pass."""
        if cache["startable"] is None:
            try:
                lots = storage.of(db).operations.open_lots_activity(None)
                cache["startable"] = startable_unassigned_lots(db, lots, now=now)
            except Exception:
                cache["startable"] = []
        return cache["startable"]

    def _canons():
        if cache["canons"] is None:
            cache["canons"], cache["canon_unknown"] = _canon_read(cfg)
        return cache["canons"]

    def _holds():
        if cache["holds"] is None:
            try:
                cache["holds"] = host_holds.live(db)
            except Exception:
                cache["holds"] = {}
        return cache["holds"]

    def _known():
        if cache["known"] is None:
            cache["known"] = _known_hosts(_canons(), _listing()) | set(controls)
        return cache["known"]

    for host in owners:
        owner = "%s:%s" % (actor or getattr(cfg, "runner_id", "") or "ameesh", host)
        lock = api.claim_release_scan(
            host, owner=owner,
            # short enough that a stopped scanner is replaced; the transition
            # attempt (stale_after) is the real guard of a long hook.
            lock_seconds=120.0,
            scan_interval=float(cfg.host_release_interval))
        if lock is None:
            continue
        try:
            row = api.get(host)
            if row is None or row.get("mode") not in ("draining", "returning"):
                if host == local_host and lock.get("scan_due"):
                    try:
                        canons = _canons()
                        if cache["canon_unknown"]:
                            continue
                        _auto_drain(cfg, api, db, host, owner=owner,
                                    listing=_listing(), canons=canons,
                                    holds=_holds(), controls=controls, actor=actor,
                                    now=now, runner=runner, clock=clock)
                    except (ValueError, OSError):
                        pass
                continue
            try:
                _advance(cfg, api, db, row, controls=controls, listing=_listing(),
                         canons=_canons(), canon_unknown=cache["canon_unknown"],
                         holds=_holds(), known=_known(),
                         actor=actor, runner=runner, now=now, clock=clock,
                         startable=_startable())
            except (ValueError, OSError):
                # A conflicting or malformed adapter command must not stop the
                # other hosts; the failure is named by the next alert pass
                # once it is recorded on the control.
                continue
        finally:
            # #11700: a host whose claims reopened wakes the lots whose hold
            # waited for it (once per wave), under the same per-host lock.
            try:
                host_return_wake.wake_for_host(db, host, now=now,
                                               actor=actor or "ameesh", cfg=cfg)
            except Exception:  # noqa: BLE001 - the scanner must live
                pass
            api.finish_release_scan(host, owner=owner)
    _wake_returned_open(db, returned_open, now=now, actor=actor, cfg=cfg)
    return {"now": now, "hosts": owners}


def _wake_returned_open(db, hosts, *, now, actor, cfg):
    """#11700: the return wake of hosts outside the lock loop. Without the
    lock, the mail idempotency key keeps one message per lot and wave."""
    for host in hosts:
        try:
            host_return_wake.wake_for_host(db, host, now=now,
                                           actor=actor or "ameesh", cfg=cfg)
        except Exception:  # noqa: BLE001 - the scanner must live
            pass


def _pending_adapter_requests(db, host):
    """#5932: queued operator requests of a host, oldest first.

    Empty when the adapter is not installed (no #5925 table yet) or cannot be
    read: the release alerts must never fail because of the optional queue.
    """
    try:
        from .storage.postgres.vm_adapter import Queue
        return Queue(db).pending_all(host)
    except Exception:
        return []


def _adapter_worker_seen(db, host):
    """#5932: last operator tick of the VM adapter for a host, or None.

    The worker records observations while handling a controlled host; inactive
    ticks do not write one. A missing observation is meaningful after a hook
    request, not as proof that a worker is absent before the first drain.
    """
    try:
        from .storage.postgres.vm_adapter import Queue
        return Queue(db).worker_seen(host)
    except Exception:
        return None


def _adapter_provider_state(db, host, *, max_age_s=None):
    """#6074: provider state seen by the last VM adapter tick, or None.

    #9640: `max_age_s` borne la fraîcheur de l'observation ; au-delà, le
    dernier état lu ne prouve plus l'état courant de la VM (le worker ne
    tique plus, ou la lecture fournisseur échoue) et None le dit."""
    try:
        from .storage.postgres.vm_adapter import Queue
        return Queue(db).provider_state(host, max_age_s=max_age_s)
    except Exception:
        return None


def _adapter_observation(db, host, *, max_age_s=None):
    """#10382: last VM adapter observation (`on_ts`, `min_on_s`), or None.

    Read on the same row as the provider state; `max_age_s` keeps a stopped
    worker's reading from extending the alert bound."""
    try:
        from .storage.postgres.vm_adapter import Queue
        return Queue(db).observation(host, max_age_s=max_age_s)
    except Exception:
        return None


def _poweroff_since(row, observation):
    """#10382: start of the stall bound of a durable poweroff intent.

    The adapter never halts a running VM before `on_since + min_on_s`
    (enrolled power-on hysteresis). An intent written before that window —
    the observed run restarted after it (staging return, observation gap) —
    is not stalled before that deadline, so the bound starts at
    `max(intent, on_since + min_on_s)`. A reading without `min_on_s` (N-1
    worker, missing column) or another marker keeps the intent's own age."""
    since = resources.finite_float((row or {}).get("updated_ts"))
    if since is None:
        return None
    if (row or {}).get("result") != "poweroff intent":
        return since
    on_ts = resources.finite_float((observation or {}).get("on_ts"))
    min_on = resources.finite_float((observation or {}).get("min_on_s"))
    if on_ts is not None and min_on is not None and min_on > 0:
        since = max(since, on_ts + min_on)
    return since


def _error_cause(error) -> str | None:
    """#11233: the stable cause of a hook failure, for the alert identity.

    The recorded error is the adapter's message; its head (exception class or
    first clause, before `:`) names the cause, the tail may carry a pid, a
    duration or a connection detail that changes from one retry to the next."""
    text = " ".join(str(error or "").split())
    if not text:
        return None
    return text.split(":", 1)[0].strip()[:80] or None


def alerts(cfg, db, now, *, listing=None, orchestrators=()):
    """Agent-facing warnings derived from the durable release controls."""
    from .exploitation import _alert
    api = storage.of(db).host_lifecycle
    controls = api.listing()
    _canons, canon_unknown = _canon_read(cfg)
    if listing is None:
        try:
            listing = storage.of(db).operations.listing()
        except Exception:
            listing = []
    out = []
    #: #10018: stalled-adapter alerts held back until every control is read,
    #: then merged by release wave (one alert, one mail per recipient).
    wave_alerts: list[tuple[float, dict]] = []
    #: #10126 B: every durable drain instant anchors a wave, including a host
    #: that has already recovered and no longer carries an alert. Its
    #: `requested_ts` survives the return, so the wave identity does too.
    wave_anchors = [stamp for control in controls
                    if (stamp := resources.finite_float(
                        control.get("requested_ts"))) is not None]
    try:
        from . import release_progress
        _, unknown = release_progress.due_roles(
            cfg, db, now=now, horizon=max(float(cfg.idle_after_s), 600.0))
        for project, reason in unknown:
            # #10015 : une alerte d'état sans première observation connue ;
            # `now` en `since` refaisait une clé neuve à chaque passage.
            out.append(_alert('release_progress_unreadable', project, None, 0.0, 0.0,
                              'Release coverage for %s is unreadable (%s); the elected '
                              'release role will be woken for the cutoff.'
                              % (project, reason),
                              reason=reason,
                              orchestrators=list(orchestrators)))
    except Exception as exc:
        if (getattr(cfg, 'release', None) or {}).get('role'):
            out.append(_alert('release_progress_unreadable', None, None, 0.0, 0.0,
                              'Release calendar or coverage is unreadable: %s' % exc,
                              orchestrators=list(orchestrators)))
    for control in controls:
        host = control["host"]
        if (canon_unknown and control.get("mode") in ("draining", "returning")
                and not control.get("claims_open")):
            since = (resources.finite_float(control.get("return_requested_ts"))
                     or resources.finite_float(control.get("requested_ts"))
                     or resources.finite_float(control.get("updated_ts"))
                     or now)
            detail = ("Host %s is under a host release but a configured canon is "
                      "unreadable: its Host card may declare the lifecycle adapter, "
                      "so ameesh keeps claims closed and cannot emit busy/idle-drained. "
                      "Fix the canon (`ameesh canon check`); the return intent is kept "
                      "and the scanner retries. State: mode %s, hook %s, claims %s." % (
                          host, control.get("mode"), control.get("hook_state") or "none",
                          "open" if control.get("claims_open") else "closed"))
            out.append(_alert("host_release_canon_unreadable", None, since,
                              max(0.0, now - since), 0.0, detail,
                              host=host, mode=control.get("mode"),
                              orchestrators=list(orchestrators)))
            continue
        # #8459: #8420 empties the hub's synchronous list before halting a
        # replica; a failed `sortir` leaves it empty (safe: no COMMIT blocks,
        # but synchronous durability is degraded). The VM adapter records the
        # debt and replays `sortir` at each tick; this alert is its stable
        # signal, and it clears when the replay (or an operator) succeeds.
        # #11233: read before the hook failure below, which ends the pass for
        # this host: the two debts coexist, and hiding this one every other
        # tick re-opened its brief to the design role at each return.
        failed = resources.finite_float(control.get("standby_exit_failed_ts"))
        if failed is not None:
            detail = ("Host %s: the standby exit (`mode-veille.sh sortir`) failed "
                      "(generation %s/epoch %s). The hub's "
                      "synchronous_standby_names may still be empty: no COMMIT "
                      "blocks, but synchronous durability is degraded until a "
                      "replica is caught up again. The VM adapter replays the exit "
                      "at each tick while the debt is recorded, and this alert "
                      "clears on success. Check the hub "
                      "(`deploy/serveur/replication/etat.sh`, `ameesh db status`) "
                      "and the worker journal (`journalctl -u "
                      "ameesh-vm-adapter`); an operator can replay the exit after "
                      "`etat.sh`." % (host, control.get("generation"),
                                      control.get("release_epoch")))
            out.append(_alert("host_release_standby_exit_failed", None, failed,
                              max(0.0, now - failed), 0.0, detail,
                              host=host, generation=control.get("generation"),
                              release_epoch=control.get("release_epoch"),
                              orchestrators=list(orchestrators)))
        if control.get("release_error_ts"):
            since = (control.get("release_error_since_ts")
                     or control["release_error_ts"])
            detail = ("Host %s: lifecycle hook failed for %s (generation %s): %s. "
                      "Previous acknowledged state kept (%s); claims %s; no new lease "
                      "is accepted. Fix the adapter, then the scanner retries every %gs "
                      "(or `ameesh host undrain %s`)." % (
                          host, control.get("release_error_state") or "?",
                          control.get("generation"), control.get("release_error"),
                          control.get("hook_state") or "none",
                          "open" if control.get("claims_open") else "closed",
                          float(cfg.host_release_retry), host))
            out.append(_alert("host_release_failed", None, since,
                              max(0.0, now - since), 0.0, detail,
                              host=host, state=control.get("release_error_state"),
                              generation=control.get("generation"),
                              release_epoch=control.get("release_epoch"),
                              cause=_error_cause(control.get("release_error")),
                              orchestrators=list(orchestrators)))
            continue
        # #5932: a queued adapter request is a normal asynchronous wait, not a
        # failure. Only a durable poweroff intent that stops progressing (or a
        # queued request whose wave no longer matches the control) names the
        # operator worker as stalled. Claims stay closed in every case.
        generation = control.get("generation")
        epoch = control.get("release_epoch")
        # A request is queued only while the gate is closed and the host is
        # under release (`Queue.request` enforces it). Once a return has
        # reopened the gate, an older pending row is superseded by definition:
        # the worker settles it on its next tick, and it must not raise a
        # permanent "obsolete" alert while the host is serving again
        # (auditeur B1 on #5932).
        gate_closed = (control.get("mode") in ("draining", "returning")
                       and not control.get("claims_open"))
        if (gate_closed and control.get('mode') == 'draining'
                and control.get('release_state') != 'idle-drained'):
            try:
                from .storage.postgres.vm_adapter import Queue
                short = Queue(db).short_drain(host, generation, epoch)
            except Exception:
                short = None
            if short:
                since = resources.finite_float(short.get('updated_ts')) or now
                wave = _wave_of(control, since, now)
                alert = _alert('host_release_adapter_stalled', None, since,
                               max(0.0, now - since), 0.0,
                               'Host %s: VM adapter reports %s; the scheduled return '
                               'prevents halt. Extend the drain if a halt is needed.' %
                               (host, short['result']), host=host, state='draining',
                               generation=generation, release_epoch=epoch,
                               reason='drain_too_short', orchestrators=list(orchestrators))
                alert["wave"] = wave
                alert["hosts"] = [host]
                wave_alerts.append((wave, alert))
        pending = _pending_adapter_requests(db, host)
        live = [row for row in pending
                if gate_closed and row.get("generation") == generation
                and row.get("release_epoch") == epoch]
        live_keys = {(row.get("generation"), row.get("release_epoch"))
                     for row in live}
        obsolete = [row for row in pending
                    if (row.get("generation"), row.get("release_epoch"))
                    not in live_keys]
        stall = float(cfg.host_release_adapter_stall)
        #: #10382: start of the poweroff intent's stall bound, extended by the
        #: power-on hysteresis when the worker's fresh observation proves it.
        poweroff_since = None

        def _age(row):
            since = resources.finite_float(row.get("updated_ts"))
            return None if since is None else max(0.0, now - since)

        stalled = None
        reason = None
        worker_seen = _adapter_worker_seen(db, host) if live else None
        if live:
            # A queued request is a normal asynchronous wait. Name the worker
            # only when it stopped progressing: a durable poweroff intent older
            # than the bound, or no worker tick for that long.
            poweroff = next((row for row in live
                             if row.get("result") in ADAPTER_AGING), None)
            oldest = live[0]
            immediate = next((row for row in live
                              if row.get("result") in ADAPTER_IMMEDIATE
                              or row.get("result") in ADAPTER_CANON), None)
            refused = next((row for row in live
                            if row.get("result") == ADAPTER_POWERON_REFUSED), None)
            provider = _adapter_provider_state(db, host)
            if poweroff is not None:
                # #10382: only a fresh observation extends the bound; a stopped
                # worker's last reading must not silence its own stall alert.
                poweroff_since = _poweroff_since(
                    poweroff, _adapter_observation(db, host, max_age_s=stall))
            if immediate is not None:
                stalled = immediate
                reason = (ADAPTER_IMMEDIATE.get(immediate["result"])
                          or ADAPTER_CANON[immediate["result"]])
            elif provider == "locked":
                stalled, reason = oldest, "provider_locked"
            elif refused is not None and (_age(refused) or 0.0) > stall:
                stalled, reason = refused, "poweron_refused"
            elif provider == "stopped in place" and not any(
                    row.get("state") == "busy"
                    or row.get("result") in ADAPTER_HALTING + ("poweroff sent",)
                    for row in live):
                # Standby without our halt intent: still billed, never
                # archived automatically (#6074).
                stalled, reason = oldest, "stopped_in_place"
            elif (poweroff is not None and poweroff_since is not None
                    and max(0.0, now - poweroff_since) > stall):
                stalled, reason = poweroff, "poweroff"
            elif ((worker_seen is None or now - worker_seen > stall)
                    and (_age(oldest) or 0.0) > stall):
                stalled, reason = oldest, "worker"
        elif gate_closed:
            stalled = next((row for row in obsolete
                            if (_age(row) or 0.0) > stall), None)
            reason = "obsolete"
        elif obsolete:
            # #10592: an open gate supersedes every pending row and the worker
            # settles it on its next tick (auditeur B1 on #5932). A row the
            # worker has ticked past for longer than the bound is not settled
            # by it (ci-3, generation 20, pending 7 h while serving).
            seen = _adapter_worker_seen(db, host)
            stalled = next((row for row in obsolete
                            if (_age(row) or 0.0) > stall and seen is not None
                            and seen - (resources.finite_float(row.get("updated_ts"))
                                        or seen) > stall), None)
            reason = "obsolete"
        if stalled is not None:
            if reason == "poweroff" and poweroff_since is not None:
                since = poweroff_since
            else:
                since = resources.finite_float(stalled.get("updated_ts")) or now
            if reason == "obsolete":
                detail = ("Host %s: the VM adapter still has a queued %s request "
                          "for generation %s/epoch %s, %ds old, while the live "
                          "control is generation %s/epoch %s: the intent is "
                          "obsolete and the operator worker has not reconciled it. "
                          "Claims %s; the acknowledged state (%s) is kept. Check "
                          "the worker timer/journal (`systemctl status "
                          "ameesh-vm-adapter.timer`, `journalctl -u "
                          "ameesh-vm-adapter`); do not clear the hook while a VM "
                          "may still be stopped." % (
                              host, stalled.get("state"),
                              stalled.get("generation"), stalled.get("release_epoch"),
                              int(_age(stalled) or 0.0), generation, epoch,
                              "open" if control.get("claims_open") else "closed",
                              control.get("hook_state") or "none"))
            elif reason in ("halt_deadline", "archive_refused", "canon_unavailable",
                            "canon_not_configured", "provider_locked",
                            "stopped_in_place", "poweron_refused"):
                what = {
                    "halt_deadline": "the OS halt was not proven before the "
                                     "enrolled halt deadline (provider not `stopped "
                                     "in place`, or SSH still answers); no provider "
                                     "poweroff is sent",
                    "canon_unavailable": "the VM adapter controller cannot read its "
                                         "configured canon; synchronize it and verify "
                                         "it with the worker version before retrying",
                    "canon_not_configured": "the VM adapter service configuration "
                                            "declares no canon (`canons` absent or "
                                            "empty in the file `AMEESH_CONFIG` points "
                                            "to); declare the synchronized clone path "
                                            "and its ref there — the GitHub watch "
                                            "reads the same file, so it has no cards "
                                            "either, and no VM is halted without a "
                                            "canon",
                    "archive_refused": "the OS halt is proven but the server "
                                       "GET does not allow `poweroff` "
                                       "(allowed_actions); no archive is sent and "
                                       "the VM stays in standby, still billed",
                    "provider_locked": "the provider reports the VM `locked`",
                    "stopped_in_place": "the provider reports the VM `stopped in "
                                        "place` (standby, still billed) without a "
                                        "halt intent of this wave; it is never "
                                        "archived automatically",
                    "poweron_refused": "a return found the VM `stopped in "
                                       "place` (standby, still billed) and the "
                                       "server GET has not allowed `poweron` "
                                       "(allowed_actions) for longer than the "
                                       "stall bound; the VM is not started and "
                                       "claims are not reopened",
                }[reason]
                detail = ("Host %s, generation %s/epoch %s: %s. Claims %s and the "
                          "acknowledged state (%s) are kept; the host is not "
                          "lost. Check the VM and the worker journal "
                          "(`journalctl -u ameesh-vm-adapter`); a return "
                          "request powers a standby VM back on." % (
                              host, stalled.get("generation"),
                              stalled.get("release_epoch"), what,
                              "open" if control.get("claims_open") else "closed",
                              control.get("hook_state") or "none"))
            elif reason == "worker":
                seen = ("never been seen" if worker_seen is None
                        else "not been seen for %ds" % int(max(0.0, now - worker_seen)))
                detail = ("Host %s: the VM adapter queued %s %ds ago but its "
                          "operator worker has %s (stall bound %ds): the request "
                          "is not progressing. Claims %s and the acknowledged "
                          "state (%s) are kept. A deliberate host hold also "
                          "pauses the adapter: check `ameesh hosts %s` before "
                          "acting. Otherwise check the worker timer/journal "
                          "(`systemctl status ameesh-vm-adapter.timer`, "
                          "`journalctl -u ameesh-vm-adapter`); do not clear the "
                          "hook while a VM may be stopped." % (
                              host, stalled.get("state"),
                              int(_age(stalled) or 0.0), seen, int(stall),
                              "open" if control.get("claims_open") else "closed",
                              control.get("hook_state") or "none", host))
            else:
                detail = ("Host %s: the VM adapter queued idle-drained with a "
                          "durable poweroff intent %ds ago (stall bound %ds). The "
                          "bound starts at the later of the intent and the fresh "
                          "observation's `on_since` plus the enrolled `min_on_s`, "
                          "so a power-on hysteresis is not reported as a stall. "
                          "The VM may be stopped or archiving; claims %s and the "
                          "acknowledged state (%s) are kept. Check the worker "
                          "timer/journal (`systemctl status "
                          "ameesh-vm-adapter.timer`, `journalctl -u "
                          "ameesh-vm-adapter`) and the provider state; do not "
                          "clear the hook while the VM is stopped." % (
                              host, int(max(0.0, now - since)), int(stall),
                              "open" if control.get("claims_open") else "closed",
                              control.get("hook_state") or "none"))
            wave = _wave_of(control, since, now)
            alert = _alert("host_release_adapter_stalled", None, since,
                           max(0.0, now - since), stall, detail,
                           host=host, state=stalled.get("state"),
                           generation=stalled.get("generation"),
                           release_epoch=stalled.get("release_epoch"),
                           reason=reason,
                           orchestrators=list(orchestrators))
            alert["wave"] = wave
            alert["hosts"] = [host]
            wave_alerts.append((wave, alert))
            continue
        if live:
            # Normal wait: the operator worker owns the completion. The native
            # drain bound must not be reported as a stuck drain while it ticks.
            continue
        if control.get("mode") != "draining" \
                or control.get("release_state") == "idle-drained":
            continue
        requested = resources.finite_float(control.get("requested_ts"))
        if requested is None:
            continue
        bound = float(cfg.host_release_drain_bound)
        since = requested
        if now - requested > bound:
            # #10642: a CI VM halts only after its measured rest (>= 3600 s,
            # `min_on_s`, private to the worker), counted from the last busy
            # scan: a job picked during the drain restarts it. Doubt
            # (unreadable runners) keeps the native bound.
            activity = ci_runner_activity(db, host, now=now)
            if activity.get("state") == "ok":
                bound = max(bound, float(cfg.host_release_ci_rest)
                            + float(cfg.host_release_adapter_stall))
                busy = resources.finite_float(activity.get("last_busy_ts"))
                if busy is not None and busy > since:
                    since = busy
        if now - since <= bound:
            continue
        agents = sorted(row.get("name") for row in listing
                        if row.get("host") == host)
        leases = [row.get("name") for row in listing
                  if row.get("host") == host and row.get("lease_live")]
        # #5866: a manual drain still inside its `--for` is an announced
        # operator window; following the usual advice would end it mid-way.
        return_ts = resources.finite_float(control.get("return_ts"))
        if not control.get("automatic") and return_ts is not None and return_ts > now:
            action = ("This is a manual drain by %s until %s: an operator window, "
                      "do not undrain it; it returns on its own at that time, or "
                      "its requester undrains it." % (
                          control.get("actor") or "?",
                          time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(return_ts))))
        else:
            action = ("Check the adapter and the host reading, then `ameesh host "
                      "undrain %s` to give it back." % host)
        detail = ("Host %s has been draining for %ds (bound %ds) without reaching "
                  "idle-drained: release state %s, hook %s, claims %s; declared runs "
                  "come from A's host measure (%s). %s Turn/lease holders: %s. %s" % (
                      host, int(now - requested), int(bound),
                      control.get("release_state"), control.get("hook_state") or "none",
                      "open" if control.get("claims_open") else "closed",
                      "unknown unless the host declares runs_interface",
                      "Agents: %s." % (", ".join(agents) or "none"),
                      ", ".join(leases) or "none", action))
        out.append(_alert("host_release_overdue", None, requested,
                          max(0.0, now - requested),
                          bound, detail,
                          host=host, state=control.get("release_state"),
                          generation=control.get("generation"),
                          orchestrators=list(orchestrators)))
    out.extend(_merge_wave_alerts(wave_alerts, wave_anchors))
    # #4148 guard: a burst host that the A projection calls idle but whose run
    # source is unknown must not be drained. Name it once, and point at #4147.
    try:
        locks = api.release_locks()
    except Exception:
        locks = []
    fresh_s = max(3600.0, 3.0 * float(cfg.host_release_interval))
    for lock in locks:
        reason = str(lock.get("blocked_reason") or "")
        if "declared runs unknown" not in reason:
            continue
        seen = resources.finite_float(lock.get("updated_ts"))
        since = resources.finite_float(lock.get("blocked_since_ts")) or seen
        if seen is None or now - seen > fresh_s or since is None:
            continue
        host = lock["host"]
        detail = ("Host %s is idle and classified burst, but its run count is "
                  "unknown (%s): the host declares no runs_interface, or its "
                  "count is stale or unreadable, so the automatic release is "
                  "refused (a run would be killed). Declare it on the Host card "
                  "(`policy.runs_interface: none`, or `guest` on a lending host "
                  "so its offloaded jobs are counted) or in the configuration "
                  "(`runs_interfaces`); until then no automatic drain of a burst "
                  "host (#5905, #7687, #4147). The lifecycle adapter is "
                  "configured and not at fault." % (
                      host, lock.get("blocked_source")
                      or host_idle.RUNS_UNDECLARED))
        out.append(_alert("host_release_no_runs", None, since,
                          max(0.0, now - since), 0.0, detail,
                          host=host, runs_source=lock.get("blocked_source"),
                          orchestrators=list(orchestrators)))
    # #10935: a host held by a governance role with no ready candidate
    # elsewhere is not drained automatically; alert the pilots, who can ready
    # a successor or hand the role over before the host rests.
    for lock in locks:
        reason = str(lock.get("blocked_reason") or "")
        if not reason.startswith(GOVERNANCE_BLOCKED_PREFIX):
            continue
        seen = resources.finite_float(lock.get("updated_ts"))
        since = resources.finite_float(lock.get("blocked_since_ts")) or seen
        if seen is None or now - seen > fresh_s or since is None:
            continue
        host = lock["host"]
        detail = (
            "Host %s is idle and burst, but its automatic drain is refused: %s. "
            "Canon §11: a mesh never stops with a host; each governance role "
            "has several candidates and relief takes less than 5 min. Ready a "
            "candidate on another host (wake/start its runner, restore its "
            "standing or placement) or hand the role over before the host "
            "rests; an operator can still open a forced window "
            "(`ameesh host drain %s --force REASON`)." % (host, reason, host))
        out.append(_alert("host_release_governance_blocked", None, since,
                          max(0.0, now - since), 0.0, detail,
                          host=host, orchestrators=list(orchestrators)))
    return out
