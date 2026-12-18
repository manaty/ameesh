# SPDX-License-Identifier: AGPL-3.0-only
"""#4151: reserved idle capacity, observed and addressed to mesh agents only."""
import time

from . import host_idle, resources, storage

TYPES = ('host_idle_reserved', 'baseline_oversized')
# #9704: an absence shorter than this keeps the journal episode open (stale
# reading, one-minute turn, missing guest measure), as BUDGET_PAUSE_GAP_S does
# for the budget pause brief.
EPISODE_GAP_S = 15 * 60.0


def project(footprints, listing, *, now, idle_after_s=1800, baseline_hosts=0,
            held_hosts=(), draining_hosts=(), orchestrators=(), provider_running=(),
            drain_refused=None, permanent_hosts=()):
    """Alert projection over A2 evidence; no host lifecycle effects.

    `drain_refused` (#9694) maps a host to the open lots for which
    `ameesh host drain` refuses it (`host_release.release_check`): a lot
    waiting for review or a human is not actionable, so the host reads idle,
    yet the drain this alert proposes is refused. No drain proposal then.

    `permanent_hosts` (#9978) are the hosts in permanent mode: their Host
    card (or their own configuration) declares `lifecycle_hook`, so the
    automatic drain already owns their rest and will withdraw them after
    `idle_after_s` without any gesture. The reserved-idle alert would only
    propose that same gesture (and wake the pilot for nothing): it is not
    emitted for them, under any capacity class or detail branch (#9978's
    expected: a permanent host at rest emits no such alert). They still
    count in `baseline_oversized`, whose subject is the size of the
    baseline, not the withdrawal of one host.

    A baseline host at rest is not reserved capacity to withdraw either: it
    never gets the actionable `host_idle_reserved`. When the provider still
    reports it running, that cost anomaly is kept as an **informational**
    alert (`informational: True`) which `alert_briefs` delivers without a
    wake (#9978), not as a drain proposal; without that evidence there is no
    alert at all.

    A host whose `capacity` is `none` admits no agent (#7727): it is outside
    both the reserved-idle alert and the oversized-baseline count, even when
    it is idle and paid for. `baseline_hosts` 0 (#8421) means no baseline:
    no idle host can exceed it, so no oversized-baseline alert is emitted."""
    from .exploitation import _alert
    excluded = set(held_hosts) | set(draining_hosts)
    idle = {}
    for host, fp in sorted(footprints.items()):
        since = resources.finite_float(fp.get('idle_since'))
        runs = fp.get('runs')
        if isinstance(runs, int) and not isinstance(runs, bool) and runs > 0:
            # #9694: a declared run (a guest job of a lending host) is work:
            # the release refuses the host, so it is not idle capacity.
            continue
        if (host in excluded or fp.get('state') != 'idle' or fp.get('unknown')
                or fp.get('capacity') not in host_idle.CAPACITY_CLASSES
                or since is None or not idle_after_s <= now - since):
            continue
        idle[host] = fp
    out = []
    permanent = set(permanent_hosts)
    for host, fp in idle.items():
        if host in permanent:
            # #9978: the automatic drain is the gesture; proposing it (and
            # waking the pilot) every `idle_after_s` before the scanner acts
            # is noise (AG3, 06-07/12: one episode every few hours). A
            # permanent host is silent even when the provider still reports
            # the VM running: its scanner owns the withdrawal.
            continue
        if fp.get('capacity') != 'burst' and host not in provider_running:
            continue
        if fp.get('capacity') == 'burst' and host in (drain_refused or {}):
            continue
        agents = sorted(a['name'] for a in listing if a.get('host') == host)
        if fp.get('capacity') != 'burst':
            # #9978: a baseline host at rest has no drain gesture; the
            # provider-running reading is a cost signal, not reserved
            # capacity. Keep it visible, but as information without wake.
            detail = ('VM %s observed running without activity: %s. '
                      'Review whether this reserve is still needed; preserve critical '
                      'roles and their guards. No automatic action.' % (host, host_idle.line(fp)))
        else:
            detail = ('Host %s idle with reserved capacity: %s. Holders: agents %s; '
                  'lot leases %s; declared runs %s (%s). Action: propose drainage '
                  '(ameesh host drain %s), hold (ameesh hosts %s --hold --until 2h '
                  '--reason <reason>), or stop an unnecessary reserve after '
                  'checking the leader and reserve guards. No automatic action.' % (
                      host, host_idle.line(fp), ', '.join(agents) or 'none',
                      fp.get('leases'), fp.get('runs'), fp.get('runs_source'), host, host))
        out.append(_alert('host_idle_reserved', None, fp['idle_since'],
                          now - fp['idle_since'], idle_after_s, detail,
                          host=host, agents=agents, footprint=fp,
                          orchestrators=list(orchestrators),
                          **({'informational': True}
                             if fp.get('capacity') != 'burst' else {})))
    # #8421: `baseline_hosts` 0 means no baseline at all (hub only at rest);
    # then no idle host can exceed a baseline, and `host_idle_reserved` names
    # each idle burst host. A zero threshold must not turn every idle host
    # into a degenerate `baseline_oversized` alert.
    if baseline_hosts and len(idle) > baseline_hosts:
        # Keep protected leaders/reserves first; suggest no guarded host for
        # reclassification, even if the critical roles currently span > N hosts.
        keep = sorted(idle, key=lambda h: (not idle[h].get('baseline_guard', False),
                                           idle[h].get('capacity') != 'baseline', h))
        candidates = [h for h in keep[baseline_hosts:]
                      if not idle[h].get('baseline_guard', False)]
        agents = sorted(a['name'] for a in listing if a.get('host') in idle)
        since = max(fp['idle_since'] for fp in idle.values())
        detail = ('%d hosts idle together for at least %g s (baseline_hosts=%d): %s. '
                  'Hosts to classify as burst or release if already burst: %s. '
                  'Regroup resident/critical agents first: %s. Preserve the elected '
                  'leaders and reserves; no automatic action.' % (
                      len(idle), now - since, baseline_hosts, ', '.join(sorted(idle)),
                      ', '.join(candidates) or 'none until critical guards can be regrouped',
                      ', '.join(agents) or 'none'))
        detail += ' Footprints: ' + '; '.join(h + ': ' + host_idle.line(idle[h])
                                                for h in sorted(idle))
        out.append(_alert('baseline_oversized', None, since, len(idle), baseline_hosts,
                          detail, hosts=sorted(idle), burst_candidates=candidates,
                          agents=agents, footprints=idle,
                          orchestrators=list(orchestrators)))
    return out


def alerts(cfg, db, listing, now, *, canons, readings, held_hosts=(), orchestrators=()):
    """Use the shared A2 evidence and existing lifecycle controls, without writes."""
    if not readings or cfg is None:
        return []
    from .host_lifecycle import staleness_s
    fresh = staleness_s(cfg.resource_interval)
    readings = {host: r for host, r in readings.items()
                if r.get('turns_in_progress') == 0
                and (r.get('cgroup') or {}).get('limits_readable') is True
                and resources.finite_float(r.get('sampled_ts')) is not None
                and 0 <= now - float(r['sampled_ts']) <= fresh}
    if not readings:
        return []
    try:
        controls = storage.of(db).host_lifecycle.listing()
    except Exception:
        # The alert pass already holds its other evidence: a lifecycle read
        # failure must not discard under-use alerts (same rule as
        # host_verdicts in sous_utilisation.alerts).
        controls = []
    # #4148: `available` is the open mode; a return whose `busy` hook has not
    # reopened claims is still closed. (The historical `active` literal never
    # matched a mode and silenced every host that had ever been drained.)
    excluded = {row['host'] for row in controls
                if row.get('mode') != 'available' or not row.get('claims_open', True)}
    readings = {h: r for h, r in readings.items()
                if h not in excluded and h not in held_hosts}
    if not readings:
        return []
    # The alert pass runs every 30 s: read the lots of the agents on the
    # candidate hosts only, not of the whole mesh (53 per-agent reads, about
    # 8 MB per pass on the real base). Members, lots and holds of these hosts
    # are the same; the full listing still names holders in project().
    members = [a for a in listing if a.get('host') in readings]
    footprints = host_idle.snapshot(cfg, db, canons, readings, now=now, listing=members,
                                    controls={row['host']: row for row in controls})
    try:
        from .storage.postgres.vm_adapter import Queue
        observations = Queue(db).observations()
    except Exception:
        observations = []
    running = {row['host'] for row in observations
               if row.get('provider_state') == 'running'
               and resources.finite_float(row.get('seen_ts')) is not None
               and 0 <= now - row['seen_ts'] <= fresh}
    return project(footprints, listing, now=now, idle_after_s=cfg.idle_after_s,
                   baseline_hosts=cfg.baseline_hosts, held_hosts=held_hosts,
                   draining_hosts=excluded, orchestrators=orchestrators,
                   provider_running=running,
                   drain_refused=_drain_refused(db, footprints, listing, controls, cfg=cfg),
                   permanent_hosts=_permanent_hosts(cfg, canons, readings))


def _permanent_hosts(cfg, canons, hosts):
    """#9978: the hosts whose own scanner declares a lifecycle hook.

    Declaring the hook arms the automatic drain at any hour (#8418: "mode
    permanent"): after `idle_after_s` of proven rest the scanner withdraws
    the host by itself, so the reserved-idle alert proposes nothing else.
    The precedence is the scanner's (#8443): per-host configuration, then
    the Host card, and only the host itself reads a global `lifecycle_hook`
    (another host's configuration says nothing about this one). An ambiguous
    canon (two different cards) is not a proven automatic drain: the alert
    stays, like the scanner's refusal.
    """
    from . import host_release
    own = getattr(cfg, "host", None)
    out = set()
    for host in hosts:
        try:
            hook = host_release.hook_for(cfg, canons, host,
                                         global_hook=(host == own))
        except ValueError:
            continue
        if hook:
            out.add(host)
    return out


def _drain_refused(db, footprints, listing, controls, *, cfg=None):
    """#9694: the idle burst hosts `ameesh host drain` would refuse.

    The drain replays `release_check` (#8384) and refuses a host while an
    agent placed there has an open lot that still owes it a gesture. #9797:
    the same `due` map as the drain (`author_due_lots`, #9696), so that a
    host whose lots only wait for others (`validated`, a review) is alerted
    as the drain accepts it. The open lots are read only when a burst host
    reads idle (rare); an unreadable list keeps the alert."""
    idle = [host for host, fp in footprints.items()
            if fp.get('state') == 'idle' and fp.get('capacity') == 'burst']
    if not idle:
        return {}
    from . import host_idle, host_release, planned_waits
    store = storage.of(db)
    try:
        lots = store.operations.open_lots_activity(None)
    except Exception:
        return {}
    held_lots = host_idle.held_lots(
        db, lots, cfg=cfg if cfg is not None else getattr(db, 'cfg', None))
    by_host = {row['host']: row for row in controls}
    out = {}
    for host in idle:
        frozen = planned_waits.frozen_wakes(
            db, lots, host=host, cfg=cfg, now=time.time(), agents=listing)
        check = host_release.release_check(host, listing, lots,
                                           controls=by_host, holds={},
                                           due=host_release.author_due_lots(store, listing, host),
                                           frozen=frozen, held_lots=held_lots)
        if not check['ok']:
            out[host] = [lot['id'] for lot in check['blockers']]
    return out


def _episode(alert):
    """The journal identity of one alert: its type and host(s), stable while
    the episode lasts (A2 moves `idle_since` forward at every reading)."""
    if alert.get('type') == 'host_idle_reserved':
        return 'host_idle_reserved:%s' % alert.get('host')
    return 'baseline_oversized:%s' % ','.join(sorted(alert.get('hosts') or ()))


def _event_data(alert):
    """Identifiers, states and figures only (`ameesh_events`: no free text)."""
    data = {'alert': alert['type'], 'since': alert.get('since')}
    if alert['type'] == 'host_idle_reserved':
        fp = alert.get('footprint') or {}
        data.update(host=alert.get('host'), capacity=fp.get('capacity'),
                    cost_eur_h=fp.get('cost_eur_h'),
                    cost_off_eur_h=fp.get('cost_off_eur_h'))
    else:
        data.update(hosts=sorted(alert.get('hosts') or ()),
                    baseline_hosts=alert.get('threshold'),
                    burst_candidates=list(alert.get('burst_candidates') or ()))
    # R2 (#10396) : la clé de cause et la version de l'installation émettrice
    # suivent la levée et sa résolution ; absentes, elles restent inconnues.
    for name in ('cause_key', 'observed_version', 'emitter_host'):
        value = alert.get(name)
        if value not in (None, ''):
            data[name] = value
    return data


def journal(state, current, now, record, *, journaled_elsewhere=()):
    """#5912: `alert.raised` and `alert.resolved` for TYPES, so that idle
    reserved capacity has a history (study #5900 §2, §3.5).

    These alerts go to the mesh agents only, outside `notify.types`, so the
    notifier journals none of them. `state` maps an episode to what was
    raised; `record(kind, object, data)` writes one event. A type that the
    notifier already journals (`journaled_elsewhere`) is skipped. A failed
    write keeps the episode unrecorded and retries it at the next pass.
    An episode closes only after EPISODE_GAP_S of continuous absence
    (#9704); `absent_ts` dates the end the resolution records.
    Returns the number of events written.
    """
    seen = {}
    for alert in current:
        if alert.get('type') in TYPES and alert['type'] not in journaled_elsewhere:
            seen.setdefault(_episode(alert), alert)
    written = 0
    for key in set(seen) & set(state):
        state[key].pop('absent_since', None)
    for key in sorted(set(state) - set(seen)):
        entry = state[key]
        # #9704: one pass without the alert does not close the episode; the
        # next one would reopen it, and the count would see a new episode.
        absent = entry.setdefault('absent_since', round(float(now), 3))
        if now - absent < EPISODE_GAP_S:
            continue
        data = dict(entry.get('data') or {}, raised_ts=entry.get('raised_ts'),
                    absent_ts=absent)
        record('alert.resolved', 'alert:%s' % data.get('alert'), dict(data, key=key))
        del state[key]
        written += 1
    for key in sorted(set(seen) - set(state)):
        data = _event_data(seen[key])
        record('alert.raised', 'alert:%s' % data['alert'], dict(data, key=key))
        state[key] = {'data': data, 'raised_ts': round(float(now), 3)}
        written += 1
    return written
