# Project management

Since 2.0 ameesh plans the work as well as it runs it: every lot carries an
estimate, each mesh publishes a reference table, the engine estimates lots when
they are created and assigned, human effort is deduced from traces without a
timesheet, milestones are forecast on a timeline, and a bound agent can date
roadmap milestones under a delegation the owner signed.

Three rules frame the feature:

- **A prediction, never a commitment.** An estimate is a p50/p80 distribution
  read from delivered work, not a promise; the p80 is what planning uses.
- **Measured, never overwritten.** The measured duration of a lot and the human
  estimate are kept as they were; the engine's estimate is a second value, and
  a human correction is a signal the engine learns from.
- **Private by default.** Human effort is visible to the person and to the
  project's responsible human, never ranked, and the detail is erased after
  twelve months.

## 1. Estimate one lot

`ameesh work estimate` is read-only. It returns the effort, the delay and the
cost at p50 and p80 for the lot's real assignee, or for the executor named with
`--assignee` (an agent name, `human:<id>`, or a Member of the canon).

```sh
ameesh work estimate LOT [--assignee NAME] [--explain] [--json]
```

`--explain` shows the target, each group and its sample count, the fallback
path when a group is too small, and similar delivered lots when the text or a
cited file matches. `--json` prints the `ameesh-estimate/1` schema.

```text
$ ameesh work estimate 9773 --explain
#9773 Estimation 4/8: … — evolution · s
assignee: ameesh-dev3 (deepseek-flash/max)
target: project ameesh · type evolution · size s · profile deepseek-flash/max
corpus: 1000 delivered lots · min 5 per group
effort  10 min p50 · 21 min p80
        group: project=ameesh, type=evolution, size=s
        fallback: project,type,size,profile (0, below_min_samples)
                  -> project,type,size (39, selected)
delay   5 h p50 · 11 h 24 p80
        stages: assignment 14 min / 5 h 25 (39) · work 10 min / 21 min (39)
                · human 0 s / 0 s (39) · review 3 h 10 / 5 h 23 (39)
                · ci 0 s / 0 s (34) · delivery 0 s / 0 s (39)
cost    $1.44 p50 · $2.71 p80
similar lots: none (no delivered lot shares three title words or a cited file)
```

The command never writes. Use it before committing to a date, to compare two
assignees, or to check a hand estimate.

## 2. Automatic estimates at creation and assignment

The estimation engine estimates every lot when it is created and again at each
assignment, for the real assignee (#9775). A human estimate still prevails in
the plan, but both values are kept in `work_item_estimates` with their source:
the engine's value is never silently merged into the human one.

A divergence is shown in `work show` and in the plans when the human estimate
is outside the engine's p50–p80 interval, or more than 50% below its p50. The
human correction feeds the bias report; the measured duration is never
overwritten.

For an agent creating a lot, the engine's estimate satisfies the mandatory
estimate: `ameesh work add` no longer requires a hand-written duration from an
agent. `--estimate` and `--estimate-source` remain available, as does
`ameesh work plan <id> --estimate`.

## 3. The reference table of a mesh

Each mesh publishes its own reference table: p50/p80 effort, delay and cost by
lot type and by executor profile, with the sample count of every group. The
auditor (or a human) publishes it, on its daily pass, with:

```sh
ameesh work estimates --publish --mesh acme --actor auditeur
```

The table is stored as `ameesh-estimate-reference/2`; a table identical to the
one in force is not republished (#3501, #3502). The v1 table stays readable
during the transition. `ameesh work add`, `ameesh work show` and
`ameesh work estimate` read the v2.

The same command reports the engine's bias:

```sh
ameesh work estimates --bias --json    # ameesh-estimate-replay/1
```

The last 30 days of delivered lots are replayed blind — each one is estimated
only from the lots delivered before it — and the report gives the p80 coverage
and the median error against the hand estimates. A bias raises the
`estimate_bias` alert.

`ameesh work schedule` uses the table to propose planned dates at the p80 of
open assigned lots; `--apply` writes them.

## 4. Human effort, without a timesheet

`ameesh effort` deduces the effort of a human from their traces: commits,
comments, gestures and sessions (#9777). Nothing is entered by hand, and no
tool measures the time spent in front of a screen. When a calendar exists, the
effort is bounded by it; otherwise it is reported as unbounded.

```sh
ameesh effort collect [--days N]          # recompute from the traces
ameesh effort profile [--person human:ID] [--project P] [--json]
ameesh effort purge                        # aggregate, then erase, after 12 months
```

`profile` shows your own profile; another person's profile is readable only by
the responsible human of the project it is restricted to. There is no ranking
command, by design.

The detail is kept for twelve rolling months, then aggregated without the name
(team × type) and the detail is erased. `purge` applies that retention.

`enroll` prepares the personal database role behind this data (#9801): it
draws the person's database secret into a `0600` passfile and prints only its
SCRAM verifier, for the database administrator, who applies the role contract:

```sh
ameesh effort enroll --login alice --person human:alice
python -m ameesh.droits_roles --sql-dir deploy/sql --only role-human-effort.sql
```

The `human_effort` table has an owner role, reads go through a
`SECURITY DEFINER` function, and the function checks the identity of the human
caller. An executor connection cannot read another person's effort.

## 5. Calendars and forecasts by milestone

Planned dates live on the work itself: a lot or a WorkPackage carries a
planned start, end and delivery, and a commitment carries its due date, owner
and source (a conversation, a canon decision, a thread message, a task).

```sh
ameesh plan show [--project P] [--width N] [--json]   # text Gantt, ameesh-roadmap/1
ameesh portfolio gantt [--id acme/collect]             # active projects on a timeline
ameesh work schedule [--apply] [--json]                # p80 dates for open lots
```

`plan show` draws planned versus actual dates (the milestones already measured:
requested, in progress, submitted, verdict, delivered), the today line, delays
and each fact's source. `portfolio gantt` reads the roadmap projects with their
milestones, forecasts and the human calendars and agent budget of the portfolio
(#9791). `ameesh progress` carries the same roadmap section, and its standalone
HTML page is readable on a phone.

A forecast is a range, not a date: the p50 and p80 are shown side by side, and
a project without a date remains selectable rather than being given a false
one.

## 6. Delegated roadmap decisions

A Project card may declare delegates:

```yaml
delegates:
  links: [human:alice, agent:planner]
  dates: [human:bruno, agent:planner]
```

A bound agent (an active session binding, L41) that the card names in
`delegates.dates` can record `milestone`, `accept-target` and `revise-forecast`
for that project. Its decision carries an `approval` naming the responsible
human; the event records `delegated: true` and the binding, and the SQL guard
rechecks the delegation, the binding and the approval shape. Every other
lifecycle operation remains with the responsible human.

A human date delegate other than the responsible human needs an owner-signed
decision. `ameesh portfolio scope` prints the exact clause to put in it:

```sh
ameesh portfolio get acme/collect > project.json
# write the decision file, then:
ameesh portfolio scope acme/collect decision.json --actor human:bruno
ameesh portfolio apply acme/collect decision.json --actor human:bruno
```

The clause is `roadmap-date:<project>#<event version>@<sha256>`; it covers the
project, version, canon revision, delegate, operation and date, so a signature
cannot be replayed for another change. For links, agents may propose an
attachment but never verify it: `ameesh portfolio scope` prints the
`roadmap-verify:…` clause that an owner-signed `verify` decision must carry.

See [Roadmap projects](roadmap-projects.md) for the project lifecycle, the
shared portfolios and the SQL role contract, and the
[portfolio contract v1](https://github.com/manaty/ameesh/blob/main/docs/api/portfolio-v1.md)
for every field and operation.

## Reference

- [CLI reference](../reference/cli.md) — every command and option.
- [Roadmap projects](roadmap-projects.md) — Project cards, decisions, portfolios.
- [Release notes 2.0.0](../releases/2.0.0.md) — what changed in this version.
- [Migrate from 1.x to 2.0](migrate-to-2.0.md) — the upgrade path.
- Schemas: [estimate](https://github.com/manaty/ameesh/blob/main/docs/schemas/ameesh-estimate-1.schema.json) · [estimates](https://github.com/manaty/ameesh/blob/main/docs/schemas/ameesh-estimates-1.schema.json) · [roadmap](https://github.com/manaty/ameesh/blob/main/docs/schemas/ameesh-roadmap-1.schema.json).
