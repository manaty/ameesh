# Explicit blocking prerequisites (L385)

Use a structured link when an execution lot waits for another execution lot:

```sh
ameesh work dependencies 212 --add 213
ameesh work dependencies 212 --json
ameesh work dependencies 212 --remove 213
```

The first command means that lot #212 waits for lot #213. Without an edit
option, the command lists the declared prerequisites. `--add` and `--remove`
are mutually exclusive. The actor follows the normal `work` session identity
rules; `--actor` has the same meaning as in other work commands.

Both lots must exist and be open for a new link. A lot cannot block itself.
Cycles in the direct prerequisite graph, including transitive cycles, are refused. Graph edits serialize in
one transaction, so concurrent opposite links cannot both commit. Each
successful edit records its actor, updates activity on the waiting lot and
adds an audit event. Repeating an existing addition or absent removal leaves
activity and the audit journal unchanged. A removed link is absent from the
current graph; its addition/removal remains in the audit journal.

The same mirror reads every prerequisite edge of many lots in one invocation
(#9790, manaty/ameesh#7044): `ameesh work dependencies --project P [--since
7d]` or `--ids 12,34` covers the same lots as `work links` below, and lists
satisfied edges too (`blocking: false`), so a mirror sees that an edge already
exists and does not send it again. Each lot comes with its `id`, `state` and
`dependencies`; `--ids` names unknown numbers in `missing`.

```sh
ameesh work dependencies --project nexlink --since 7d --json
```

A follow-up ("suite") lot is created with its parent in the same operation, so
the edge cannot be forgotten:

```sh
ameesh mail send <agent> "…" --new-lot "suite of #212" --estimate 1h --parent-lot 212
ameesh work add --title "suite of #212" --parent-lot 212
```

The parent is linked inside the creation transaction: a still-open parent
becomes a blocking prerequisite, an already finished parent is only traced in
the new lot's journal, and an unknown parent refuses the whole creation (no
lot is written). `--parent-lot` without a created lot is refused. No number is
ever inferred from a title or a body.

A prerequisite blocks while its lot is open. `merged`, `promoted` and `closed`
prerequisites remain visible with `blocking: false` but stop deferring
stagnation. A reopened prerequisite becomes blocking again. Closing a blocker
does not reset activity on the waiting lot: if that lot has already been idle
for six hours, its stale alert can return immediately. Removing a link is an
explicit edit and records ordinary activity.

Closing a blocker also wakes the waiting agents. When the closed lot is an
explicit blocking prerequisite of a waiting lot and that lot has no other wait
left (no other blocking edge, no open commitment, no future planned start —
the `planned_wait` truth), `ameesh` deposits a durable `event` mail to the
assignee of the waiting lot, linked to that lot. Only an explicit edge
triggers a wake: a `depends_on` commitment (on a lot or a package) never
triggers one by itself — it only holds a wake back while it points at an open
lot. The existing runner delivers the mail (LISTEN/NOTIFY, no polling loop, no
new session); an agent stopped by hand is not restarted — the message waits in
its mailbox until it resumes.

The wake is part of the closure itself: it is written in the same transaction
as the state change, after it, under the dependency graph lock. So there is no
window where the lot is merged but the wake is not yet written — if the mail
cannot be written, the closure is rolled back and the next sweep or command
retries both. Two concurrent closures (two blockers of the same dependent)
serialise on that lock, so exactly one of them sees the last wait fall: no lost
wake, no duplicate. A dependent with another open blocker is notified by the
closure that closes its last one, and an unassigned lot gets no recipient.
A closure that proves nothing (abandoned or superseded) says so in the mail:
the wait is released, but the lot must be reassessed rather than treated as
delivered.

`work list/show --json` and `progress --json` expose a `dependencies` array
with each blocker ID, current state, `blocking`, creation actor and timestamp.
They also expose the common `planned_wait` result. Human-readable work output
shows the planned wait, and `work show` lists satisfied prerequisites too.
The progress text/page display the wait; the page's lot detail lists all
prerequisites, including satisfied ones.
Dependencies are read in groups without the view's project or rendering
limit; a blocker outside the displayed window still suppresses `stale_lot`
and its reminders. Links combine with existing open commitment dependencies.
A future planned start takes precedence in the displayed `planned_wait`, then
a pilot hold on a gate no open lot carries ([planned waits](PLANNED-WAITS.md),
#1664); a lot dependency comes next, and a dated external hold (`gate:<name>`
in an open commitment, [PLANNED-WAITS.md](PLANNED-WAITS.md)) comes last and
ends by itself at the end of its due day.

A dependency controls inactivity alerts and the ready intake: a lot whose
prerequisite is not delivered is excluded from the automatic take (L165) and
is not woken as actionable for its assignee. It is not permission to run,
change state, merge or deploy, and it does not change the lot's state to
`blocked` or enforce a merge gate. Notes and mail are never parsed into
dependency edges.

For a commit prerequisite, link to a lot whose delivery includes verifying
that commit in the required target. A hash in a note or a local branch does
not prove the commit is in `main`. Existing merge/content verification can
provide the delivery evidence; the dependency graph does not verify Git
ancestry. If a prerequisite is abandoned, closing it also releases the wait,
so the waiting lot must be reassessed rather than treating abandonment as
proof of delivery.

Migration 0373 adds `work_item_dependencies`. The supervisor may read this
graph but cannot edit it. Current graph writes and audit events commit or
roll back together on both PostgreSQL drivers.

## Typed links (#4167, manaty/ameesh#3185)

Besides blocking prerequisites, lots carry typed links that record how two
backlog items relate:

```sh
ameesh work links 212 --add 213 --kind duplicates      # 212 duplicates 213
ameesh work links 212 --add 180 --kind supersedes      # 212 replaces 180
ameesh work links 212 --add 200 --kind part_of         # 212 is part of 200
ameesh work links 212 --add 214 --kind conflicts_with  # symmetric
ameesh work links 212 --decide 214 --decision "keep 212, rescope 214"
ameesh work links 212 --remove 213 --kind duplicates
ameesh work links 212 --json
```

`duplicates`, `supersedes` and `part_of` are directed; the target reads them
back as `duplicated by`, `superseded by` and `has part`. `conflicts_with` is
symmetric: adding it from either end is the same link. A link is not a
prerequisite: it never defers stagnation, the intake or a wake (that is
`work dependencies`).

Edits take the dependency-graph lock, are journaled on the edited lot
(`Link added: <kind> lot #N`, `Link removed: …`) and replay without changing
activity. A lot cannot be linked to itself, both ends must exist, and a cycle
inside the graph of one directed kind is refused. A duplicate of, or a
replacement for, an already finished lot is allowed; a conflict needs two open
lots.

Two open lots linked `conflicts_with` with no recorded decision raise one
`lot_conflict_undecided` alert per link, addressed to the first lot's
assignee. The alert falls when the decision is recorded with `--decide`
(journaled on both lots, with its author), when the link is removed or when
either lot finishes. Migration 0501 adds `work_item_links`.

An external mirror reads the links of many lots in one invocation (#6043,
#9678): `--project P` covers the project's open lots (the open plan's set),
`--since 7d` (or `48h`, or an ISO date; at most 90 days,
`AMEESH_LINKS_MAX_DAYS`) adds its lots merged, promoted or closed in that
window, and `--ids 12,34` reads the listed lots whatever their state (at most
1 000; unknown numbers come back in `missing`). Each lot comes with its `id`,
`state` and `links`, from one bounded read on one connection.

```sh
ameesh work links --project nexlink --since 7d --json
ameesh work links --ids 212,213,214 --json
```

Links across projects are written by lot number. A planner that knows its
lots by their durable creation key (`work add --unique-ref`, global to the
mesh) resolves many keys in one read (#9790): `ameesh work show --unique-ref
KEY [--unique-ref KEY…] --json` (or `--unique-ref -`, one key per line on
stdin; at most 1 000) returns `lots` (each with its `project`, and
`close_reason` beside `closed_by`, the actor of the last `closed` milestone,
#10177) and `missing`.

A lot with `part_of` parts is a container in the capacity forecast (#9790,
`ameesh work plan --capacity-plan`): it occupies no run slot and its own flat
estimate is ignored; it spans its parts, its parts wait for its own
prerequisites, and lots that depend on it wait for its last part.

`ameesh work links` takes a narrow path (#9678): neither the full command
parser nor `mesh_cli` is loaded, and a read resolves no actor; `--help` is the
same as the full parser's.

The backlog coherence pass (#4172, `docs/WORK-COHERENCE.md`) is the periodic
consumer of these links: it proposes `duplicates` and finds textual
contradictions, and its digest asks the PO to record the typed link or a
justified closure. It never creates a typed link on its own.

The [project dispatch plan](PROJECT-PLAN.md) also checks open conflicts before
automatic assignment: a `conflicts_with` peer must finish or the link must be
removed. Recording a decision clears the alert, but does not by itself make
the lot ready. `ameesh work plan --project acme` shows that waiting reason.
