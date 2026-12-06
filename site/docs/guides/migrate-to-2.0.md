# Migrate from 1.x to 2.0

2.0 is the first release of the project-management subject. The major number
marks that milestone, not a break: the schema changes are additive, no command
is removed, and a 1.x installation keeps working while you upgrade.

The version floor comes from the subject (`v2-gestion-projet`, lots #9775 and
#9814); the owner signed the go for 2.0.0 (decision #245003). Releases now ship
as soon as a green packet is merged, without fixed cut hours (decision
#244975).

## Before you start

- A 1.x installation with its database reachable, and a backup you can restore:
  `pg_dump` (or your usual snapshot) taken **before** `ameesh migrate`.
- The 2.0.0 package in the same virtual environment as before; the `ameesh`,
  `agent-runner` and `ameesh-approve` entry points are unchanged.
- No agent in the middle of a long turn is required, but it is the usual
  precaution for any upgrade.

```sh
ameesh --version          # ameesh 1.x before, ameesh 2.0.0 after
```

## Step 1: install 2.0.0

Upgrade the package the same way you installed it (a `git` checkout and
`pip install -e .`, a wheel, or your package manager). Do not create a second
database: 2.0 migrates the one you have.

**Rollback:** reinstall the 1.x version; the database has not changed yet.

## Step 2: apply the migrations

```sh
ameesh migrate
```

2.0 adds three migrations, all additive:

| Migration | What it adds |
|---|---|
| `0640_ci_transition_lease.sql` | one durable CI transition lease per host, so a halt or resume is reconciled instead of guessed (#9779) |
| `0643_work_item_estimates_module.sql` | the engine's estimate next to the human one in `work_item_estimates` (`kind`, `p80_minutes`, `metric`); existing rows stay human (#9775) |
| `0646_work_subjects_major.sql` | the major-version floor of a subject in the registry, read by every host that can hold the release lease (#9836) |

No table is rewritten, no row is deleted. Existing estimates and releases keep
their values.

**Rollback:** restore the backup, or reinstall 1.x — the new columns and tables
are ignored by 1.x. Rolling back the binary without restoring the backup is
safe for the same reason.

## Step 3: check the estimates

The estimation engine reads the delivered lots already in the database; there
is nothing to import.

```sh
ameesh work estimates --bias                 # replay of the last 30 days
ameesh work estimate <a delivered lot>       # p50/p80 effort, delay, cost
```

The first v2 reference table is published by the auditor's daily pass
(`ameesh work estimates --publish --mesh <name>`), or by a human. Until then,
`work estimate` falls back to the recorded actuals and the v1 table, and
`--explain` says so. The v1 table stays readable during the transition; an
identical table is not republished.

## Step 4 (optional): human effort

Human effort is opt-in and private. The detail lives behind a SQL boundary
applied by the bureau as a PostgreSQL **superuser** (PostgreSQL 16 or later),
with the mesh schema and migration `0644` in place. This is not a
`droits_roles` replay; run the script with `psql`:

```sh
# 1. the boundary, once
PGOPTIONS='-c search_path=<mesh schema>' psql <admin DSN> -X \
  -v ON_ERROR_STOP=1 -f deploy/sql/role-human-effort.sql
```

Then enroll each person. `enroll` alone does not create the database role: the
human produces the secret and its SCRAM verifier, the bureau creates the role.

```sh
# 2. the human, on their own machine, outside any agent session
ameesh effort enroll --login alice --person human:alice
#    secret written to ~/.config/ameesh/human-effort.pgpass (0600);
#    prints only: -v login=alice -v person=human:alice -v verifier='SCRAM-SHA-256$…'

# 3. the bureau: create the LOGIN role with the verifier, turn collection on
PGOPTIONS='-c search_path=<mesh schema>' psql <admin DSN> -X \
  -v ON_ERROR_STOP=1 -v login=alice -v person=human:alice \
  -v verifier='SCRAM-SHA-256$…' -v collection=on \
  -f deploy/sql/role-human-effort.sql
```

Collection also needs the host setting `human_effort_collection`
(`AMEESH_HUMAN_EFFORT_COLLECTION`) set to `true` in the deployed configuration
of the collecting host: the database switch and the host switch are both
required and both off by default. The script is transactional and idempotent;
re-run it, or at least its final audit `_contrat-human-effort.sql`, after every
migration that touches these objects.

The person then sets `human_effort_dsn` (`AMEESH_HUMAN_EFFORT_DSN`) to the DSN
printed by `enroll` — their own login and passfile, never the mesh DSN — and
reads their profile:

```sh
ameesh effort collect      # or the hourly pass, once both switches are on
ameesh effort profile      # your own profile
```

The profile function takes the caller from `session_user` and also requires
the SCRAM proof (`system_user`, PostgreSQL 16+), so a `trust`/`peer`/`ident`
rule or a relay cannot lend the identity. A project's responsible human must
name the project (`--project`) to read another person's effort on it; anyone
else is refused. The detail is kept twelve rolling months; `ameesh effort purge`
applies the retention. `-v project=<project> -v responsible=human:<id>`
on the boundary script records a project's responsible, and `-v
unenroll=alice` removes an enrollment.

**Rollback:** stop collecting; the table can be dropped with its role contract
without touching the rest of ameesh. No other feature reads it.

## Step 5 (optional): delegated roadmap dates

A Project card can name delegates in the canon:

```yaml
delegates:
  links: [human:alice, agent:planner]
  dates: [human:bruno, agent:planner]
```

A bound agent named in `delegates.dates` can record `milestone`,
`accept-target` and `revise-forecast` with an `approval` naming the
responsible human. A human date delegate other than the responsible human
needs an owner-signed decision; `ameesh portfolio scope PROJECT FILE` prints
the clause that decision must contain. See
[Project management](project-management.md#6-delegated-roadmap-decisions).

**Rollback:** remove the `delegates` entry from the canon; existing events and
their proofs stay readable.

## What does not change

- Every 1.x command keeps its name, options and JSON shape.
- Threads, actions, receipts, leases and the canon are untouched.
- The API and the CLI remain compatible; no flag is repurposed.
- Releases no longer wait for 11:00/23:00: 2.x ships when a green packet is
  merged, and the signed go is requested as it comes (decision #244975).

## Checklist

- [ ] backup taken
- [ ] `ameesh --version` says 2.0.0
- [ ] `ameesh migrate` applied 0640, 0643, 0646
- [ ] `ameesh work estimate <lot>` returns a p50/p80
- [ ] (optional) `ameesh effort profile` returns a profile
- [ ] (optional) the first v2 reference table is published
- [ ] `ameesh portfolio gantt` draws the active projects

See the [2.0.0 release notes](../releases/2.0.0.md) and
[Project management](project-management.md).
