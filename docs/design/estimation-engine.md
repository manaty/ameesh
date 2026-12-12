# Statistical estimation engine (`ameesh-estimate/1`)

Increment 1 of the estimation module ([#7034](https://github.com/manaty/ameesh/issues/7034), lot #9771): a pure,
explainable statistical engine that estimates **effort**, **delay** and **cost**
in p50/p80 for a lot, grouped by project × type × size × executor profile, with
a fallback to broader groups down to the table by type. The specification is
the owner-validated comment [#7034](https://github.com/manaty/ameesh/issues/7034#issuecomment-7407479695);
this document is its executable contract.

The module is `ameesh.estimation_engine`. It is **pure**: it reads only the
observations passed to it, opens no file, socket or database, writes nothing,
and reads no clock. Callers gather delivered lots and pass them in; the engine
never queries a backend.

Out of scope here (later lots): the command itself (#9773; its data adapter and
text output are described in [estimation-command.md](estimation-command.md)),
the published reference table v2 (#9774), automatic estimation on `work add`
(#9775; described in [estimation-auto.md](estimation-auto.md)), human effort
from traces (#9777), and the daily bias report (#9776).
Lot #9771 fixed the input facts, the grouping/fallback rules and the output
contract those lots consume; lot #9772 added similar lots, the rework cost and
the abandonment rate (sections below).

## Input: one observation per delivered lot

An observation is a mapping (a database row converted to a dict). One
observation per delivered lot; the engine keeps duplicates as separate
samples, so the adapter must not pass the same lot twice.

| Field | Alias | Unit | Meaning |
|---|---|---|---|
| `project` | `app` | text | Project key; normalized to lower case. |
| `type` | — | text | Lot type (`evolution`, `fix`, …); lower case. |
| `size` | `change_size`, `declared_size` | `s`, `m`, `l` | Size **declared at creation** (pre-work signal); `small`/`medium`/`large` accepted. |
| `profile` | — | text | Executor profile from `estimates.profile_key` (#9770): `model/effort`, `human:<id>`, `model/effort#relecture`. |
| `effort_minutes` | `agent_minutes` | minutes | Active work on the lot. For an agent: the attributed turns (`work_item_measures.agent_minutes`, phase `agent`). |
| `delay_minutes` | — | minutes | Total elapsed time, from the request to the delivery. Distinct from effort. |
| `stages` | `assignment_minutes`, `work_minutes`, `human_minutes`, `review_minutes`, `ci_minutes`, `delivery_minutes` | minutes | Optional split of the delay (see below). |
| `cost_usd` | `usd` | USD | Sum of the attributed `turn_costs` of the lot. |
| `lot` | `work_item_id`, `id` | id | Optional; echoed in the target, used by no computation. |
| `delivered_ts` | — | epoch s | Optional; kept for callers that apply a retention window. |
| `title`, `body` | — | text | Optional; the lot's title and statement, read only by the similar-lots search. |
| `close_reason` | `outcome` | text | `delivered` (default when absent), `superseded`, `split` or `abandoned` (French spellings accepted). Any other value is refused. |
| `superseded_by` | `replaced_by` | lot ids | The lot(s) that replace or split this one: an id, a list, or `"12, 13"`. A row with successors and no reason is `superseded`. |

Numbers may be ints, floats, `Decimal` or numeric strings. A missing, empty,
`NaN`, infinite, negative or boolean value is a **hole**, never a zero. Text
fields are stripped; `project` and `type` are lower-cased. `profile` is kept
as written; it is derived from the row with `estimates.profile_key` when the
field is absent. `?`, `?/?`, `model/?`, `?/effort` and `human:?` are unknown:
they do not form a group.

The six delay stages are `assignment`, `work`, `human`, `review`, `ci` and
`delivery` (package + staging). A flat `<stage>_minutes` key wins over the same
stage inside `stages`. The stages are expected to partition the delay; the
engine accepts them as given and does not force them to sum to it.

Suggested mapping from the current ameesh tables (owned by the adapter, not by
the engine):

* `work_items.app` → `project`, `.type` → `type`, `.change_size` → `size`;
* `estimates.profile_key(agent row)` → `profile` (never the current registry
  effort for an old turn: #9770 keeps the hole visible);
* `work_item_measures.agent_minutes` → `effort_minutes`;
* `delay_minutes` = `delivered_ts` − `created_ts` (not
  `work_item_measures.total_minutes`, which starts at the first turn/build);
  `assignment` = `started_at` − `created_ts`, `work`/`human`/`review`/`ci` from
  the measures, `delivery` = delivery − merge (0 when the merge *is* the
  delivery, as in ameesh staging);
* `sum(turn_costs.usd)` for the lot's non-void turns → `cost_usd`.

Only `delivered` rows are samples. The others are *ended* lots: they feed the
rework cost and the abandonment rate, never a quantile directly. Adapter
mapping: `work_items.close_reason`/`superseded_by` (`work close
--abandoned|--superseded-by`), plus the `supersedes` links (successor →
ended lot) and, for a lot closed after being cut, the `part_of` links of its
parts (`close_reason: split`). The adapter passes the delivered lots *and* the
ended lots of the same window, with `lot` ids, so chains can be followed.

## Target

A target is a mapping with the same four grouping dimensions (and optionally
`lot`):

```json
{"lot": 9812, "project": "ameesh", "type": "evolution",
 "size": "m", "profile": "deepseek-flash/high"}
```

`app` is accepted for `project`, `change_size`/`declared_size` for `size`; the
other dimensions have no alias. Missing values become `?`. A target may also
carry `title` and `body` for the similar-lots search; they are not echoed in
`target`.

## Groups and fallback

`LEVELS` is a strict superset ladder: each step drops one dimension.

1. `project,type,size,profile`
2. `project,type,size`
3. `project,type`
4. `type` (the last resort: the table by type)

At each step the engine counts the values **of the requested quantity**, not
the rows of the group. A group is selected only when that count is at least
`min_samples` (default **5**, configurable). Effort, delay and cost each have
their own effectif and fallback path: a group can be rich in effort and poor
in cost, and cost then falls back further without moving effort.

A level whose target value is unknown is skipped (`unknown_dimension`); it
counts zero. A level with too few values is skipped (`below_min_samples`). The
selected group is the first level that qualifies; the returned `fallback` list
stops there and records every attempted level with its own `samples`. If no
level qualifies, the result has `p50: null`, `p80: null`, `samples: 0`,
`insufficient: true` and the full path. There is **no** all-types or global
fallback: the spec stops at the table by type, and thin data stays visible.

Delay stages are read **in the group selected for the total delay**; each stage
reports its own `samples` and `insufficient` flag. A stage with fewer than
`min_samples` values is not dropped: its percentiles are still shown, flagged
`insufficient: true` so the caller can say the evidence is too thin. (A
top-level quantity with no qualifying group at all has no percentiles.)

## Quantiles

`quantile(values, q)` sorts the values and interpolates linearly at
`index = (n − 1) × q`. `p50` is `q = 0.5`, `p80` is `q = 0.8`. Minutes are
rounded to 0.1, dollars to `1e-6`. A single sample yields that sample for both
quantiles; the sample count says how thin the evidence is.

## Output: `ameesh-estimate/1`

```json
{
  "schema": "ameesh-estimate/1",
  "target": {"lot": 9812, "project": "ameesh", "type": "evolution",
             "size": "m", "profile": "deepseek-flash/high"},
  "min_samples": 5,
  "observations": 42,
  "effort": {
    "unit": "minutes",
    "p50": 120.0,
    "p80": 260.0,
    "samples": 12,
    "level": "project,type,size",
    "group": {"project": "ameesh", "type": "evolution", "size": "m"},
    "insufficient": false,
    "fallback": [
      {"level": "project,type,size,profile",
       "group": {"project": "ameesh", "type": "evolution", "size": "m",
                 "profile": "deepseek-flash/high"},
       "samples": 2, "selected": false, "reason": "below_min_samples"},
      {"level": "project,type,size",
       "group": {"project": "ameesh", "type": "evolution", "size": "m"},
       "samples": 12, "selected": true, "reason": "selected"}
    ]
  },
  "delay": {
    "unit": "minutes",
    "p50": 300.0,
    "p80": 720.0,
    "samples": 40,
    "level": "project,type",
    "group": {"project": "ameesh", "type": "evolution"},
    "insufficient": false,
    "fallback": [
      {"level": "project,type,size,profile", "group": {"project": "ameesh",
       "type": "evolution", "size": "m", "profile": "deepseek-flash/high"},
       "samples": 2, "selected": false, "reason": "below_min_samples"},
      {"level": "project,type,size",
       "group": {"project": "ameesh", "type": "evolution", "size": "m"},
       "samples": 4, "selected": false, "reason": "below_min_samples"},
      {"level": "project,type",
       "group": {"project": "ameesh", "type": "evolution"},
       "samples": 40, "selected": true, "reason": "selected"}
    ],
    "stages": {
      "assignment": {"p50": 10.0, "p80": 40.0, "samples": 40, "insufficient": false},
      "work":       {"p50": 150.0, "p80": 300.0, "samples": 40, "insufficient": false},
      "human":      {"p50": 0.0, "p80": 30.0, "samples": 40, "insufficient": false},
      "review":     {"p50": 100.0, "p80": 400.0, "samples": 40, "insufficient": false},
      "ci":         {"p50": 20.0, "p80": 45.0, "samples": 36, "insufficient": false},
      "delivery":   {"p50": 20.0, "p80": 60.0, "samples": 40, "insufficient": false}
    }
  },
  "cost": {
    "unit": "USD",
    "p50": 1.2,
    "p80": 3.4,
    "samples": 30,
    "level": "project,type",
    "group": {"project": "ameesh", "type": "evolution"},
    "insufficient": false,
    "fallback": [
      {"level": "project,type,size,profile",
       "group": {"project": "ameesh", "type": "evolution", "size": "m",
                 "profile": "deepseek-flash/high"},
       "samples": 2, "selected": false, "reason": "below_min_samples"},
      {"level": "project,type,size",
       "group": {"project": "ameesh", "type": "evolution", "size": "m"},
       "samples": 4, "selected": false, "reason": "below_min_samples"},
      {"level": "project,type",
       "group": {"project": "ameesh", "type": "evolution"},
       "samples": 30, "selected": true, "reason": "selected"}
    ]
  }
}
```

* `observations` is the number of normalized observations in the model.
* `effort`, `delay` and `cost` are independent: each has its own `samples`,
  `level`, `group` and `fallback`.
* `fallback` is ordered from the finest level; `selected: true` marks the one
  that supplied the percentiles. `unknown_dimension` entries also carry
  `missing` (the dimensions the target does not know).
* `delay.stages` always has the six stages, even when empty, so consumers do
  not branch on presence.
* `now` is an optional argument: the engine never reads a clock. When the
  caller passes it, `generated_ts` is written; otherwise the output is fully
  deterministic for the same observations and target.

`Model.table(level)` returns every group at any combination of dimensions
(e.g. `("type", "profile")`) with `lots`, per-metric `samples`/`p50`/`p80`/
`insufficient`, and the six stage summaries. It applies no minimum (the caller
filters), excludes observations whose dimension is unknown, and sorts rows
deterministically. This is the material for the reference table v2 (#9774).

## Rework cost (#7034 §11, lot #9772)

The effort and the cost spent on a `superseded` or `split` lot are attached to
its delivered successors as a **rework cost**, in equal shares
(`1 / len(superseded_by)`). Chains are followed: if a successor is itself
superseded, the share it received moves on to its own successors, so
`X → Y → Z` puts the effort of X and Y on Z. A share that reaches no delivered
lot — successor absent from the rows, cycle, successor abandoned without
follow-up, or no successor at all — is kept in `Model.rework_pending`
(`lot`, `reason`: `unknown_successor`, `cycle`, `abandoned_successor`,
`no_successor`; `share`, `effort_minutes`, `cost_usd`, `successor`), never
dropped silently; `estimate()` reports its count as `rework_pending`.

On the delivered successor, `effort_minutes` and `cost_usd` become own +
rework, so every group, table and quantile that reads them **includes the
rework risk**. The own values remain as `effort_own_minutes`/`cost_own_usd` and
the attachment as `rework: {lots, effort_minutes, cost_usd}`. An own hole stays
a hole (the rework is recorded, not turned into the lot's value). The delay
receives no rework: it already runs from the successor's request, and the
replaced lot's elapsed time overlaps it.

`effort.rework` and `cost.rework` (always present) say how many lots of the
selected group carry rework, and the p50/p80 **without** it
(`p50_without`, `p80_without`), so the effect on the estimate stays visible.

## Abandonment rate

A lot `abandoned` without successor enters no quantile. It is counted in the
**abandonment rate of its profile**: `Model.abandonment(profile)` returns
`{profile, lots, abandoned, rate, insufficient}` where `lots` counts every
finished lot of that profile (delivered, superseded, split, abandoned) and
`rate = abandoned / lots` (4 decimals; `null` with no lot; `insufficient`
below `min_samples`). Without argument it returns the list of all known
profiles. A superseded or split lot is not an abandonment: its cost already
sits in its successors. `estimate()` carries the target profile's entry as
`abandonment`.

## Similar lots (#7034 §3)

`Model.similar(target, limit=5)` (and `estimate()["similar"]`) lists the
delivered lots close to the target **by their text**, with the criteria of the
`work add` neighbours (`intake_neighbors`): at least three significant title
words in common (`significant_words`, the same stop words), or the same file
cited in the title or statement (`cited_paths`, same path then same basename).
When the target's project is known, only that project is searched; the
target's own `lot` is excluded. Order: file and title, file only, title only;
then the most significant words shared over title and statement; then the most
recent (highest) lot id.

```json
"similar": {
  "matches": 3,
  "lots": [{"lot": 9771, "title": "…", "motifs": ["même fichier src/…",
            "titre proche (estimation, lots, profil)"], "common_words": 6,
            "effort_minutes": 230.0, "delay_minutes": 392.0, "cost_usd": 4.1,
            "rework": {"lots": [9700], "effort_minutes": 20.0, "cost_usd": 0.3}}],
  "effort": {"samples": 3, "p50": …, "p80": …, "insufficient": true},
  "delay": {…}, "cost": {…}
}
```

The durations are the real ones (rework included, `rework` shown when
present). `matches` and the per-metric quantiles cover every match; `lots` is
the first `limit`. Similar lots are a **signal and displayed grounds**: they
never select the group nor change the fallback percentiles. Without title nor
body, `matches` is 0.

## Published reference table v2 (`ameesh-estimate-reference/2`, #9774)

`ameesh work estimates --publish [--mesh NAME]` (the auditor's nightly pass,
docs/AUDITEUR.md) now publishes a v2 table in the mesh's own database: each
mesh (Manaty, Contoso) has its base, so its table. Since #10186 the pass is
scheduled by `ameesh role timers` as `ameesh-estimates` (nightly at 02:20Z,
under the auditor role's live lease, `role run`); the manual command stays
the fallback for a mesh without a role executor. The lease renewal, the
`publish` gesture receipt and the table insert commit in one transaction
under the registry row lock, so a takeover during the calculation cannot let
the former holder overwrite the new reference. The body keeps every v1 field
unchanged (`groups`, `estimators`, `bias`, `min_lots`, `bias_range`,
`delivered`, `measured`): `work schedule`, the v1 proposal and the
`estimate_bias` alert read it as before. It adds:

* `mesh`: `{identity, name}` — the canonical identity read in the base
  (`account_claims.mesh_identity`) and the name given by `--mesh` (the
  scheduled pass omits it: the name in force is kept, #10186);
* `engine`: `{schema: "ameesh-estimate/1", min_samples, observations, levels,
  tables, private_groups_omitted}`; `tables` holds `Model.table(level)` for
  `type`, `type,profile`, `project,type` and `project,type,profile`, each row
  with `lots`, `effort`/`delay`/`cost` (`samples`, `p50`, `p80`,
  `insufficient`) and the six `stages`.

The observations are the corpus of `work estimate` (#9773,
`work_estimate.observations`), read without a requester: one definition of
effort, delay, stages, cost and profile for the command and the table.

Privacy (#7034 §8): the table is read by the whole team, so no
`human:<id>` group is published; they are counted in
`private_groups_omitted`, and the person's lots stay in the groups without a
profile. `publish` reads the corpus without `seen_by`, so human profiles are
already hidden upstream and a published table counts 0 here: the field is the
guard of `build_reference_v2` for a corpus that would carry them, not a count
of the people hidden.

The engine's two quantities stay distinct when the automatic estimate is
persisted (#10185, owner decision #250096): a `kind = 'module'` row keeps its
effort (`minutes` / `p80_minutes`) for the load and its delay (`delay_minutes`
/ `delay_p80_minutes`) for the dates; see
[estimation-auto.md](estimation-auto.md). The delay is never read as a load,
and the effort never dates a lot.

`work add` and `work show` print `reference v2:` (effort and delay p50/p80,
group, sample count) from `estimates.proposal_v2`, read along the ladder
`project,type,profile` → `type,profile` → `project,type` → `type`, per
quantity; `work show --json` carries it as `estimate_reference_v2`. The
profile is the assignee's, resolved as `work estimate` does
(`work_estimate.assignee_profile`: `human:<id>` for a human, else the
registry's model/effort completed by the last turn); without an assignee or
a complete profile, the profile levels are skipped. A v1
table in force stays readable: the v1 line is shown, the v2 one is absent.

## Bias report: blind replay of the past month (`ameesh-estimate-replay/1`, #9776)

Spec §4 ("the module keeps the measure of its own bias") and §10, criterion 3.
`src/ameesh/estimate_replay.py` replays **blind** the lots delivered in the
last 30 days: each one is estimated by an engine fed only with the lots
delivered **before its creation** (the moment `work add` estimates it, §5),
so neither the lot nor anything delivered after its request is in its corpus.

* `ameesh work estimates --bias [--json]` computes it on the current corpus,
  so it moves with every delivered lot;
* the daily pass (`work estimates --publish`) carries it in the v2 table as
  `engine.replay`. The window bounds (`from_ts`, `to_ts`) are not part of the
  table's content: a pass whose figures are unchanged writes no new row.

Per quantity (`effort`, `delay`, and `elapsed` = measured start → end, the
quantity hand estimates measure, L157): `lots` (with a real value),
`estimated`, `insufficient` (the engine had too little data: neither covered
nor missed), `covered`/`coverage_p80` (real ≤ p80), `median_error` (median of
`max(p50/real, real/p50)`, values floored at 1 minute), `under`/`over`
(p50 below/above the real value).

`hand` compares, on the **same lots** (a hand estimate in force at the start,
neither late nor proposed by the reference table, and an engine estimate),
the median error of the engine's `elapsed` p50 and of the hand estimate;
`hand_coverage` is the share of those lots finished within the hand estimate.

`criterion` is rendered as is: `coverage_ok` (effort and delay coverage ≥
70 %), `error_ok` (engine median error < hand), `met`, and `gaps` (each
shortfall, in words). `null` means not measurable (no lot); the threshold is
never adjusted. Only aggregates are written, and the corpus is read without
requester, so no human profile is readable (§8).

## Privacy

A `human:<id>` profile makes an observation and an estimate person-identifiable.
The engine is an internal calculation; it does not enforce visibility or
retention. The calling layer must apply the visibility rules (the person and
the project owner only) and the 12-month sliding retention decided by the owner
(both implemented for human effort in [human-effort.md](human-effort.md), #9777);
agent profiles remain visible to the whole team. The engine never ranks people
and exposes no name beyond the profile key it was given.

## Tests

`tests/test_9771_estimation_engine.py` covers quantiles, normalization, the
fallback ladder (including unknown dimensions and per-metric effectifs), stage
counts, the `ameesh-estimate/1` shape, the group table, input immutability and
the absence of network/file access. `tests/test_9772_estimation_rework.py`
covers the rework chains (superseded, two hops, split, pending shares), the
effect on p50/p80, the abandonment rate and the similar lots. All tests use
synthetic observations; no database is needed.
