# Human effort from traces (`ameesh-human-effort/1`)

Increment 1 of the estimation module, part 8/8 ([#7034](https://github.com/manaty/ameesh/issues/7034),
lot #9777, issue [#7080](https://github.com/manaty/ameesh/issues/7080)). The
specification is the owner-validated comment
[#7034](https://github.com/manaty/ameesh/issues/7034#issuecomment-7407479695)
(§1 effort, §2 one profile per person, §8 privacy, §11 retention).

Module: `ameesh.human_effort`; storage: `storage.human_effort` (migration
`0641_human_effort.sql`); command: `ameesh effort`.

## Effort deduced from traces

Nobody enters time. A person's effort on a lot is deduced from the traces
they leave on it:

| Source | Table | Read today |
|---|---|---|
| lot journal (notes, gestures, transitions) | `work_item_events`, `actor = human:<id>` | yes |
| mail tied to a lot (messages, decision answers) | `agent_mailbox`, `sender = human:<id>`, numeric `work_item_id` | yes |
| commits | no authorship table yet (a lot of its own) | no, reported in `sources.missing` |
| sessions (messages to an agent) | `conversation_log`, `kind = human_message`, `author = human:<id>`; lot = its `lot`, else the agent's `persona_sessions` lot open at that instant | yes |

Only well-formed `human:<id>` identities count; `human:?`, bare names and
agents are ignored. A trace whose lot, person or time is unreadable is
skipped and counted, never guessed.

The traces of one person, in time order, form **sessions**: a gap of more
than `GAP_S` (30 min) starts a new session. The time between two traces of a
session goes to the lot of the later trace; the first trace of a session
counts `LEAD_S` (10 min, the time to write it). People never share a
session. Effort is stored per person × lot × UTC day (the day of the trace
that closes the interval).

**Calendar.** When a calendar is available (#7029: timezone, working hours,
part time, absences), each interval is bounded by
`calendar.working_seconds(person, start, end)` (clamped to the real
interval). #7029 does not exist yet: durations are **not bounded**, every
row says so (`bounded = false`) and the profile reports it in
`calendar.note`.

The runner collects once an hour (`Runner.human_effort_once`, own
connection, never in dry-run or mediated mode). Each pass starts the day
before the last collected day (`human_effort_state`): the first pass covers
the whole retained history, and a pass after an interruption catches up.
`ameesh effort collect --days N` recomputes an explicit window; it moves
the cursor only when that window reaches back to the resume point, so a short
window never skips uncollected days. A recompute
replaces the detail of those days; it never writes a day older than the
retention, so purged detail is never recreated.

## Collection switch (off until #9801)

Per-person collection is **off** by default (pilot arbitration of 04/12,
review finding #50756) and needs **two** switches, both off:

* the host's deployed configuration, `human_effort_collection`
  (`AMEESH_HUMAN_EFFORT_COLLECTION`), out of reach of the database
  credentials: flipping the database setting alone never makes the shipped
  code collect;
* the database setting `human_effort_settings.collection_enabled` (a missing
  row counts as false), with a trigger refusing any insert or update in
  `human_effort` while it is false.

Either one off: `collect` reads no trace and writes nothing. The hourly pass still runs the purge.
Turning the switches on belongs to #9801, once the SQL boundary of these tables
is deployed in staging; this lot never turns it on. The profile reports the
state in `collection.enabled`.

## Visibility (§8)

`profile(cfg, db, person=, project=)` is the only read of the detail, and it
returns **one** person. The caller supplies neither the viewer nor the
responsible: the viewer is the process's Unix account (uid, not `$USER`),
an agent session is refused, and the responsible comes from the canon.

* the person sees their whole profile (or one project);
* the responsible of a project (the `responsible` of its canon
  `Application` card) sees the person's effort **on that project only**, and
  must name it (`--project`);
* anyone else is refused (`Refused`, exit 3) **before** any read, so a
  refusal does not tell whether the person has data.

There is no list of people, no ranking, no comparison: lots and types are
listed in id/name order. An agent never reads a human's profile.

Limit: the runtime role `ameesh` owns every table and applies the
migrations, so nothing inside the database holds against it (it can also
read the source traces directly). Like every ameesh table, `human_effort` is readable by any process
holding the mesh database credentials; the rule above is enforced by the only
code path that reads it. Separating it at the database level (a dedicated
role) is a SQL-rights change, out of this lot. Agent profiles (`model/effort`) are not personal data and
stay visible to the whole team through the estimation engine.

## Retention (§11)

* Detail per person: **12 months, sliding** (`RETENTION_MONTHS`), on the
  database clock (UTC day).
* Beyond: each row is added to `human_effort_aggregates` — team × lot type ×
  month, minutes and entry count, **without the name or the lot** — and
  erased, in one statement under the same advisory lock as the recompute.
* The purge runs with the hourly runner pass (`ameesh effort purge` by
  hand). A late purge never exposes expired detail: every read filters on the
  retention cutoff.

`team` is `work_items.team`, else the lot's project.

## Output: `ameesh-human-effort/1`

```json
{
  "schema": "ameesh-human-effort/1",
  "person": "human:anna",
  "project": "acme",
  "total_minutes": 30.0,
  "lots": [{"lot": 12, "project": "acme", "type": "evolution",
            "minutes": 30.0, "traces": 2,
            "first_day": "2026-11-03", "last_day": "2026-11-04"}],
  "types": [{"type": "evolution", "minutes": 30.0, "lots": 1}],
  "calendar": {"bounded": false, "unbounded_days": 2,
               "note": "durations not bounded by a calendar (#7029 absent)"},
  "sources": {"used": ["journal", "mail", "session"], "missing": ["commits"]},
  "collection": {"enabled": false},
  "retention": {"months": 12, "kept_since": "2025-12-04"}
}
```

## Feeding the estimation engine

A `human:<id>` observation for `estimation_engine` takes its
`effort_minutes` from the person's total on the lot. The adapter (#9773) must
read it through `profile`, so the estimate of a human profile is only shown to
the person and the project's responsible.

## Tests

`tests/test_9777_human_effort.py`: sessions, gap, lead, calendar bound, days,
skipped traces; collection from journal, mail and agent sessions, first pass
over the retained history and catch-up after an interruption; visibility
(the person, the responsible for their project only, a third party or an
agent refused without a read, no viewer argument); retention (aggregate without the name, detail erased, no double
aggregation, no recreation); the hourly runner pass.
