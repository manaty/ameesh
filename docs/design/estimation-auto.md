# Automatic estimate at creation and assignment, human divergence (#9775)

Increment 6 of the estimation module
([#7034](https://github.com/manaty/ameesh/issues/7034)) wires the pure engine
of increment 1 (`ameesh.estimation_engine`, contract `ameesh-estimate/1`, see
[estimation-engine.md](estimation-engine.md)) into the life of a lot: the
module estimates a lot when it is created at the entry points that ask for it,
and again when it is assigned, and its effort p50/p80 is displayed beside a
human estimate when the two diverge (spec #7034 §5 and §11).

## Creation: `work add`

Before the lot exists, the module estimates it from the declared dimensions
only: project (`app`, else `workstream`), type, declared size (`change_size`),
and the profile of the real assignee (registry couple `model/effort`; a bare
`human:<id>` profile when the assignee is a human). The lot's title and body
feed the similar-lots search, never a quantile. The adapter is
`work_estimate.automatic(...)`; it returns one compact result
`{minutes, p80_minutes, metric: "effort", samples, group}`, or `None` when the
corpus cannot place the lot.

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
`kind = 'module'`, its `p80_minutes` and its `metric`. `work_items.estimate_*`
keeps the estimate **in force**:

* no human estimate: the module estimate is in force (`source = module`,
  author `module`). It satisfies the "estimate required" obligation of an
  agent (L157);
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

## Storage (migration 0643)

`work_item_estimates` gains `kind` (`human` by default, `module`), the
module's `p80_minutes` and `metric`; constraints keep `p80_minutes > 0` and
`p80_minutes >= minutes`. Existing rows are human rows, with a null p80 and
metric. `work_items.estimate_*` remains the single in-force estimate read by
the plan.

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

`work show` and `work plan` print the module line only on divergence:

```
module   : effort 4 h p50 · 5 h 12 p80 — human estimate 30 min is below 50% of p50
```

`estimates.view(..., estimates=...)` exposes the latest module row as
`module` and the divergence as `divergence`; both are `None` when there is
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
their precedence, the module estimate at creation (in force, kept beside a
human estimate, refused without corpus), a module failure that leaves the
creation standing (with or without a human estimate), an internal creation
without assignee that does not build the corpus, an internal creation already
assigned that is estimated for that executor, the re-estimate at assignment
for the real assignee without overwriting a human estimate, and the
`work show` / `work plan` lines (shown on divergence, absent inside the
interval). The divergence cases are pure; the creation, assignment and display
cases run on the test database.
