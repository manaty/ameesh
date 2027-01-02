# SPDX-License-Identifier: AGPL-3.0-only
"""#4150: read-only host work and reserved-capacity projection.

A quiet instant is not an idle interval. Published samples must cover the
interval without missing turns or freshness gaps; agent and lot activity can
only shorten that interval. This module never drains or changes a host.
"""

from ameesh import work_lifecycle as lifecycle
import datetime
import time

from . import planned_waits, resources, storage
from .config import RUNS_GUEST, RUNS_INTERFACES, RUNS_NONE
from .host_lifecycle import staleness_s
from .storage import interface

DONE = frozenset(lifecycle.COMPLETED)
#: the source of an undeclared host: unknown for the release, never zero
RUNS_UNDECLARED = 'aucune interface de déclaration'
#: a Host card whose `runs_interface` did not parse keeps this value, so it
#: still contradicts any other card of the host instead of vanishing
RUNS_INVALID = 'invalid'
#: a lending host (`policy.lend`, L159b) whose card did not declare `guest`:
#: guest jobs offloaded from other hosts run there, and their count is unknown
RUNS_LENDING = 'lending'
#: #7727: a host that admits no agent is outside the reserved-capacity
#: projection: neither a baseline reserve nor a burst candidate.
CAPACITY_NONE = 'none'
# Service hosts are protected independently of agent placement and baseline.
#: #8030/#8421: an always-on services host (the hub). It is never drained and,
#: per the owner decision of 21/11, it takes the place of the elected
#: leader/reserve guard: the roles may sleep (#8028), the adapter wakes them.
CAPACITY_SERVICES = 'services'
#: the capacity classes an idle host can be counted in by the alerts
CAPACITY_CLASSES = ('baseline', 'burst')


def host_cards(canons, host):
    """The Host cards the canons declare for `host`."""
    return [card for canon in canons or ()
            for card in getattr(canon, 'hosts', ()) or ()
            if getattr(card, 'title', None) == host]


def service_hosts(canons):
    """Hosts a canon declares `capacity: services` (#8030).

    A service host is never drained and carries the mesh's always-on base."""
    out = set()
    for canon in canons or ():
        for host in getattr(canon, 'hosts', ()) or ():
            title = getattr(host, 'title', None)
            data = getattr(getattr(host, 'fiche', None), 'data', None) or {}
            if title is not None and data.get('capacity') == CAPACITY_SERVICES:
                out.add(title)
    return out


def elected_guard(role, services):
    """Hosts the elected leader/reserve guard keeps up for `role` (#5914).

    #8421 (owner decision of 21/11, « hub seul au repos »): when the canon
    declares a `capacity: services` host, that always-on hub is the guard —
    it is never drained, and the elected roles may sleep and be woken by the
    adapter (#8028), so a burst host that holds or could hold the lease is no
    longer kept up. Without a services host, the leader and its first ready
    reserve are protected exactly as before.
    """
    if services:
        return set(services)
    holder = role.get('holder')
    out = {holder} if holder else set()
    reserve = next((c.get('host') for c in role.get('candidates') or ()
                    if c.get('ready') and c.get('host') != holder), None)
    if reserve:
        out.add(reserve)
    return out


def runs_interface(cfg, canons, host):
    """(interface, origin) declared for `host`, or (None, None).

    `RUNS_LENDING` is returned as such, so that the projection names why the
    runs of a lending host stay unknown; it never counts as a declaration.
    `guest` is the counting interface of such a host (#7687): the count comes
    from its host measure.

    A Host card that cannot declare (`RUNS_INVALID`) refuses first, even
    against the configuration and beside a valid card. A counting card
    (`guest`) is never downgraded to `none` by the configuration: a false
    zero there would kill a guest job. Then the per-host configuration wins
    over a non-counting Host card. Two Host cards that disagree declare
    nothing: a run count is never chosen by canon order."""
    cards = host_cards(canons, host)
    values = {getattr(getattr(card, 'policy', None), 'runs_interface', None)
              for card in cards}
    values.discard(None)
    if RUNS_INVALID in values:
        return None, None
    if any(value not in RUNS_INTERFACES and value != RUNS_LENDING
           for value in values):
        return None, None
    per_host = getattr(cfg, 'runs_interfaces', None) or {}
    configured = per_host.get(host) if isinstance(per_host, dict) else None
    if configured not in RUNS_INTERFACES:
        configured = None
    if RUNS_GUEST in values:
        if configured == RUNS_GUEST:
            return RUNS_GUEST, 'configuration'
        if values == {RUNS_GUEST}:
            return RUNS_GUEST, 'Host card'
        # a counting card beside another one: they disagree, and `none` may
        # not turn the count into a proven zero
        return None, None
    if RUNS_LENDING in values:
        # the lending marker is not a declaration: only the counting
        # interface may be added by the configuration, never `none`
        if configured == RUNS_GUEST:
            return RUNS_GUEST, 'configuration'
        return RUNS_LENDING, 'Host card'
    if configured is not None:
        return configured, 'configuration'
    if values == {RUNS_NONE}:
        return RUNS_NONE, 'Host card'
    return None, None


def _turn_open(agent):
    """#8029: a registry turn mark counts only while a runner can carry it.

    A `stopped` agent without a live lease has no runner, so no turn can run
    for it: a `turn_started_ts` left there is a turn never closed (the dry-run
    pilot-dryrun-3389, stopped since 24/10, kept ameesh-agents-1 `busy` from
    05/11 on and the hub-alone rest never drained it). The physical
    `turns_in_progress` of the reading still counts every real turn.
    """
    if not agent.get('turn_started_ts'):
        return False
    return not (agent.get('status') == 'stopped' and agent.get('lease_live') is False)


def _lot_activity(lot):
    """#9968: the instant a lot update proves work by the host's agent.

    `activity_ts`, computed by `work.activity` (see
    `storage.interface.WorkItems.lot_activity_ts`), is the last update that
    counts as work here: any update of a lot in an active state (`intake`,
    `build`), or of a waiting lot by its holder or by an unknown author. It
    keeps the last qualifying update even after a later note by another actor,
    so a third party's note on a `validated` lot neither bounds nor moves the
    quiet interval back.

    A full lot row without `activity_ts` (per-agent `items`, closed lots of
    the legacy projection) falls back to the pre-#9968 materials: an active
    state always counts; on a waiting lot only the holder's update counts
    (`updated_by`); an empty or `inconnu` author counts, since doubt never
    proves idle.
    """
    if 'activity_ts' in lot:
        return resources.finite_float(lot.get('activity_ts'))
    updated = resources.finite_float(lot.get('updated_ts'))
    if updated is None:
        return None
    if lot.get('state') in lifecycle.ACTIVE:
        return updated
    author = str(lot.get('updated_by') or '').strip()
    if not author or author == interface.UNKNOWN_ACTOR:
        return updated
    assignee = lot.get('assignee')
    if assignee is not None and author == str(assignee).strip():
        return updated
    return None


def wake_holds(lot, until):
    """A scheduled wake of an open lot keeps its host busy when it falls
    before `until`; a past wake not yet consumed holds too (no lower bound).
    #9961: `host_release.release_check` reads the same rule over the drain
    window, so the guard never lets through a window this projection ends.

    #10763: a lot under an active hold is parked; its scheduled wake is a
    poll of the holder, not work for the host. `project`, the adapter wake
    and `release_check` apply this rule only outside `held_lots`."""
    wake = resources.finite_float(lot.get('wake_ts'))
    return lot.get('state') not in DONE and wake is not None and wake < until


def held_lots(db, lots, *, cfg=None):
    """#10763: open lots parked under an active hold (any author).

    AG1 (burst, 0 min off in 24 h): codex1 re-armed an hourly wake on #10706,
    an intake lot parked by its own hold behind #10529. Each wake restarted a
    turn and the projection's `wake_holds` marked the host busy from :42 to
    :12, so the 30-minute rest was never acquired; the adapter's wake horizon
    also kept it up. A wake under a hold is a poll of the holder: it does not
    count as work for the host. #2466 still delivers the wake when the host
    runs; only the host retention/wake decision ignores it.

    The hold is the one of `planned_waits.active_holds`: it lasts until a
    lift or a state change, whatever the scheduled wake (future, due or
    passed). A wake that fell due while the host was draining neither
    releases the hold nor turns the lot into work. An unreadable hold read
    returns the empty set: doubt never hides a real wake that the old rule
    would have raised."""
    from . import canon as canon_mod
    from . import planned_waits
    candidates = []
    for lot in lots or ():
        if lot.get('state') in DONE:
            continue
        try:
            candidates.append(int(lot['id']))
        except (KeyError, TypeError, ValueError):
            continue
    if not candidates:
        return set()
    try:
        events = storage.of(db).progress.lot_hold_events(
            sorted(set(candidates)), planned_waits.HOLD_NOTE_PATTERNS)
        with canon_mod.configured_cache(cfg):
            holds = planned_waits.active_holds(
                db, events, cfg=cfg, strict=True)
    except Exception:  # noqa: BLE001 - unreadable hold never hides a wake
        return set()
    out = set()
    known = set(candidates)
    for ident in holds or {}:
        try:
            ident = int(ident)
        except (TypeError, ValueError):
            continue
        if ident in known:
            out.add(ident)
    return out


def parked_lots(lots, held_ids, *, now, horizon):
    """#10763 + #10759: the effectively parked subset of active-held lots.

    A hold parks its lot for host retention and wake decisions whatever its
    scheduled wake (future, due or passed), but two readings from #10759
    remain real wakes that must keep #9961: a live delivery/external claim
    (`planned_waits._wake_claimed`, a turn or host gesture in progress) and a
    24 h backstop falling inside `horizon` (`planned_waits.frozen_beyond`,
    the runner will deliver the deferred wake before the host could rest).
    Without a wake (`wake_ts` absent) only the claim reading applies."""
    parked = set()
    if not held_ids:
        return parked
    for lot in lots or ():
        try:
            ident = int(lot.get('id'))
        except (TypeError, ValueError):
            continue
        if ident not in held_ids:
            continue
        if planned_waits._wake_claimed(lot, now=now):
            continue
        wake = resources.finite_float(lot.get('wake_ts'))
        if (wake is None or wake > now or horizon is None
                or planned_waits.frozen_beyond(lot, horizon)):
            parked.add(ident)
    return parked


def project(reading, history, agents, lots, *, now, idle_after_s=1800,
            fresh_within=180, capacity='burst', cost_eur_h=None, holds=None,
            runs_declared=None, cost=None, latest_ts=None, rest_after_s=None,
            session_lots=(), frozen_lots=(), dormant_marks=()):
    """Pure projection. None inputs mean unreadable sources, never empty ones.

    `runs_declared` (#5905) is the `(interface, origin)` of `runs_interface`;
    without it the run count stays the undeclared placeholder. `guest`
    (#7687) counts the live offloaded jobs of the host measure, only on a
    fresh reading. `cost` (#5912): the card's cost per state (`cost_states`);
    it replaces `cost_eur_h`, the cost of the running host.

    `lots` may be the reduced open-lot projection of `work.activity` (#7327);
    `latest_ts` then carries the latest activity instant of that projection
    over every lot, closed ones included, so the quiet interval is bounded
    exactly as with the full per-agent lists. #9968: an update counts only
    when it is work for its holder (see `_lot_activity`); a note by another
    actor on a lot waiting on that actor does not reset the interval.
    `session_lots` (#9921) names the lots a host agent only holds as its
    session: their `updated_ts` does not bound the quiet interval, since
    another agent's bookkeeping on them is not work here.

    `rest_after_s` (#8029): the shorter rest of `exhausted_rest`; it replaces
    `idle_after_s` for the idle verdict only, scheduled wakes keep the
    ordinary horizon. The footprint's `idle_after_s` is the threshold applied.
    `frozen_lots` (#10759) names the lots whose due wake is currently deferred
    by an open human gate (#8285): their wake does not keep the host busy and
    their contribution to the aggregate `actionable_lots` is subtracted, since
    the runner will not run them until a human gesture or the 24 h backstop.
    `dormant_marks` (#11709) names the assigned `intake` lots of this host
    without start, attribution, note of their assignee or turn for 2 h: they
    no longer count as work of the host — no lease, no actionable contribution,
    no quiet interval, no wake — until the sweep returns them to the queue.
    They are exposed as `dormant_lots` for the view."""
    reading = reading or {}
    rest_s = idle_after_s if rest_after_s is None else min(idle_after_s, rest_after_s)
    out = resources.footprint(reading)
    dormant = set()
    for ident in dormant_marks or ():
        try:
            dormant.add(int(ident))
        except (TypeError, ValueError):
            continue
    out['dormant_lots'] = sorted(dormant)
    interface, origin = runs_declared or (None, None)
    ts = resources.finite_float(reading.get('sampled_ts'))
    fresh = ts is not None and 0 <= now - ts <= fresh_within
    runs = 0
    if interface == RUNS_NONE:
        source = 'runs_interface: %s (%s)' % (interface, origin)
    elif interface == RUNS_GUEST:
        # #7687: the count is an observation, never a default. Only a fresh
        # reading carrying a non-negative integer proves it; a missing,
        # stale or ill-typed measure leaves the runs unknown, and the release
        # refuses, instead of turning a guest job into a proven zero.
        count = reading.get('guest_jobs')
        if fresh and isinstance(count, int) and not isinstance(count, bool) \
                and count >= 0:
            runs = count
            source = 'runs_interface: %s (%s)' % (interface, origin)
        else:
            runs = None
            source = ('runs_interface: %s (%s), aucune mesure fraîche'
                      % (interface, origin))
    elif interface == RUNS_LENDING:
        source = RUNS_UNDECLARED + ' (hôte prêteur : travaux déportés non comptés)'
    else:
        source = RUNS_UNDECLARED
    cost = cost or {}
    out.update(active_turns=None, leases=None, runs=runs,
               runs_source=source, state='busy',
               idle_since=None, capacity=capacity,
               cost_eur_h=cost.get('on', cost_eur_h),
               cost_off_eur_h=cost.get('off'), cost_parts=cost.get('parts'),
               cost_source=cost.get('source'), cost_problem=cost.get('problem'),
               idle_after_s=rest_s, unknown=[])
    unknown = out['unknown']
    if not fresh:
        unknown.append('host sample stale or unreadable')
    if any(out[key] is None for key in ('reserved_cpu', 'reserved_mem_bytes')):
        unknown.append('reserved capacity unreadable')
    if (reading.get('cgroup') or {}).get('limits_readable') is not True:
        unknown.append('executor cgroup unreadable')
    turns = reading.get('turns_in_progress')
    if turns is None:
        unknown.append('active turns unreadable')
    else:
        out['active_turns'] = turns
    if agents is None or lots is None:
        unknown.append('agent/lot activity unreadable')
        return out
    # #10763: `holds` already carries the active holds of
    # `planned_waits.active_holds`; a parked lot stays held until its lift or
    # a state change, whatever its scheduled wake (future, due or passed),
    # except #10759 real wakes: a live claim or a 24 h backstop inside the
    # horizon stays held by the wake.
    held_ids = set()
    for ident in (holds or {}):
        try:
            held_ids.add(int(ident))
        except (TypeError, ValueError):
            continue
    held_lots = parked_lots(lots, held_ids, now=now,
                            horizon=now + idle_after_s)
    # #10759: a wake frozen on an open human gate (#8285) is not work the
    # runner will pick up; its host may rest while the gate guarantees the
    # resume (human answer, hold lifted) and the 24 h backstop stays outside
    # the horizon (`frozen_beyond`). A backstop falling inside the horizon
    # keeps #9961 exactly as an ordinary near wake.
    frozen = set()
    for ident in frozen_lots or ():
        try:
            frozen.add(int(ident))
        except (TypeError, ValueError):
            continue
    exempt_frozen = set()
    for lot in lots:
        try:
            ident = int(lot.get('id'))
        except (TypeError, ValueError):
            continue
        wake = resources.finite_float(lot.get('wake_ts'))
        if (ident in frozen and wake is not None and wake <= now
                and planned_waits.frozen_beyond(lot, now + idle_after_s)):
            exempt_frozen.add(ident)
    frozen_keys = {str(ident) for ident in exempt_frozen}
    dormant_keys = {str(ident) for ident in dormant}
    future_wakes = {str(lot['id']) for lot in lots
                    if lot.get('id') is not None
                    and (resources.finite_float(lot.get('wake_ts')) or 0) > now}
    today = datetime.date.fromtimestamp(now).isoformat()
    busy = bool(turns)
    since = 0.0
    leases = 0
    for agent in agents:
        required = ('lease_live', 'actionable_lots', 'unread', 'status_since_ts')
        if any(agent.get(key) is None for key in required):
            unknown.append('agent activity incomplete: %s' % agent.get('name'))
        # Runner leases live between turns. Only a lease on a lot that still
        # asks work from its holder reserves the host: `qa`, `validated`,
        # `blocked` and `waiting_human` wait on another actor, and the mail
        # that moves them is a wake cause (`return_targets`). The gesture an
        # assignee still owes there is already counted in `actionable_lots`
        # (#5161), so this never hides a due correction. #8536: a resting
        # runner's lease on a `validated` lot kept a burst host `busy` until
        # the merge, so the automatic withdrawal never fired.
        lot_lease = (agent.get('lease_live')
                     and agent.get('session_lot_state') in lifecycle.ACTIVE
                     and str(agent.get('session_work_item')) not in
                     {str(ident) for ident in held_lots})
        lot_lease = (lot_lease
                     and str(agent.get('session_work_item')) not in future_wakes
                     and str(agent.get('session_work_item')) not in frozen_keys
                     and str(agent.get('session_work_item')) not in dormant_keys)
        leases += bool(lot_lease)
        held_actions = 0
        for lot in lots:
            if lot.get('assignee') != agent.get('name'):
                continue
            try:
                ident = int(lot.get('id'))
            except (TypeError, ValueError):
                ident = None
            # #10759: only a proven contribution to `actionable_lots`
            # (`ac` lateral of operations.listing) is subtracted; a
            # follow-up, future or non-active held/frozen lot contributes
            # zero and must not mask another due lot or a due review.
            if ident in held_lots or ident in exempt_frozen or ident in dormant:
                counted = planned_waits.actionable_contribution(
                    lot, now=now, today=today)
            else:
                counted = False
            held_actions += bool(counted)
        actionable = max(0, int(agent.get('actionable_lots') or 0) - held_actions)
        # L125: passive mail (`ack`, `cc`, `broadcast`, `radar`, `ci_passif`,
        # `info`) never opens a turn on its own, so it is not a work condition
        # and not a wake cause. Counting it kept a resting burst host busy
        # forever (#8536); active `unread` still opens a turn and stays.
        busy |= bool(lot_lease or _turn_open(agent)
                     or agent.get('status') in ('running', 'working')
                     or actionable or agent.get('unread')
                     or agent.get('has_pending_prompt'))
        for key in ('status_since_ts', 'last_turn_ts', 'last_turn_recorded_ts'):
            value = resources.finite_float(agent.get(key))
            if value is not None:
                since = max(since, value)
    observed_turns = sum(bool(_turn_open(a) or
                              a.get('status') in ('running', 'working')) for a in agents)
    if turns is not None:
        out['active_turns'] = max(turns, observed_turns)
    out['leases'] = leases
    # #9921: `host_lots` also carries the lots an agent only holds as its
    # session (`session_work_item`), even when another agent or nobody is
    # assigned to them. Their bookkeeping writes (take refusals, review
    # designations, notes) are not work on this host and must not reset the
    # quiet interval. Their own assigned open lots and the closed-lot
    # `latest_ts` still bound it.
    session_only = set()
    for ident in session_lots or ():
        try:
            session_only.add(int(ident))
        except (TypeError, ValueError):
            continue
    for lot in lots:
        # #9968: only an update that is work for the lot's holder bounds the
        # interval; a third actor's note on a waiting lot does not.
        updated = _lot_activity(lot)
        try:
            only_session = lot.get('id') is not None and int(lot['id']) in session_only
            is_dormant = lot.get('id') is not None and int(lot['id']) in dormant
        except (TypeError, ValueError):
            only_session = False
            is_dormant = False
        if updated is not None and not only_session and not is_dormant:
            since = max(since, updated)
        # #10672: a wake belongs to the lot's holder and its host. A lot
        # another agent owns and this host only carries as an agent's session
        # must not keep it up: #10664's unanswered 09:04Z wake on rel-01's
        # lot held AG1 (codex1's review session) busy after staging, with no
        # turn, lease or run, and no draining request issued.
        if not only_session and not is_dormant and wake_holds(lot, now + idle_after_s):
            try:
                ident = int(lot.get('id'))
            except (TypeError, ValueError):
                ident = None
            wake = resources.finite_float(lot.get('wake_ts'))
            # #10763: a lot parked under an active hold polls its holder; its
            # scheduled wake does not keep the host up. #10759: only a due
            # wake (wake <= now) positively frozen on an open human gate whose
            # backstop stays beyond the horizon releases the host; a future or
            # near-backstop wake keeps #9961.
            if ident in held_lots:
                pass
            elif ident not in exempt_frozen or wake is None or wake > now:
                busy = True
    # Closed lots are absent from the reduced projection: their latest update
    # is carried separately, or a close would not reset the quiet interval.
    latest = resources.finite_float(latest_ts)
    if latest is not None:
        since = max(since, latest)
    if busy or unknown:
        return out
    # Walk backwards only through the uninterrupted, quiet suffix. Do not
    # infer inactivity across a missing sample, even on a currently fresh host.
    cursor = now
    quiet_since = None
    for sample in sorted(history or [], key=lambda r: r.get('sampled_ts') or 0,
                         reverse=True):
        stamp = resources.finite_float(sample.get('sampled_ts'))
        if stamp is None or stamp > cursor:
            continue
        if (cursor - stamp > fresh_within or sample.get('turns_in_progress') != 0
                or (sample.get('cgroup') or {}).get('limits_readable') is not True):
            break
        quiet_since = stamp
        cursor = stamp
    if quiet_since is None:
        unknown.append('quiet sample history unavailable')
        return out
    out['idle_since'] = max(quiet_since, since)
    if now - out['idle_since'] >= rest_s:
        out['state'] = 'idle'
    return out


def exhausted_rest(cfg, db, members, startable, exhausted=None):
    """#8029: the canon's `veille.repos_epuise_s` when every project served by
    `members` (the agents placed on one host) has an exhausted roadmap, else
    None (the ordinary rest applies).

    Canon §4: there is no exhausted roadmap while a lot waits. `startable` is
    a callable returning the unassigned startable lots and the ready baskets
    (#9912: a basket waiting for a taker is work, as for the sleep of
    `file_decoupage`, #8119), None if unreadable; one in a served project, or
    without a project, keeps the ordinary rest. `exhausted` (#9912) is
    `file_decoupage.exhausted_projects` bound to `db` by default; a view
    passes a cached one so each project is read once, not once per host.
    Any doubt (unreadable canon or lots, an agent with no declared project,
    no agent at all) also keeps it: a shorter rest is earned, never assumed.
    The guards of the idle verdict (turns, leases, mail, quiet samples) and
    of the adapter's stop are unchanged."""
    from . import file_decoupage, mechanics, projects as projects_mod
    try:
        rest = mechanics.configured(cfg).veille_repos_epuise_s
    except Exception:  # noqa: BLE001 - unreadable canon: ordinary rest
        return None
    if rest is None or not members:
        return None
    served = set()
    for agent in members:
        names = projects_mod.agent_projects(agent)
        if not names:
            return None
        served.update(names)
    lots = startable()
    if lots is None:
        return None
    for lot in lots:
        project = projects_mod.lot_project(lot)
        if project is None or project in served:
            return None
    if exhausted is None:
        def exhausted(projects):
            return file_decoupage.exhausted_projects(db, projects)
    if exhausted(sorted(served)) != served:
        return None
    return float(rest)


def view_startable(db, now):
    """#8029: the `startable` callable of `exhausted_rest` for one view, read
    once and only for a host that may rest shorter. #9912: the ready baskets
    (`work.backlog`) count as waiting work, as for the sleep of
    `file_decoupage` (#8119). Any failed read is None: doubt keeps the
    ordinary rest. #11114: an item the take cannot assign (external
    executor, live pilot hold, team without a wakeable agent) is not waiting
    work."""
    cache = []

    def startable():
        if not cache:
            from . import host_release, take_refusals
            try:
                st = storage.of(db)
                rows = st.operations.open_lots_activity(None)
                waiting = list(host_release.startable_unassigned_lots(
                    db, rows, now=now, strict=True))
                waiting.extend(st.work.backlog(open_only=True, limit=200,
                                               ready_only=True) or ())
                # #11114: only what the take could assign holds the rest; a
                # failed read of the filter keeps every item counted.
                try:
                    exempt = take_refusals.rest_untakeable(db, waiting, now=now)
                except Exception:  # noqa: BLE001 - doubt keeps the refusal
                    exempt = set()
                waiting = [item for item in waiting
                           if int(item["id"]) not in exempt]
                cache.append(waiting)
            except Exception:  # noqa: BLE001 - doubt keeps the ordinary rest
                cache.append(None)
        return cache[0]
    return startable


def view_exhausted(db):
    """#9912: `file_decoupage.exhausted_projects` cached per view, so each
    project's roadmap is read once, not once per host. A failed read is
    cached as doubt (None) for the projects it covered."""
    cache = {}

    def exhausted(projects):
        from . import file_decoupage
        missing = [p for p in projects if p not in cache]
        if missing:
            got = file_decoupage.exhausted_projects(db, missing)
            for p in missing:
                cache[p] = None if got is None else p in got
        if any(cache[p] is None for p in projects):
            return None
        return {p for p in projects if cache[p]}
    return exhausted


def apply_release(footprint, control):
    """#4148: overlay the host lifecycle release state on an A footprint.

    Read-only. `idle-drained` means claims are closed and the adapter may have
    released the resource; `draining` means the withdrawal is in progress and
    no proof of release exists yet. An `available` host keeps the projection's
    own busy/idle state. `runs` stays A's measurement (never the adapter).
    """
    out = dict(footprint)
    release = {
        'generation': control.get('generation'),
        'mode': control.get('mode'),
        'state': control.get('release_state') or 'busy',
        'hook_state': control.get('hook_state'),
        # #5932: explicit asynchronous wait of the adapter (queued request).
        'wait_state': control.get('hook_wait_state'),
        'wait_ts': control.get('hook_wait_ts'),
        'claims_open': bool(control.get('claims_open', True)),
        'automatic': bool(control.get('automatic')),
        'requested_ts': control.get('requested_ts'),
        'released_ts': control.get('released_ts'),
        'error': control.get('release_error'),
        'error_state': control.get('release_error_state'),
        'error_ts': control.get('release_error_ts'),
    }
    mode = control.get('mode')
    if mode == 'lost':
        out['state'] = 'draining'
        out['unknown'] = list(out.get('unknown') or []) + ['host lost']
    elif mode == 'returning':
        # claims closed: still withdrawing; claims open: the host is busy
        # again (agents are coming back), never idle.
        out['state'] = 'busy' if release['claims_open'] else 'draining'
    elif mode == 'draining':
        out['state'] = ('idle-drained' if release['state'] == 'idle-drained'
                        else 'draining')
    out['release'] = release
    return out


#: #5912 (study #5900 §4): the billed parts of a host, in EUR/h. A powered
#: off (archived) VM stops paying `calcul`; its disk and reserved IP stay
#: billed. Standby is billed as running, so it has no state of its own here.
COST_PARTS = ('calcul', 'disque', 'ip')


def cost_states(cards):
    """#5912: the cost of a host on and off, from the first readable card.

    `tarif: {calcul_eur_h, disque_eur_h, ip_eur_h, source}` gives both states;
    a card with only the older `tarif_eur_h` gives the running cost alone (off
    unknown). A `tarif` with a missing or negative part prices nothing: its
    problem is shown, never a partial sum. None when no card prices the host.
    """
    problem = None
    for card in cards:
        tarif = card.get('tarif')
        if tarif is None:
            continue
        if not isinstance(tarif, dict):
            problem = problem or '`tarif`: a mapping expected'
            continue
        parts = {k: resources.finite_float(tarif.get(k + '_eur_h')) for k in COST_PARTS}
        bad = [k + '_eur_h' for k, v in parts.items() if v is None or v < 0]
        if bad:
            problem = problem or '`tarif`: %s missing or negative' % ', '.join(bad)
            continue
        source = str(tarif.get('source') or '').strip()[:200] or None
        return {'on': round(sum(parts.values()), 6),
                'off': round(parts['disque'] + parts['ip'], 6),
                'parts': parts, 'source': source, 'problem': None}
    values = [resources.finite_float(c.get('tarif_eur_h')) for c in cards]
    legacy = next((v for v in values if v is not None and v >= 0), None)
    if legacy is None and problem is None:
        return None
    source = next((str(c.get('tarif_source')).strip()[:200] for c in cards
                   if c.get('tarif_source')), None)
    return {'on': legacy, 'off': None, 'parts': None, 'source': source,
            'problem': problem}


def no_agent_reason(cards):
    """#7727: why these Host cards say no agent is admitted, or None.

    `policy.max_agents: 0` retires a host (the mesh server, for instance) and
    `staging.kind: server` marks the server of the staging sequence. The
    strictest `max_agents` wins across cards, as in `resources.host_limits`:
    one zero is enough, never averaged away by another card. An explicit
    `capacity: none` is accepted as well for a host that wants to opt out
    without changing its policy."""
    reason = None
    for card in cards or ():
        if not isinstance(card, dict):
            continue
        if card.get('capacity') == CAPACITY_NONE:
            reason = reason or 'capacity: none'
        policy = card.get('policy')
        if isinstance(policy, dict):
            value = policy.get('max_agents')
            if isinstance(value, int) and not isinstance(value, bool) and value == 0:
                reason = 'max_agents: 0'
        staging = card.get('staging')
        if isinstance(staging, dict) and staging.get('kind') == 'server':
            reason = reason or 'staging.kind: server'
    return reason


def capacities(canons, names, *, protected=(), baseline_hosts=0):
    """Explicit cards plus critical elected leaders/reserves when underspecified.

    A host that admits no agent (#7727) is `none`, outside the count: it can
    neither fill the baseline nor be proposed as a burst candidate. A
    `capacity: services` host (#8030) is `services`, outside both too: it is
    the always-on hub, and `elected_guard` keeps it in place of the elected
    leader/reserve when one is declared (#8421).

    `costs` maps each host to its `cost_states` (None when unpriced)."""
    out, costs = {}, {}
    for name in names:
        cards = [getattr(getattr(card, 'fiche', None), 'data', None) or {}
                 for card in host_cards(canons, name)]
        if any(c.get('capacity') == CAPACITY_SERVICES for c in cards):
            out[name] = CAPACITY_SERVICES
        elif no_agent_reason(cards):
            out[name] = CAPACITY_NONE
        else:
            out[name] = ('baseline' if any(c.get('capacity') == 'baseline' for c in cards)
                         else 'burst')
        costs[name] = cost_states(cards)
    if sum(v == 'baseline' for v in out.values()) < baseline_hosts:
        for name in protected:
            if name in out and out[name] in CAPACITY_CLASSES:
                out[name] = 'baseline'
    return out, costs


def _can_prove_idle(reading, *, now, fresh_within):
    """The reading alone still leaves room for an idle verdict (#4178).

    Mirrors the unknown conditions of `project`: a sample that is stale,
    turns that are running or unreadable, limits that are unreadable, or a
    reservation that cannot be read already rules idleness out. Those hosts
    do not need their agents' full lot lists."""
    reading = reading or {}
    ts = resources.finite_float(reading.get('sampled_ts'))
    if ts is None or not 0 <= now - ts <= fresh_within:
        return False
    if reading.get('turns_in_progress') != 0:
        return False
    if (reading.get('cgroup') or {}).get('limits_readable') is not True:
        return False
    footprint = resources.footprint(reading)
    return (footprint['reserved_cpu'] is not None
            and footprint['reserved_mem_bytes'] is not None)


def _complete_canons(cfg, canons):
    """`canons` when it holds every configured canon, once each; else None.

    `load_configured` skips an unreadable canon and a duplicate id, where
    `from_config_all` refuses both: only an equal count proves the same list.
    """
    from . import canon as canon_mod
    try:
        entries = canon_mod.configured(cfg)
    except Exception:  # noqa: BLE001 - unreadable configuration: own read
        return None
    canons = list(canons or ())
    if not entries or len(canons) != len(entries):
        return None
    if len({getattr(c, 'id', None) for c in canons}) != len(canons):
        return None
    return canons


def snapshot(cfg, db, canons, readings, *, now=None, listing=None, controls=None,
             guards=False, history_s=None, hosts=None):
    """Read all common sources once, then project each host. No mutations.

    `history_s` extends the quiet evidence window for adapter hysteresis; it
    does not change the native idle threshold or forgive sample gaps.

    `controls` (#4148): the host_lifecycle rows, mapping host to row, when the
    caller already read them. The release state then overlays the footprint
    (draining/idle-drained, declared runs); without them the projection stays
    the read-only A view.

    `guards` (#5914): always read the elected leaders and reserves, even when
    explicit `capacity: baseline` cards fill the baseline. The automatic
    drain needs `baseline_guard` for its one host whatever the other cards say.

    `hosts` (#7327): project only these hosts. Their readings are the only
    ones that can prove idle, so only their agents' lots are read; a caller
    that shows one host no longer pays the whole fleet's activity. The
    capacity/baseline election still reads every configured host name (it is
    cheap and keeps the projection identical for the requested hosts).
    """
    from . import canon as canon_mod
    from . import planned_waits
    from . import unstarted
    now = time.time() if now is None else now
    idle_s = max(1.0, float(cfg.idle_after_s))
    fresh = staleness_s(cfg.resource_interval)
    known = readings
    if hosts is not None:
        wanted = {str(host) for host in hosts}
        readings = {host: reading for host, reading in readings.items()
                    if host in wanted}
    names = set(known) | {h.title for c in canons for h in c.hosts}
    protected = set()
    agents = lots = None
    latest = {}
    holds = {}
    dormant = set()
    candidates = {host for host, reading in readings.items()
                  if _can_prove_idle(reading, now=now, fresh_within=fresh)}
    try:
        agents = storage.of(db).operations.listing() if listing is None else listing
        # One aggregate read for every agent whose host can still prove idle
        # (#7327): the per-agent `items` read cost seconds per agent on the
        # live mesh, and the workstation timed out on a one-host view. The
        # Aggregate still includes closed lots through `latest_updated_ts`:
        # a close that is the holder's work resets the quiet interval, and a
        # truncated list cannot prove an idle host. #9968: the projection
        # already drops a third actor's update on a lot waiting on that actor,
        # for both `latest_updated_ts` and the per-lot `activity_ts` below.
        # A host whose own reading already excludes rest only needs the
        # session lot, for the lease count and the hold filter: its full
        # per-agent lists cost seconds per view and cannot change the verdict
        # (#4178, taking back 9b11d526b after its revert b207dbce5).
        wanted_agents = [agent['name'] for agent in agents
                         if agent.get('host') in candidates]
        activity = (storage.of(db).work.activity(wanted_agents, limit=1000)
                    if wanted_agents else {})
        lots = {}
        for agent in agents:
            if agent.get('host') not in candidates:
                lots[agent['name']] = []
                continue
            row = activity.get(agent['name']) or {}
            lots[agent['name']] = row.get('open')
            latest[agent['name']] = row.get('latest_updated_ts')
        by_id = {int(lot['id']): lot for rows in lots.values() if rows is not None
                 for lot in rows}
        for agent in agents:
            # Only the hosts of `readings` are projected: the session lot of
            # an agent elsewhere feeds neither a lease count nor a hold filter
            # of this view (one read per agent of the mesh, #4377).
            if agent.get('host') not in readings:
                continue
            ident = str(agent.get('session_work_item') or '')
            if ident.isdigit() and int(ident) not in by_id:
                row = storage.of(db).work.get(int(ident))
                if row is not None:
                    by_id[int(ident)] = row
        ids = {ident for ident, lot in by_id.items() if lot.get('state') not in DONE}
        gate = None
        if ids:
            events = storage.of(db).progress.lot_hold_events(
                sorted(ids), planned_waits.HOLD_NOTE_PATTERNS)
            # #10763: any active hold parks its lot, not only a pilot's, and
            # until its lift or a state change whatever the wake (due or
            # passed included). Without seeding the canon cache, the read
            # reloads the canons once per hold author (14 reads, ~6 s on the
            # live mesh), which dominated the same projection.
            with canon_mod.configured_cache(cfg, canons):
                active = planned_waits.active_holds(
                    db, events, cfg=cfg, strict=True, agents=agents)
            holds = {}
            for ident, by_author in (active or {}).items():
                try:
                    ident = int(ident)
                except (TypeError, ValueError):
                    continue
                if ident not in by_id:
                    continue
                chosen = max((by_author or {}).values(),
                             key=lambda hold: float(hold.get('since') or 0.0),
                             default=None)
                if chosen is not None:
                    holds[ident] = chosen
            # #10759: read the human gates once for the due wakes of open lots.
            # Any unreadable source leaves `gate` None: the wake then keeps
            # holding the host (#9961), never a rest on uncertain evidence.
            due_ids = set()
            for ident in ids:
                row = by_id.get(ident) or {}
                wake = resources.finite_float(row.get('wake_ts'))
                if (wake is not None and wake <= now
                        and now - wake < planned_waits.FROZEN_WAKE_MAX_DEFER_S):
                    due_ids.add(ident)
            if due_ids and not planned_waits.mediated_mode(db, cfg):
                try:
                    from . import decisions as decisions_mod
                    with canon_mod.configured_cache(cfg, canons):
                        routes = planned_waits._runtime_human_routes(
                            db, cfg, agents=agents)
                    requests = decisions_mod.pending(db, now)
                    enrolled = planned_waits.mediated_executor_hosts(db)
                    if enrolled is not None:
                        gate = {'active': active, 'requests': requests,
                                'executors': routes, 'enrolled': enrolled}
                except Exception:  # noqa: BLE001 - doubt keeps #9961
                    gate = None
        # #11709 : les lots dormants (attribués, jamais démarrés depuis 2 h)
        # ne retiennent plus leur hôte ; une seule marque par lecture, le même
        # prédicat que le balayage `unstarted.sweep`.
        open_lots = [lot for rows in lots.values() if rows is not None
                     for lot in rows]
        dormant = unstarted.marks(open_lots, agents, now=now, holds=holds)
        if dormant:
            # #11746 : les attentes déclarées (dépendance, engagement, paquet,
            # décision) sont relues pour les seuls candidats, comme le
            # balayage ; une lecture en échec garde l'hôte (aucune marque).
            pre = [lot for lot in open_lots if int(lot['id']) in dormant]
            try:
                waits = planned_waits.read(db, pre, now=now, holds={})
            except Exception:  # noqa: BLE001 - doubt keeps the host held
                waits = None
            dormant = (set() if waits is None else unstarted.marks(
                pre, agents, now=now, holds=holds, waits=waits))
    except Exception:  # unavailable inputs must prevent an idle verdict
        agents = None
        gate = None
        dormant = set()
    capacity, costs = capacities(canons, names, protected=protected,
                                 baseline_hosts=cfg.baseline_hosts)
    # Ordinary views need elections only for an underspecified baseline
    # (#4178). The A3 alert projection also needs guards only while
    # baseline_oversized is possible: more hosts than the baseline can still
    # prove idle. Below that, no reclassification proposal can name a
    # candidate and the election would be discarded (seconds per 30 s pass).
    underspecified = (sum(v == 'baseline' for v in capacity.values())
                      < cfg.baseline_hosts)
    # #8421: with no baseline (0), no idle host can exceed it and the alert
    # projection has no candidate to reclassify: the election read is useless.
    oversized_possible = (listing is not None and cfg.baseline_hosts > 0
                          and len(candidates) > cfg.baseline_hosts)
    if agents is not None and (guards or underspecified or oversized_possible):
        from . import election, host_lifecycle
        services = {name for name, value in capacity.items()
                    if value == CAPACITY_SERVICES}
        try:
            # #4377: the canons of this view, when every configured canon is
            # among them, are the list `critical_names` would load again
            # (`from_config_all`, 1 to 2.4 s); a partial list keeps its own
            # all-or-nothing read.
            complete = _complete_canons(cfg, canons)
            for name in host_lifecycle.critical_names(cfg, db, canons=complete):
                # #8421: a services host takes the guard's place; without one,
                # the elected leader and its ready reserve stay protected.
                protected |= elected_guard(election.status(db, name), services)
        except Exception:  # unavailable inputs must prevent an idle verdict
            agents = None
        capacity, costs = capacities(canons, names, protected=protected,
                                     baseline_hosts=cfg.baseline_hosts)
    startable = view_startable(db, now)
    exhausted = view_exhausted(db)

    out = {}
    for host, reading in readings.items():
        members = ([a for a in agents if a.get('host') == host]
                   if agents is not None else None)
        host_lots = [] if members is not None else None
        latest_ts = None
        for agent in members or []:
            rows = lots.get(agent['name'])
            if rows is None:
                host_lots = None
                break
            host_lots.extend(rows)
            # Closed lots are not in `open`; their last update still bounds
            # the quiet interval, as the full per-agent list did before.
            stamp = resources.finite_float(latest.get(agent['name']))
            if stamp is not None:
                latest_ts = stamp if latest_ts is None else max(latest_ts, stamp)
        session_only = set()
        if host_lots is not None:
            present = {lot['id'] for lot in host_lots}
            for agent in members or []:
                ident = str(agent.get('session_work_item') or '')
                if ident.isdigit() and int(ident) in by_id and int(ident) not in present:
                    host_lots.append(by_id[int(ident)])
                    present.add(int(ident))
                    # #9921: this lot is here only as the agent's session, not
                    # as work assigned on this host: its bookkeeping updates
                    # are not activity here (see `project`).
                    session_only.add(int(ident))
        # History can only shorten a quiet interval: a reading that already
        # excludes rest does not need the samples read (#4178).
        history = None
        if host in candidates:
            try:
                history = storage.of(db).hosts.since(host, max(idle_s, history_s or 0) + fresh)
            except Exception:
                history = None
        rest_s = None
        if host in candidates and capacity[host] == 'burst' and host_lots is not None:
            rest_s = exhausted_rest(cfg, db, members, startable, exhausted)
        frozen = {}
        if gate is not None and host not in gate['enrolled'] and host_lots is not None:
            frozen = planned_waits.frozen_wake_gates(
                host_lots, gate['active'], gate['requests'], now=now,
                executors=gate['executors'])
        out[host] = project(reading, history, members, host_lots, now=now,
                            idle_after_s=idle_s, fresh_within=fresh,
                            capacity=capacity[host], cost=costs.get(host), holds=holds,
                            latest_ts=latest_ts, rest_after_s=rest_s,
                            session_lots=session_only, frozen_lots=frozen,
                            dormant_marks=dormant,
                            runs_declared=runs_interface(cfg, canons, host))
        out[host]["baseline_guard"] = host in protected
        control = (controls or {}).get(host) if isinstance(controls, dict) else None
        if control is not None:
            out[host] = apply_release(out[host], control)
    return out


def cost_line(value):
    """#5912: `cost on X EUR/h (≈ Y EUR/month), off Z EUR/h …` of a footprint."""
    def money(v):
        return 'unknown' if v is None else '%g EUR/h (%.2f EUR/month)' % (v, v * 730)
    on, off = value.get('cost_eur_h'), value.get('cost_off_eur_h')
    if on is None and off is None and not value.get('cost_problem'):
        return 'cost unknown EUR/h'
    text = 'cost on %s, off %s' % (money(on), money(off))
    parts = value.get('cost_parts')
    if parts:
        text += ' [%s]' % ', '.join('%s %g' % (k, parts[k]) for k in COST_PARTS)
    if value.get('cost_source'):
        text += ' (source: %s)' % value['cost_source']
    if value.get('cost_problem'):
        text += ' (card: %s)' % value['cost_problem']
    return text


def line(value):
    """Shared text for hosts, show and doctor; missing reservations say unknown."""
    def fmt(key):
        v = value.get(key)
        return 'unknown' if v is None else '%g' % v
    release = value.get('release') or {}
    detail = ''
    if release:
        wait = ''
        if release.get('wait_state'):
            wait = ', waiting for %s%s' % (
                release.get('wait_state'),
                ' since %ds' % int(max(0.0, time.time() - release['wait_ts']))
                if release.get('wait_ts') else '')
        if release.get('wake_held'):
            # #11822: the VM adapter holds the power-on; its reason and start.
            wait += ', wake held%s: %s' % (
                ' for %ds' % int(max(0.0, time.time() - release['wake_held_ts']))
                if release.get('wake_held_ts') else '',
                str(release['wake_held'])[:120])
        detail = ('; release %s (hook %s), claims %s%s%s%s' % (
            release.get('state') or '?', release.get('hook_state') or 'none',
            'open' if release.get('claims_open') else 'closed',
            ', automatic' if release.get('automatic') else '',
            wait,
            ', error: ' + str(release.get('error'))[:120]
            if release.get('error') else ''))
    return ('footprint  : %s (%s); reserved CPU %s, memory %s bytes; '
            'used CPU %s, memory %s bytes; turns %s; leases %s; runs %s (%s); '
            '%s%s%s' % (
                value['state'], value['capacity'], fmt('reserved_cpu'),
                fmt('reserved_mem_bytes'), fmt('used_cpu'), fmt('used_mem_bytes'),
                fmt('active_turns'), fmt('leases'), fmt('runs'), value['runs_source'],
                cost_line(value), detail,
                '; unknown: ' + ', '.join(value['unknown'])
                if value['unknown'] else ''))
