# Capacity and delivery forecasts

`ameesh work plan --capacity-plan snapshot.json` prints an inspectable JSON
forecast (`ameesh-capacity-plan/1`). It computes UTC start/end times, host and
slot allocation, epic bounds, start waves and a critical chain including
resource/footprint contention. It does not dispatch runs or change saved dates.
AI implementation, review and QA consume run slots; only explicit decisions,
physical checks and external waits add human delays. Agent durations are elapsed
minutes, with continuous AI availability, rather than human working days; human
gates and human-executed lots follow the Member calendars described below.

Since #9791 the same command also publishes a p50 and a p80 date, both per
WorkPackage milestone and for the whole portfolio, the budget bound on slots
and host admission windows. Dates are deterministic: the p50 schedule is the
published `lots` list, and the p80 schedule runs the same scheduler with the
p80 durations.

A standalone snapshot contains the graph and capacity:

```json
{
  "now": 1800000000,
  "hosts": [{"name": "worker", "slots": 2, "reservations": {"acme": 1}}],
  "project_classes": {"acme": 1},
  "approver_minutes": {"product-owner": 120},
  "lots": [
    {"id": 1, "project": "acme", "repository": "acme/app", "epic": "pricing",
     "estimate_minutes": 60, "created_ts": 1, "footprint_paths": ["src/base"]},
    {"id": 2, "project": "acme", "repository": "acme/app", "epic": "pricing",
     "estimate_minutes": 90, "created_ts": 2, "footprint_paths": ["src/pricing"],
     "depends_on": [1], "gates": [{"approver": "product-owner"}]}
  ],
  "history": [{"estimate_minutes": 240, "actual_minutes": 357, "late": false}],
  "deadline_ts": 1800021600
}
```

`depends_on` is directional: a lot lists its prerequisites. Alternatively,
`links` contains `{source, target, kind}` entries: `depends_on`,
`conflicts_with`, `part_of`, `duplicates`, `supersedes`. The last two annotate
rather than block execution; omit already deduplicated/superseded work from
the runnable graph. Unknown prerequisites and cycles are errors. Use the
`epic` field for an epic that is not itself a runnable lot.

An `epic` that is an integer lot of the snapshot (or the target of a
`part_of` link) makes that lot a container (#9790), unless it is completed:
it takes no slot and its own `estimate_minutes` is ignored (it may be
omitted); its entry carries `container: true`, its `parts`, and spans from
its first part's start to its last part's end. Its parts wait for its own
prerequisites, and lots depending on it wait for its last part. A part
depending on its container is a cycle. A string `epic` only groups lots. In
`--project` mode, `part_of` links between lots make the same containers.

The duration multiplier is the median recorded actual/estimated ratio in the
same type/size cohort, falling back to type then all history. Late estimates
are excluded. Every result includes the ratio and sample count. With no
history, the estimate remains unchanged. Existing recorded actuals measure
wall time; if they include human waits, that cohort can overstate AI run
time when explicit gates are added. Use phase-specific standalone history
when available, and inspect the published multiplier before promising dates. Completed lots need no estimate.

To read current project work and actuals directly:

```sh
ameesh work plan --project acme --capacity-plan capacity.json > forecast.json
```

In this mode the file supplies `now`, `hosts`, policies, classes, approver
delays and optional per-lot gate/resource overrides. The database supplies
the open lots, blocking dependencies, footprints, epic links, estimates and
recorded actuals. Per-lot overrides may contain `gates`, `host`, `slot`,
`priority_class` and `not_before_ts`; they cannot replace the live graph or
estimates. External open prerequisites must be included in a standalone
cross-project snapshot. A blocked lot or pending decision needs explicit
wait details; otherwise the forecast fails with the lot number.

Slots reserved for a project or repository cannot be borrowed by another.
Reservation keys are those of the live dispatcher (below): `project:<p>`
and `class:<priority>`; a bare name still means a project or repository.
In `--project` mode a host without `reservations` in the file takes those of
its Host records. Unreserved slots are shared. Among eligible lots admission
uses ascending priority class, then creation time, then ID. Existing runs are placed first;
there is no implicit one-run-per-repository restriction. In-progress lots may
pin `host` and `slot`; their elapsed time is subtracted from the calibrated
duration (at least one second remains when overdue). If existing runs cannot
fit the supplied capacity, fix the snapshot instead of silently delaying them.

Overlapping footprints in the same repository serialize runs, as do explicit
conflicts. Optional `policies` keyed by repository accept `shared_paths` and
`unknown_footprint: "repository"`; without the latter unknown footprints do
not hold the whole repository. Gates do not occupy slots. A gate's
`response_minutes` overrides its approver's delay. An unanswered gate is expected at `requested_ts` plus its response delay
(or prerequisite completion plus that delay if not requested yet), never
earlier than prerequisite completion or now. Time already spent waiting
therefore reduces the remaining wait. An
`answered_ts` removes the forecast wait. Multiple gates may proceed in parallel.

After a merge, gate answer or capacity change, supply the new snapshot (and
advance `now`) and compare against the saved result:

```sh
ameesh work plan --capacity-plan updated.json --previous-plan forecast.json
```

The output names every moved lot and its old/new times. A completed lot uses
`completed_ts`; no run slot is retained. This standalone command does not
register a background subscriber. For automatic publication from live
project inputs, configure the notification pass described below.

For an unmet `deadline_ts`, the forecast tries adding unreserved slots on an
additional host and returns the smallest tested feasible capacity. This is a
feasible greedy list schedule, not a proof of optimality. Added slots cannot
speed a serial dependency, gate, footprint conflict, or host-pinned run. A
null `required_slots` includes an explanation; adding capacity to a specific
existing host can be evaluated by changing its `slots` explicitly. The
critical chain describes this allocation, rather than a resource-free CPM
path. Calendar dates and epic delivery bounds inherit these assumptions.

## Human calendars and budget (#9791)

A gate approver or a lot executed by a person is dated on that Member's
calendar, read from the canon Member card (#9787): `timezone`,
`working_hours` (weekday to `HH:MM-HH:MM` intervals), `capacity` (percentage
from 0 to 100) and `absences` (inclusive ISO date ranges). A Member without
`working_hours` keeps the legacy 08:00-20:00 local day. A standalone snapshot
carries the same fields, with `HH:MM-HH:MM` or `[start_minute, end_minute]`
intervals:

```json
{
  "members": {
    "human:smichea": {"timezone": "Europe/Paris",
                      "working_hours": {"mon": ["09:00-12:00", "14:00-18:00"]},
                      "capacity": 60,
                      "absences": [{"start": "2026-12-20", "end": "2027-01-04"}]}
  },
  "budget": {"usd_per_hour": 40, "slot_cost_usd_hour": 4},
  "hosts": [{"name": "worker", "slots": 2,
             "cost_usd_hour": 5,
             "windows": ["mon-fri 09:00-17:00 Europe/Paris"]}]
}
```

A lot is human when its `executor`, `assignee` or `external_executor` is
`human:<id>` or a name that resolves to a Member card. Its estimate is then
working time: the run starts inside the Member's next working interval, pauses
outside the hours and during absences, and `capacity` scales the required
working time (50 % takes twice the intervals). A started human lot subtracts
only the working time already elapsed. A gate whose `approver` has a Member
calendar treats `response_minutes` as working time from `requested_ts`; an
unanswered gate still cannot end before its lot is ready. Without a calendar
the previous flat elapsed delay is kept and a `human-calendar-missing` warning
names the lot. A gate may also carry an inline `calendar` with the same fields.

`budget.usd_per_hour` bounds the concurrent agent cost. Each run consumes
`hosts[].cost_usd_hour`, else `budget.slot_cost_usd_hour`, for its whole
duration; a run that would exceed the sum waits for an overlapping run to end.
An explicit `cost_usd_hour: 0` marks a deliberately free host. Without any
per-slot cost the budget is published as `modelled: false` with a
`budget-unpriced` warning, and it does not delay anything. A *partial* price
model is refused: a host with no cost while others are priced (and no default
rate) would otherwise be free under a budget the caller believes enforced. A
single run priced above the budget is an error. When the budget is modelled
only through per-host costs, additional capacity for a deadline cannot be
priced and is not proposed (`deadline.reason` says to set
`budget.slot_cost_usd_hour`): a new host must never bypass the cap.

A host may publish admission `windows` (same
`"mon-fri 09:00-17:00 Europe/Paris"` format as `capacity_guard`). Runs start
and end inside them, and time outside a window does not consume the run's
duration. No `windows` means 24/7; an empty list means the host never opens.
Windows are read from the capacity settings file, never from the live Host
records.

## Milestones, portfolio and p50/p80 (#9791)

The forecast runs the same scheduler twice: once with each lot's p50
duration, once with its p80. The published `lots`, `end` and `critical_path`
are the p50 schedule; `p80_end_ts` and `p80_end` are its p80 counterpart. The
deadline test uses the later of the two ends and reports its `basis` (`p50` or
`p80`); added slots are accepted only when that cautious end meets the
deadline.

A lot's duration comes from, in order:

1. `p50_minutes` and `p80_minutes` on the lot (standalone snapshot only);
2. for a human lot, its `estimate_minutes` (the reference table has no human
   profile yet), with p80 equal to p50;
3. the published reference table, when it has a group for the lot's `type`,
   `change_size`, executor `host` and `harness`: its `median_minutes` is p50
   and its `p80_minutes` is p80;
4. otherwise the cohort-calibrated estimate, with p80 equal to p50.

`reference` must carry `schema: "ameesh-estimate-reference/1"` or
`"ameesh-estimate-reference/2"` (the table published since #9774, read through
the same `groups`); publish it
with the normal estimate tooling, not in this file. `reference_meta` may name
its `id`, `published_ts` and `published_by`. The output `reference` object says
whether a table was used; a missing table adds a `reference-missing` warning,
and no dispersion is invented.

A WorkPackage milestone is the package of kind `milestone` reached from a
lot's `package_id` (or `package`) through `parent`. A standalone snapshot may
instead set the lot's `milestone` or declare
`milestones: [{"id": "...", "lots": [1, 2]}]`. `packages` supplies `id`,
`kind`, `title`, `parent` and `responsible`. Each output milestone row carries
`p50` and `p80` with `start_ts`, `end_ts`, `start`, `end`, and `date` (the
local day of `end` in the responsible Member's timezone, else UTC), plus the
attached `lots`, `basis` (`reference`, `calibrated`, `estimate`, `mixed`,
`partial`), `reference` (whether the basis is the table) and, when undated, a
`reason`. `portfolio` spans every open lot of the project.

With `--project`, the live database supplies the lots, the WorkPackage
hierarchy and the current reference table; Member cards come from the loaded
canons; recorded actuals come from `estimates.report` as before. Everything
else (hosts, `now`, budget, windows, policies, gate details, overrides) comes
from the settings file.

An Application card may select its roadmap cards with `roadmap_projects`, a
list of qualified Project IDs. If the list is absent, active Project cards
whose `execution_project` equals the Application ID are selected. An explicit
empty list selects none. If neither declaration selects a card, the legacy
`project_planning.<app>.roadmap_project` host setting remains a fallback and
emits `roadmap-host-fallback`. An unreadable selection emits
`roadmap-unreadable`; it does not silently use the host fallback.

For every selected Project the forecast emits `proposals`: `ameesh-project-decision/1` documents with
`operation: "propose-target"`, one per roadmap milestone whose capacity
milestone is dated, `data: {milestone, date}` where `date` is the p50 day
(`precision: "day"`) or the p50 to p80 window (`precision: "window"`). They
are published for `revise-forecast` to consume; the forecast never applies
them. Without a matching or dated capacity milestone, `proposal_notes` says
why. A standalone snapshot uses `roadmaps: [{id, revision, version,
milestones, delivery_milestone}]` (the older single `roadmap` remains supported); the delivery milestone falls back to the
portfolio span.

Warnings are deduplicated and carry a `code`: `human-calendar-missing`,
`budget-unpriced`, `reference-missing` and `milestone-undated`. Invalid
inputs still raise instead of producing a plan.

## Live reservations (#5601)

A Host record may keep some of its `policy.max_agents` places for a project
or a priority class:

```yaml
policy:
  max_agents: 6
  slot_reservations: {"project:nexlink": 2, "class:1": 1}
```

`project:<p>` is filled by an agent of project `<p>` (its canon `projects`,
else its team), whatever its next turn: a reviewer with review mail only is
admitted. `class:<n>` is filled by an agent whose next lot (the one it would
wake for: highest priority, then oldest) has priority `<n>`. A free place goes to another agent only while the unfilled
reservations still fit in the places left. With reservations on its host,
the runner admits unleased agents by the class, then the creation date of
their next lot; elected roles come first, agents without an actionable lot
last. A resident worker is judged again before every turn that carries a lot
(idle wake, scheduled wake, mail, prompt): when that lot no longer fills the
reserved place it holds and no shared place is left, nothing is consumed (the
prompt is restored, a scheduled wake comes back), it gives its lease back and
the claim pass admits by class again. Until a turn passes or that refused lot
changes (state, priority, assignee, project, wake, update), the next
admission judges it, so an unchanged state never loops between admission and
refusal, however long it lasts.
Without reservations the claim order is unchanged and no lot is read.
Reservations divide the `max_agents` of the runner. More reserved places than
`max_agents` is a canon error; an unreadable entry is a canon error too and
is ignored, so it never holds places nobody can take. Records of several
canons merge by the largest count of each key; when that merge reserves more
than the effective `max_agents` (the smallest of the records), the runner and
the planner drop the host's reservations and the runner logs why (#5642).

## Automatic date publication (#5602)

Configure the existing `issues` notification pass on a transactional database
connection with a project settings file:

```json
{"project_planning":{"acme":{"capacity_plan":"/srv/ameesh/acme-capacity.json"}}}
```

The file uses the capacity settings format above (`hosts`, reservations,
gate/resource overrides, approver delays and policies). It is read again on
each `ameesh notify --only issues` pass, including when GitHub projection is
not configured. `now` comes from the pass clock. Update the file atomically
when offered hosts/slots or reservations change. Live project lots, dependencies
and recorded actuals are read from the database. A gate may contain
`decision_id`; its answer timestamp then comes from the current decision for
that lot, rather than a cached `answered_ts` in the file. Overrides for lots
that merged are discarded. Other explicit external gates still use the file.

The pass detects changes in these inputs and recomputes automatically: an
early/late merge, decision answer or host/slot change needs no manual forecast
command. Clock ticks alone leave the published forecast unchanged. Repeating
the same event publishes nothing. Journal notes are published only when the
computed calendar dates (YYYY-MM-DD) or manual/scheduler ownership change,
not when seconds move within the same day. Each changed input is checkpointed
even when dates do not move, so later ticks do not recompute it. Dates and
notes commit with that durable checkpoint; another host/restart does not
publish the same update again. The CLI retains the latest precise UTC forecast.
The pass logs its elapsed time and number of lot date publications.
Incomplete inputs leave the previous dates intact and are logged per project.
The latest checkpoint survives event retention; older checkpoints are pruned.

`ameesh work plan --project acme --json` includes `capacity_forecast`; text
mode shows its p50 and p80 delivery bounds and one p50/p80 line per milestone,
flagging a missing reference table. Scheduler-owned start/end dates are updated;
dates pinned by a person and manual delivery dates remain intact. The journal
and forecast still expose the computed ETA when a manual date is retained. This
pass publishes forecasts and does not change dispatch admission; live
reservations are enforced by the runner (above).

### Several projects in one invocation (#10057)

Repeat `--project` to read several plans in one process and one database
connection:

```sh
ameesh work plan --project acme --project globex [--executor NAME] --json
```

The output has schema `ameesh-project-plans/1`: `executor`, `projects` (one
entry per distinct name, in command-line order; a repeated name is read once)
and `failed` (the names in error). A read project is
`{"project": P, "ok": true, "plan": {...}}` where `plan` is exactly the
single-project payload (`ameesh-project-plan/1`, `capacity_forecast` included
when a forecast is recorded), and `known` tells whether the mesh knows the
project (a configured canon's, `github.projects` or a lot's project). A project
the mesh does not know is read like a single read: `ok: true`, `known: false`
and its empty plan, so a consumer can create its first lot
(`work add --new-project`) (#10178). An empty name or a read failure is
`{"project": P, "ok": false, "error": {"code", "message"}}` with code
`invalid-project` or `read-error`; the other projects are still served and
the exit code is 1. The exit code is 0 when every project was read.
`--executor` applies to every project. At most 64 distinct projects are read
per invocation (`plan_cli.MAX_PLAN_PROJECTS`); more is refused before any
read. `--capacity-plan` still takes a single `--project`. With a single
`--project`, output and exit code are unchanged.

## Smallest capacity holding accepted dates (#11710)

`ameesh capacity target --json` reads every `project_planning.<projet>` entry
with a `capacity_plan` settings file and prints a document of schema
`ameesh-capacity-target/1` (`--now` fixes the reading instant). It is
read-only and contains no invented lot:

* the accepted date of each Project is the `accept-target` of its delivery
  milestone (`initial_target`), compared with the p80 of that same milestone
  on the milestone's local day; when the delivery milestone has no accepted
  target, the Project card `target` is used as a fallback and the reason says
  so;
* `hosts` is the smallest declared capacity, in placement order (governance
  first, ordinary hosts next, burst last, lighter host load breaking ties),
  that holds every accepted date; a full capacity still late is reported
  `over-capacity`, never silently lowered;
* each retained host carries its `slots`, its `agent_places` by harness and
  account, its utilisation rate, and its reason when under-used; `agents` is
  the total number of retained agent places;
* `ci_runners` lists the measured CI runners and `ci` summarises their hosts
  and places apart from agent hosts, with their utilisation;
* `p80` maps each Project to its delivery milestone p80 date, target and
  whether it holds; `reason` explains the choice and `under_utilisation` lists
  each retained resource (host, CI, account gauge) with free capacity and its
  reason.

The `issues` notification pass recomputes the target and records one durable
`capacity.target` event (object `capacity-target`) only when the retained
resources, CI runners, p80 dates or reason change; utilisation alone does not
change the event fingerprint. `backlog.auto_take`, `host_release` and the VM
adapter use the same placement order when choosing or waking hosts.
