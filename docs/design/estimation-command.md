# `ameesh work estimate`: the read-only estimate command (#9773)

Increment 4 of the estimation module ([#7034](https://github.com/manaty/ameesh/issues/7034))
exposes the pure engine of increment 1 (`ameesh.estimation_engine`, contract
`ameesh-estimate/1`, see [estimation-engine.md](estimation-engine.md)) as one
read-only command:

```
ameesh work estimate <lot> [--assignee NAME] [--explain] [--json]
```

It estimates **effort**, **delay** and **cost** at p50/p80 for one lot. It
reads only: no write, no network, no clock (`generated_ts` is omitted, so the
same corpus and target give the same bytes).

Clearing an in-force estimate is not this command: `ameesh work plan <lot>
--estimate-clear --source <source>` (#9899) is the write surface, gated on
the exact source and journaled. `work estimate` stays read-only.

## Target

The target is the lot's project (`app`, else `workstream`), type and **declared
size** at creation (`change_size`, the pre-work signal — never the measured
size), and the profile of its executor:

* the lot's actual assignee by default, or `--assignee`;
* `--assignee` accepts an agent of the registry (aliases resolved), a
  `human:<id>`, or a bare Member name of the canon (`smichea` → `human:smichea`);
* an agent's profile is the registry couple `model/effort` (#9770). When one
  half is missing, the last non-void priced turn completes it only when its
  model agrees (a borrowed harness keeps its own profile and is never mixed);
* a reviewer role is **not** added for the target: the target is the assignee
  who will do the lot, not a reviewer's profile;
* an assignee no longer in the registry does not refuse the estimate: the
  profile is unknown and the broader group levels still answer.

## Corpus: one observation per delivered lot

The adapter reads the delivered lots of the mesh (the most recent 1000, the
same history as `ameesh work estimates`; `w.state` delivered, or closed as
delivered) and their measures and priced turns in three read-only queries.
One observation per lot, never two:

| Observation field | Source |
|---|---|
| `project`, `type`, `size` | `work_items.app` (else `workstream`), `.type`, `.change_size` (declared) |
| `profile` | `human:<id>` for a human assignee; otherwise the assignee's **first** non-void attributed turn (`turn_costs.model` + `.effort`). No attributed turn of the assignee → unknown (`?`); a historical turn is never reconstructed from the current registry. |
| `effort_minutes` | `work_item_measures.agent_minutes` (phase `agent`), for an agent. A human's effort stays a hole until #9777. |
| `delay_minutes` | request → **delivery**: `created_at` to the `delivered` milestone when it comes after the merge (Nexlink staging/prod), else to the `merged` milestone (ameesh: the merge is the delivery) |
| `stages.assignment` | `started_at` − `created_at` |
| `stages.work`, `human`, `review`, `ci` | the measure's phase minutes |
| `stages.delivery` | the `delivered` milestone after the merge; `0` when the merge **is** the delivery (ameesh staging), or when no delivered milestone exists |
| `cost_usd` | sum of the non-void `turn_costs.usd` attributed to the lot (`work_item_id`). A hole when no turn is attributed, and for a human profile (an agent's ledger is not a human's cost; #9777). |
| `title`, `body` | `work_items.title`, `.body`; read only by the similar-lots search (#9772), never by a quantile. |

Effort only counts an agent's attributed turns. The corpus includes lots
without a measure: they contribute their delay (and their cost) and leave the
effort hole visible, exactly as the engine expects.

## Output

`--json` prints the engine body unchanged (`ameesh-estimate/1`): `target`,
`min_samples`, `observations`, and per metric `p50`, `p80`, `samples`,
`level`, `group`, `insufficient` and the ordered `fallback` path; `delay` also
carries the six stage summaries and `fallback` entries may carry `missing`
for an unknown dimension.

The text form shows effort, delay (with its six stages at p50) and cost.
`--explain` adds the target, the corpus size and minimum, each metric's group
and effectif, the full fallback path with reasons, the stage p50/p80 and their
samples, and the **similar delivered lots** of #9772: their id and title, why
they match (same cited file, close title), and their real effort, delay and
cost. Similar lots are a signal and displayed grounds only; they never select
the group nor change the percentiles. With no match the command says so
explicitly instead of inventing neighbours.

## Privacy

Spec #7034 §8: a person's performance is visible only to that person and to
the project's responsible; agents' profiles are visible to the whole team.
The command applies that rule before building the model:

* the requester is `human:<unix user>` for a human terminal, or the owner's
  verified chat session. An agent session is detected through `AGENT_MAIL_NAME`,
  the runner lease, a session binding and an agent ancestor: naming a Member in
  `AGENT_MAIL_NAME` (or carrying an unverified binding) never makes it that
  human, and an unidentified requester authorizes nothing;
* the project's responsible is the `responsible` of a WorkPackage of that
  team (else the configured default human, else the only declared human);
* a human profile outside that circle stays `?` in the corpus and in the
  target, so no per-person group can form and the estimate falls back to the
  team-level groups; the text says the profile is hidden (`--json` keeps the
  `ameesh-estimate/1` contract unchanged);
* that person's delivered lots are also kept out of the **similar lots** list:
  its text is blanked for the search, so an agent requester never gets the
  lot's id, title or individual delay through a neighbour (review #50822).
  Their measures still feed the team-level groups, as before.

The full visibility model and the 12-month retention of human profiles are
owned by #9777, which also fills human effort from traces. This command never
ranks people and never exposes a per-person performance detail it is not
allowed to show.

## Tests

`tests/test_9773_work_estimate.py` covers the pure mapping (profile from the
first attributed turn, human profile, void turns excluded from cost, holes
kept, delay ending at the delivery even after the merge), the privacy gate
(person and responsible allowed, plain requester restricted), the text and
`--explain` renderings (including the similar delivered lots and the empty
case), and an end-to-end run on the test database: delivered lots with
measures and priced turns, a delivery milestone after the merge, the similar
lots found by a shared title and a cited file, `--json` against the contract,
`--assignee` falling back to a broader group, the hidden human profile, and
the text form.
