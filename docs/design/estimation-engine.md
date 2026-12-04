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

Out of scope here (later lots): the `work estimate` command (#9773), the
published reference table v2 (#9774), automatic estimation on `work add`
(#9775), similar lots and rework risk (#9772), human effort from traces (#9777),
and the daily bias report (#9776). This lot only fixes the input facts, the
grouping/fallback rules and the output contract those lots consume.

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

## Target

A target is a mapping with the same four grouping dimensions (and optionally
`lot`):

```json
{"lot": 9812, "project": "ameesh", "type": "evolution",
 "size": "m", "profile": "deepseek-flash/high"}
```

`app` is accepted for `project`, `change_size`/`declared_size` for `size`; the
other dimensions have no alias. Missing values become `?`.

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

## Published reference table v2 (`ameesh-estimate-reference/2`, #9774)

`ameesh work estimates --publish [--mesh NAME]` (the auditor's nightly pass,
docs/AUDITEUR.md) now publishes a v2 table in the mesh's own database: each
mesh (Manaty, TPK) has its base, so its table. The body keeps every v1 field
unchanged (`groups`, `estimators`, `bias`, `min_lots`, `bias_range`,
`delivered`, `measured`): `work schedule`, the v1 proposal and the
`estimate_bias` alert read it as before. It adds:

* `mesh`: `{identity, name}` — the canonical identity read in the base
  (`account_claims.mesh_identity`) and the name given by `--mesh`;
* `engine`: `{schema: "ameesh-estimate/1", min_samples, observations, levels,
  tables, private_groups_omitted}`; `tables` holds `Model.table(level)` for
  `type`, `type,profile`, `project,type` and `project,type,profile`, each row
  with `lots`, `effort`/`delay`/`cost` (`samples`, `p50`, `p80`,
  `insufficient`) and the six `stages`.

The adapter is `estimates.observation` over `work.estimate_observations`:
effort = `work_item_measures.agent_minutes` only when `agent_source = 'turns'`
(otherwise a hole); delay = delivery − creation; `assignment` = start −
creation; `work`/`review`/`ci`/`human` from the measures; `delivery` = the
first `delivered` milestone − the effective merge, a hole when the merge is
the delivery; cost = non-void, non-device turns of the lot; profile = the
model/effort of most of the assignee's turns on the lot (`?` without turn),
`human:<id>` for a human assignee.

Privacy (#7034 §8): the table is read by the whole team, so no
`human:<id>` group is published; they are counted in
`private_groups_omitted`, and the person's lots stay in the groups without a
profile.

`work add` and `work show` print `reference v2:` (effort and delay p50/p80,
group, sample count) from `estimates.proposal_v2`, read along the ladder
`project,type,profile` → `type,profile` → `project,type` → `type`, per
quantity; `work show --json` carries it as `estimate_reference_v2`. The
profile is the assignee's (`estimates.assignee_profile`): `human:<id>` for a
human, else the model/effort of the agent's last valid turn
(`turn_costs.last_profile`, never the registry's current effort); without an
assignee, a turn or a complete profile, the profile levels are skipped. A v1
table in force stays readable: the v1 line is shown, the v2 one is absent.

## Privacy

A `human:<id>` profile makes an observation and an estimate person-identifiable.
The engine is an internal calculation; it does not enforce visibility or
retention. The calling layer must apply the visibility rules (the person and
the project owner only) and the 12-month sliding retention decided by the owner;
agent profiles remain visible to the whole team. The engine never ranks people
and exposes no name beyond the profile key it was given.

## Tests

`tests/test_9771_estimation_engine.py` covers quantiles, normalization, the
fallback ladder (including unknown dimensions and per-metric effectifs), stage
counts, the `ameesh-estimate/1` shape, the group table, input immutability and
the absence of network/file access. All tests use synthetic observations; no
database is needed.
