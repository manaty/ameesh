# Human effort from traces (`ameesh-human-effort/1`)

Increment 1 of the estimation module, part 8/8 ([#7034](https://github.com/manaty/ameesh/issues/7034),
lot #9777, issue [#7080](https://github.com/manaty/ameesh/issues/7080)). The
specification is the owner-validated comment
[#7034](https://github.com/manaty/ameesh/issues/7034#issuecomment-7407479695)
(§1 effort, §2 one profile per person, §8 privacy, §11 retention).

Module: `ameesh.human_effort`; storage: `storage.human_effort` (migrations
`0641_human_effort.sql`, `0644_human_effort_boundary.sql`; SQL boundary
`deploy/sql/role-human-effort.sql`, #9801); command: `ameesh effort`.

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

## SQL boundary (#9801)

Migration `0644_human_effort_boundary.sql` adds two tables:

* `human_effort_people`: a human's database login, mapped to `human:<id>`;
* `human_effort_responsibles`: each project's responsible, copied from its
  canon `Application` card.

The bureau sets up the boundary itself, as a PostgreSQL superuser, with
`deploy/sql/role-human-effort.sql` (procedure: `docs/EXPLOITATION.md`,
"Frontière SQL de l'effort humain"). The script:

* gives the six `human_effort*` tables to a dedicated NOLOGIN owner role with
  no members, and revokes every other right on them;
* creates the SECURITY DEFINER functions, owned by that role, with
  `search_path = pg_catalog, pg_temp` and every table qualified by the mesh
  schema;
* grants the runtime role (the agents' role) only `ameesh_human_effort_enabled`,
  `_resume`, `_replace`, `_purge` and `_aggregates` (anonymous);
* grants the readers group (enrolled humans) only `ameesh_human_effort_profile`;
* ends with the audit `_contrat-human-effort.sql`, which refuses any extra
  right, member, unpinned function or disabled switch trigger.

**Caller identity.** A human reads through their own database login. The
secret is drawn on their machine (`ameesh effort enroll`) and written to their
0600 passfile. The bureau receives only its SCRAM-SHA-256 verifier, so neither
the bureau nor an agent can use that login. The profile function takes the
caller from `session_user`; nothing passes a viewer. No other role can become
that login: the audit refuses any membership in it.

`session_user` alone proves nothing: a pg_hba `trust`, `peer` or `ident`
rule, or a superuser's `SET SESSION AUTHORIZATION`, yields the human login
without its secret. The profile function therefore also requires
`system_user = 'scram-sha-256:' || session_user` (PostgreSQL 16+): the session
itself proved the login's SCRAM secret, whatever the pg_hba rule or relay it
came through. Any other session is refused before the read. A relay (pooler)
can only open such a session with the human's SCRAM proof or their secret;
the procedure forbids giving a relay the secret, which stays in the human's
passfile. The audit refuses a profile function without this check and an
enrolled login without a SCRAM verifier. It warns about pg_hba rules that
would admit an enrolled login without SCRAM; reads through them are refused.

The code (`storage.human_effort`) uses only these functions. Until the script
has run, the code finds no function: nothing is collected or purged, and a
profile is refused.

## Collection switch

Per-person collection needs the boundary **and** two switches, both off by
default:

* the host's deployed configuration, `human_effort_collection`
  (`AMEESH_HUMAN_EFFORT_COLLECTION`), out of reach of the database
  credentials;
* the database setting `human_effort_settings.collection_enabled` (a missing
  row counts as false). The bureau owns it once the boundary is in place
  (`-v collection=on`). A trigger refuses any insert or update in
  `human_effort` while it is false.

If any of the three is missing, `collect` reads no trace and writes nothing.
The profile reports the state in `collection.enabled`.

## Visibility (§8)

`profile(cfg, db, person=, project=)` returns **one** person. It reads through
the caller's personal connection (`human_effort_dsn`, `AMEESH_HUMAN_EFFORT_DSN`),
never the mesh DSN. The database decides who reads:

* the person sees their whole profile (or one project);
* the responsible of a project sees the person's effort **on that project
  only**, and must name it (`--project`);
* anyone else is refused (`42501`, `Refused`, exit 3) **before** any read, so a
  refusal does not tell whether the person has data. This covers another
  enrolled human, the runtime role and an executor.

An agent session is also refused in Python before connecting. There is no list
of people, no ranking and no comparison: lots and types are listed in id/name
order.

Limit: the source traces (lot journal, mail, sessions) stay readable with the
mesh credentials, so an agent can recompute effort from them. The boundary
protects the stored, 12-month nominative detail, not the sources. The
migration owner owns the schema, so it can drop an object there, but it cannot
read the detail. The audit detects a dropped or replaced object; rerun it
after every migration. Agent profiles (`model/effort`) are not personal data
and stay visible to the whole team through the estimation engine.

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

`tests/test_9777_human_effort.py` covers:

* the computation: sessions, gap, lead, calendar bound, days, skipped traces;
* collection from journal, mail and agent sessions; the first pass over the
  retained history; catch-up after an interruption;
* retention: aggregate without the name, detail erased, no double aggregation,
  no recreation;
* the hourly runner pass.

`tests/test_9801_human_effort_boundary.py` runs the real bureau script on real
Postgres and checks the boundary:

* the runtime role reads and writes no table, and cannot touch the switch;
* collection and purge are unchanged;
* the person reads through their own login, and the responsible reads their
  project only;
* a third party, the runtime and an agent are refused;
* the audit refuses one right too many;
* enrollment takes a verifier, never a password;
* nothing happens before the boundary is installed.
