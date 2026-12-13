# Automatic estimate at creation and assignment, human divergence (#9775)

Increment 6 of the estimation module
([#7034](https://github.com/manaty/ameesh/issues/7034)) wires the pure engine
of increment 1 (`ameesh.estimation_engine`, contract `ameesh-estimate/1`, see
[estimation-engine.md](estimation-engine.md)) into the life of a lot: the
module estimates a lot when it is created at the entry points that ask for it,
and again when it is assigned, and its effort p50/p80 is displayed beside a
human estimate when the two diverge (spec #7034 §5 and §11). Since #10185 and
the owner decision #250096, the persisted planning estimate also carries the
**delay** (request → delivery), distinct from the effort: effort for the load,
delay for the dates.

## Creation: `work add`

Before the lot exists, the module estimates it from the declared dimensions
only: project (`app`, else `workstream`), type, declared size (`change_size`),
and the profile of the real assignee (registry couple `model/effort`; a bare
`human:<id>` profile when the assignee is a human). The lot's title and body
feed the similar-lots search, never a quantile. The adapter is
`work_estimate.automatic(...)`; it returns one compact result
`{minutes, p80_minutes, metric: "effort", delay_minutes, delay_p80_minutes,
samples, group, level, key}`, or `None` when the corpus cannot place the lot.
The delay fields are null when the corpus cannot give a delay; that never
blocks the effort. `level` is the fallback level selected for the effort
(`project,type,size,profile` … `type`) and `key` its group values in the
level's order (`project=acme,type=bug`), #10181.

The estimate is computed at the entry points that hold the estimate obligation
(`work add` on the CLI, `mail --new-lot`, both with `require_estimate`), and
whenever the lot is created already assigned: that is an assignment for its
real executor, even without `require_estimate` (the train's requalification
carrier, B of cx2 on 4caf57cd6). An internal caller (fingerprint §16, incident,
packet, veille, device gate) that creates its lot **unassigned** does not build
the corpus, because it may hold its own transaction locks and its lot is
re-estimated at assignment anyway. The estimate is a service, never a
condition: any failure of the module leaves the lot without a module estimate
and never cancels the creation, which carries `estimate_warning`. A human
estimate provided at the entry point is written as before.

The result is written as one `work_item_estimates` row with
`kind = 'module'`, its `p80_minutes`, its `metric` and its fallback group
(`level`, `group_key`, `samples`, #10181). `work_items.estimate_*`
keeps the estimate **in force**:

* no human estimate: the module estimate is in force (`source = module`,
  author `module`), whatever the depth of the fallback — including the
  widest, type-only level (decision #250095, section below). It satisfies the
  "estimate required" obligation of an agent (L157);
* a human estimate is given: it stays in force, and the module's row is kept
  beside it — never in front of it. The correction is a learned signal: the
  measurement of the module is not overwritten;
* the corpus cannot place the lot: no module row, and the former refusal
  (`estimates.check`) applies as before to an agent, at the entry points that
  ask for it (`work add` on the CLI, `mail --new-lot`); an internal caller
  (incident, packet) keeps creating without that obligation, as before.

A `follow-up` lot is not estimated: it has no module estimate.

## Assignment: `work assign`

When the holder changes, the module estimates the lot again for the **real
new assignee** (same dimensions, same privacy). A new `kind = 'module'` row is
appended, and the in-force estimate is replaced only when it is absent or
already module-sourced. A human estimate in force is never overwritten. A
module failure never blocks the assignment: the assignment holds and the
result carries `estimate_warning`. Reassigning to the same holder does not
re-estimate; `claim` on one's own lot is a no-op.

## Widest-level fallback: in force automatically (decision #250095)

The fallback climbs from the finest group to the type alone
(`estimation_engine.LEVELS`). When the type-only group is the first one with
at least `min_samples` values — the case of an unsized lot whose project has
too few deliveries — the lot still receives that p50: the row is written with
`kind = 'module'` and kept in force, exactly like a narrower group's estimate.
There is **no** separate "low-confidence proposal" state that would leave the
lot unestimated; the owner chose `auto` (decision #250095, human:smichea,
2026-12-12, signed).

A lot estimated only from the type group therefore stays in the plan and in
the totals. The adapter returns the selected `group` (`{"type": …}` for the
widest level), its `level` and its `samples`; #10181 stores them with the
module row (migration 0662) and exposes `level`, `key` and `samples` in
`ameesh-portfolio-gantt/1` `estimate.module`, so a client can
display the value as low confidence without dropping the lot. The value stays
reversible and measurable: a human estimate remains in force in front of it,
and the reference table (#9774) measures the module like any other estimate.

## Storage (migrations 0643 and 0661)

`work_item_estimates` gains `kind` (`human` by default, `module`), the
module's `p80_minutes` and `metric` (0643); constraints keep `p80_minutes > 0`
and `p80_minutes >= minutes`. Existing rows are human rows, with a null p80
and metric. Migration 0661 (#10185) adds nullable `delay_minutes` and
`delay_p80_minutes`, accepted only on a `kind = 'module'` row, with
`delay_minutes > 0` and `delay_p80_minutes >= delay_minutes` when present.
The delay belongs to the row that carries it: a module row written before
0661, or by the previous version after 0661, has no delay, and its effort
never dates the lot. A newer row without a delay — the previous version, or
an assignee without a computable delay — does not inherit the previous
agent's delay; the lot stays undated (the reference table, when published,
may still date it).
`work_items.estimate_*` remains the single in-force estimate read by the plan.

## Planning metric: effort and delay (#10185, decision #250096)

The owner answered decision #250096 on 2026-12-12: the planning estimate
carries **both**, in distinct fields — effort for the load, delay for the
dates, never one read as the other. The engine already estimates the delay
(`delay_minutes` in `ameesh-estimate/1`); the automatic adapter persists it
beside the effort:

* `minutes` / `p80_minutes` with `metric = "effort"`: the agent effort (the
  load), unchanged;
* `delay_minutes` / `delay_p80_minutes`: the elapsed time from request to
  delivery, which dates a lot. Null when the corpus cannot give it; a missing
  delay never blocks the effort, and the p80 never precedes the p50.

A human estimate remains a work duration (elapsed time, `estimate_minutes`),
never an effort: it is never relabelled.

Consumers:

* dates (`lot_schedule.duration`, `versions._p80`) use the module **delay** of
  the in-force estimate, read in one query (`estimates.attach_module_delay`
  over `storage.work.module_estimates`). The delay is the one carried by the
  latest module row; a row written without a delay (previous version, or no
  computable delay) leaves the lot undated instead of reusing an older row's
  delay. The row's effort is never read as a calendar duration;
* the reference table (L157b) still wins over the module estimate, and the
  lot's own human estimate still dates it when no module delay exists;
* a module delay runs request → delivery, so the schedule's end and the
  version forecast are `request + p80` (and the schedule's median chaining
  `request + median`), never `start + delay`: the wait before the start is
  already inside the delay;
* the portfolio Gantt exposes `estimate.effort_minutes`,
  `estimate.effort_p80_minutes`, `estimate.delay_minutes`,
  `estimate.delay_p80_minutes`, and the same two delay fields in
  `estimate.module` (see [portfolio-v1](../api/portfolio-v1.md));
* `work show` and `work plan` print the in-force delay as
  `delay    : 6 d 0 h p50 · 6 d 6 h p80 (for dates, not load)` when the
  estimate comes from the module and carries one.

Migration 0662 (#10181) adds three nullable columns: `level`, `group_key`
and `samples` (`>= 0`), written only on module rows. Rows written before it,
human rows and clear rows keep them null and read back unchanged.

## Divergence with the human estimate

`estimates.divergence(view, module)` compares the human estimate in force with
the latest module row (`estimates.module_of`). It returns nothing when there is
no module estimate, when the estimate in force already comes from the module,
or when the human sits inside `[p50, p80]`. Otherwise it returns
`{human_minutes, p50_minutes, p80_minutes, metric, reason}` with `reason`:

| Condition | `reason` |
|---|---|
| `human < 0.5 × p50` | `below 50% of p50` |
| `0.5 × p50 ≤ human < p50` | `below p50` |
| `human > p80` | `above p80` |

A human estimate is a duration (for the dates), so #10185 compares it to the
module **delay** when the row carries one (`metric = "delay"`); a module row
from before 0661, without a delay, keeps the comparison to its effort
(`metric = "effort"`).

`work show` and `work plan` print the module line only on divergence:

```
module   : effort 4 h p50 · 5 h 12 p80 — human estimate 30 min is below 50% of p50
delay    : 6 d 0 h p50 · 6 d 6 h p80 (for dates, not load)
```

The `delay` line is independent of the divergence: it appears whenever the
in-force estimate is module-sourced and carries a delay.

`estimates.view(..., estimates=...)` exposes the latest module row as
`module`, the divergence as `divergence`, and (when the module estimate is in
force) its `delay_minutes` / `delay_p80_minutes`; each is `None` when there is
nothing to show.

## Privacy

Automatic estimates are persisted and visible to all lot readers. They therefore
exclude individual human profiles even when the requester is authorized to see
them: a human assignee uses broader profile-less groups, and the corpus hides
human profiles. The read-only `work estimate` command retains its per-requester
visibility rules. Existing module estimates produced before this rule may need
separate remediation.

## Tests

`tests/test_9775_auto_estimate.py` covers the two divergence thresholds and
their precedence (against the delay when present, against the effort on a
pre-0661 row), the module estimate at creation (in force, kept beside a human
estimate, refused without corpus, effort and delay distinct, a missing delay
not blocking the effort), a module failure that leaves the creation standing
(with or without a human estimate), an internal creation without assignee that
does not build the corpus, an internal creation already assigned that is
estimated for that executor, the re-estimate at assignment for the real
assignee without overwriting a human estimate, and the `work show` / `work
plan` lines (shown on divergence, absent inside the interval; delay line
distinct from effort). The divergence, metric and delay-line cases are pure;
the creation, assignment and display cases run on the test database.
`tests/test_10185_planning_metric.py` covers the separate fields end to end:
`module_of`, `view`, `module_delay`, `lot_schedule.duration` (delay dates the
lot, effort is never a calendar duration), the storage round trip, and the
Gantt payload.

`tests/test_10183_type_fallback_auto.py` covers the widest-level fallback of
decision #250095: the type-only group is selected and named, the fallback is
in force at creation and at assignment, a human estimate stays in front of it,
and a type the corpus cannot place keeps the former refusal.
