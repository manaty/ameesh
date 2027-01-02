# Roadmap project portfolio v1

A roadmap project is identified by `<canon>/<local-id>`. Its definition comes from the accepted Git canon. The portfolio records decisions and observations against the exact synchronized revision. The commands write one UTF-8 JSON object to stdout on success. On failure the CLI exits nonzero and reports the error on stderr.

The machine-readable schemas describe the decision envelope and the responses available to clients. [Decision schema](../schemas/ameesh-project-decision-1.schema.json) · [Response schema](../schemas/ameesh-portfolio-1.schema.json)

| Command | Result in `ameesh-portfolio/1` |
|---|---|
| `ameesh portfolio list [--id ID ...]` | `projects` contains one row per readable active project. Repeat `--id` for each ID. With no selection it lists all active projects. Missing IDs are omitted. `counts.lots` and `counts.prerequisites` count distinct execution lot IDs within each role across the selection. |
| `ameesh portfolio get ID` | `definition`, `definition_history`, `lifecycle`, `work`, `link_history`. A retired card remains available by ID. An unavailable ID yields an error. |
| `ameesh portfolio affected LOT` | `lot` is the execution lot number. Each entry of `projects` gives the active project's `project_id`, its `relations` and the matching `paths`. |
| `ameesh portfolio apply ID FILE [--actor human:ID]` | `project` and `event` identify the project and its durable receipt. Supply `-` to read the decision from stdin. |
| `ameesh portfolio create NAME [--id ID] [--editor PRINCIPAL] [--reader PRINCIPAL] [--delegate AGENT] [--actor human:ID]` | Creates the named portfolio. Repeat each option as needed. The ID sequence sets the initial order. Its creator also has edit rights. A delegate is an agent that may move with an editor's approval (see below). Returns `portfolio`. |
| `ameesh portfolio order NAME [--actor human:ID]` | A reader, editor or delegate receives `portfolio.name`, `version`, `projects` (ordered readable IDs), `can_edit`, `can_delegate` and ordered `history`. |
| `ameesh portfolio move-before NAME PROJECT (BEFORE \| --to-end) --if-version N --decision-id KEY [--approval -] [--actor human:ID]` | An editor moves one member immediately before another, or to the end with `--to-end`. A bound delegate adds `--approval -` and reads the approval from stdin. The receipt in `event` gives the actor, decision ID, projects (`before` is `null` for `--to-end`), timestamp and resulting version. |
| `ameesh portfolio change NAME [--add-delegate AGENT ...] [--add-project ID ...] --if-version N --decision-id KEY [--approval -] [--actor human:ID]` | Adds delegates and appends projects at the end of the order in one versioned decision. A bound delegate adds `--approval -` as for a move. The receipt in `event` gives the actor, decision ID, added delegates and projects, timestamp and resulting version (see below). |

Summary fields are `id`, `title`, `outcome`, `responsible`, `revision`, `first_milestone`, `target`, `state`, `initial_delivery_target`, `delivery_forecast`, `next_milestone` and `last_verified`. `first_milestone` and `target` are the Project card's optional planning notes; an absent note is `null`. Delivery dates refer to the explicitly designated delivery milestone. The next milestone is a milestone object. An absent fact is `null`. A deliberately unknown date has precision `unknown`. Undated projects remain selectable.

The detail includes the canon's beneficiaries, acceptance criterion and planning notes (`first_milestone`, `target`, each one line of at most 200 characters). Its `lifecycle` contains the current state, `version`, milestones, milestone designations, dated delivery evidence, product versions and ordered event history. Each milestone has an ID, title, kind, optional scope, optional `document`, initial target, forecast and actual observation. A milestone whose `document` the current card revision no longer lists also carries `document_missing: true` (#10194); the history keeps the recorded reference unchanged. `versions.targeted`, `distributed` and `accepted` contain the latest records per product and platform. The history preserves previous values. `work` contains the explicit links, `link_version`, contributive `lots` and `prerequisites`. Each lot includes all of its attachment paths; each path and each explicit link carries its optional `milestone`, its `attached_revision` (the Project card revision recorded by the open attachment event) and its `scope_gap` (see below), and `lots[].milestones` lists every phase named by its paths (`milestone` is set only when exactly one). `lots[].attached_revisions` lists the distinct attachment revisions across its paths, `lots[].attached_revision` is set only when there is exactly one, and `lots[].scope_gap` unions the gaps of its paths. The three histories retain their respective ordering and identify the canon revision in force.

## Decision envelope

```json
{
  "schema": "ameesh-project-decision/1",
  "decision_id": "field-review-72",
  "revision": "canon:projects/collect.md@0123456789abcdef0123456789abcdef01234567",
  "expected_version": 3,
  "operation": "observe",
  "source": {"kind": "document", "ref": "field-review", "revision": "72"},
  "data": {
    "milestone": "field-trial",
    "date": "2027-02-09",
    "proof": {"kind": "evidence", "ref": "accepted-trial-72"},
    "outcome": "passed"
  }
}
```

Copy the opaque `definition.revision` returned by `get`. For `attach`, `detach`, and `verify`, use `work.link_version`. For all other operations, use `lifecycle.version`. A stale version or canonical revision rejects the change. Replay the same document and actor to retrieve the original receipt after losing a response. Reusing its ID for different contents within the same project's journal fails. A decision and its history entry commit together.

A delegated agent decision also carries a top-level `approval`:

```json
{"human":"human:alice","at":"2026-12-04T18:30:00Z","ref":"contoso:approval:7"}
```

The three members are required. For a date delegate `human` must be the project's responsible human; for a link verification it is the responsible human or a human link delegate of `delegates.links` (#9898). `at` is an ISO 8601 instant with a timezone, and `ref` the client's external approval reference (at most 500 characters). `ameesh portfolio apply` resolves the agent's active L41 session binding from the process ancestry for a delegated date, a delegated link verification, or an agent attachment/detachment; the receipt records it as `binding_id` and the event records `delegated: true` with the approval. The SQL guard rechecks the delegation, the binding and the approval shape, but does not verify the client's external approval: the accepted Project card's `delegates.dates` (or `delegates.links` for a verification) is the authority granted to that agent. It also proves that the writer is that agent's enrolled limited login (`session_user` in `limited_logins`) on the agent's registered host, never a connection that merely names it, and that the L41 binding belongs to that agent and host. `milestone`, `designate`, `accept-target` and `revise-forecast` are delegated to a bound agent; every other lifecycle operation remains with the responsible human. A bound agent may use `designate` only for a milestone it created itself, and never to clear a designation (#9896).

For a lifecycle operation, `source` is required. Both `source` and `proof` accept `{"kind":"document|issue|decision|evidence","ref":"opaque identifier"}` with an optional string `revision`. References are returned as recorded. The CLI uses the caller's configured database connection and fetches no external evidence. A client that opens an external reference uses that source's own credentials and permissions. Link changes record actor, timestamp and canon revision in the link journal.

| Operation | Members of `data` |
|---|---|
| `engage`, `suspend`, `resume`, `abandon`, `reopen` | Empty object. `abandon` and `reopen` require a top-level `reason`. Supply a reason for suspending or resuming an engagement. |
| `milestone` | `id`, `title`, `kind`, optional text `scope`, and optional `document: {type, ref, revision?}`. The responsible human or a bound agent date delegate records it. `document` must name an entry of the card's `documents` at the decision's `revision`: same `type` and `ref`, and the same `revision` when the reference pins one. A reference without `revision` names the card entry whatever revision the card pins; when the card lists the document at several revisions it is ambiguous and refused, so name the revision. Identical duplicate entries count once. An unknown type or ref is refused. The reference is stored as given in `after.milestone.document` (absent when not supplied); `scope` stays free text for compatibility (#10194). |
| `designate` | `next_milestone` and/or `delivery_milestone`, each an existing ID or null. Supply a reason to change an existing designation. The responsible human may name any milestone or clear one; a bound agent date delegate may name only a milestone it created itself and never null (#9896). |
| `propose-target` | `milestone`, `date`. A proposal enters history only. |
| `accept-target`, `revise-forecast` | `milestone` and exactly one of `date` or `proposal` (the ID of a proposal for this milestone and canon revision). A forecast revision needs a top-level `reason`. |
| `observe` | `milestone`, calendar `date`, `proof`, optional text `outcome`. |
| `target-version` | `product`, `version`, optional `platform`. Supply a reason to replace an existing target. |
| `distribute` | `product`, `version`, `platform`, calendar `date` and `proof`. |
| `deliver` | Calendar `date` and `proof` for the acceptance criterion. If applicable, include both `product` and `version`, and optionally `platform`. |
| `attach`, `detach`, `verify` | `target_kind` (`lot` or `package`), `target_id` (lot number or WorkPackage ID), and `relation` (`contribution` or `prerequisite`). An epic uses `package`. `attach` may name an existing project `milestone`; `detach` and `verify` omit it, and `verify` keeps the milestone of the proposal. Omit `source`. A first `attach` omits `reason`; re-attaching an open link to a newer Project card revision requires a top-level `reason` and preserves the link's `milestone` (an omitted milestone keeps the existing one, a different one is refused); an agent cannot re-attach a verified link (#11801). `detach` and `verify` omit `reason`. |

A calendar date is `YYYY-MM-DD`. A target or forecast uses one of these objects.

```json
[{"precision":"day","value":"2027-02-09"},
 {"precision":"month","value":"2027-02"},
 {"precision":"window","start":"2027-02-08","end":"2027-02-12"},
 {"precision":"unknown"}]
```

A bound runner or session acts as its agent. A human terminal uses `--actor human:ID`. Its real local account and configured host must match an entry of the Member card’s `local_accounts` in the synchronized canon. Configure that approved canon on the client host before acting. Every configured canon must be readable, trusted and synchronized. A canon finding blocks the human only when it is an error or an absent federation member on the source that declares their own Member card, or on no particular source; findings elsewhere do not. The refusal names the blocking finding: its code, canon, federation member, path and message. A delivery, commitment or change of state requires the responsible human recorded in the applicable canon revision or an authorized delegate. The shipped SQL guard accepts an agent delegate's `milestone`, `designate`, `accept-target` and `revise-forecast` only when the project names that agent in `delegates.dates`, an active L41 binding matches the declared approval, and the approval names the responsible human; a delegated `designate` names a milestone the same agent created, never null. A human date delegate still needs an owner-signed decision for the two date operations, and cannot `designate`. Executor connections can record agent proposals, observations and distributions under their existing privileges. Clients retain their own read permissions for definitions, histories and lots. The response to a failed read contains no partial portfolio.

## Example

Run this from the responsible human's terminal for a synchronized, proposed project. The example uses `jq` and records its first engagement. Keep the generated file to retry that same decision.

```sh
project=acme/collect
ameesh portfolio get "$project" > project.json
jq '{
  schema:"ameesh-project-decision/1", decision_id:"kickoff-01",
  revision:.definition.revision, expected_version:.lifecycle.version,
  operation:"engage", data:{}, source:{kind:"decision",ref:"kickoff-minutes"}
}' project.json > engage.json
ameesh portfolio apply "$project" engage.json --actor "$(jq -r .definition.responsible project.json)"
ameesh portfolio list --id "$project"
```

## Shared order

The named portfolio has its own membership, access lists and version. Its order starts at version 0. A reader gets the same sequence as an editor for the projects both may see. Other named portfolios and delivery forecasts keep their own values. The underlying database credential belongs to the trusted application. End users use the authenticated interface. Each read and move checks the portfolio's access list.

The standard staging role replay enables row-level security on the portfolio tables (and on `roadmap_portfolio_changes` once migration 0658 is applied). On a local installation that only runs `ameesh migrate`, run the following from the checkout under the migration connection before creating the first named portfolio. Storage refuses the first insertion until its table is protected.

```sh
python -m ameesh.droits_roles --sql-dir deploy/sql --only role-roadmap-portfolio.sql
```

For a separately provisioned application service, the RLS policies recognize membership in the SQL group `ameesh_roadmap_portfolio`. Provision this group and its privileges through the normal deployment process if needed. The migration creates the policies without granting access to existing roles. The service needs schema USAGE, SELECT and INSERT on `roadmap_portfolios` and `roadmap_portfolio_moves`, UPDATE on the `project_ids` and `version` columns of `roadmap_portfolios` (not on `readers` or `editors`), SELECT on `session_bindings` for delegated moves, SELECT and INSERT on `roadmap_portfolio_changes` and UPDATE on `delegates` for `change` (#10191), and its existing project and identity reads: SELECT on `agent_registry`, and INSERT on `agent_name_resolutions` with USAGE on its sequence, so that `ameesh_resolve_agent_name` can resolve and audit a renamed agent's old spelling in `readers`, `editors` and `delegates`. The local table owner can also run these operations.

Before an edit, keep the version returned by `order`. Use a stable decision ID per intended move. A successful replay returns the original receipt. If another editor changed the order, a request based on the older version exits with status 3 and writes an `ameesh-portfolio/1` object with `error: "conflict"` on stderr. Refresh the order and ask the editor to confirm their intent before issuing a new decision.

```sh
ameesh portfolio create field-programme --id acme/expo --id acme/north \
  --actor human:coordinator --editor human:deputy --reader human:analyst
ameesh portfolio order field-programme --actor human:coordinator
ameesh portfolio move-before field-programme acme/north acme/expo \
  --if-version 0 --decision-id move-01 --actor human:coordinator
ameesh portfolio move-before field-programme acme/north --to-end \
  --if-version 1 --decision-id move-02 --actor human:coordinator
# From the analyst's authorized terminal
ameesh portfolio order field-programme --actor human:analyst
```

### Delegated move

A web page can let a human editor reorder a portfolio through a bound agent (#10190). Name the agent with `create --delegate AGENT`, or add it to an existing portfolio with `change --add-delegate AGENT` (see below); the list sits beside `readers` and `editors`. A delegate reads the order and, from a session with an active L41 binding, moves a member with `--approval -`. Stdin holds exactly `{"human": "human:ID", "at": "<ISO 8601 instant with timezone>", "ref": "<external approval reference, at most 500 characters>"}`. `human` must be an editor of the portfolio when the move is recorded, compared as for the access list (renamed agent spellings included). The agent is still the `actor` of the receipt, which adds `delegated: true` and the `approval`. `order` returns both fields in `history` for delegated moves. Receipts of editor moves, including earlier ones, keep exactly their previous fields. A replay with the same decision ID returns the original receipt only when the move and the approval are identical, as for delegated dates. A different `human`, `at` or `ref` is a conflict. An agent outside `delegates`, a session without a binding, a non-editor approval, or a human actor with `--approval` is refused. The approval proves a human decision recorded by the client; ameesh checks its shape and the approving editor, not the external confirmation.

```sh
ameesh portfolio move-before field-programme acme/expo --to-end \
  --if-version 2 --decision-id web-0042 --approval - <<'JSON'
{"human":"human:deputy","at":"2026-12-10T09:30:00Z","ref":"web:approval:0042"}
JSON
```

Storage enforces the same rule. A `delegated` row needs a well-formed approval and the L41 `binding_id`, and an editor row cannot carry either (CHECK `roadmap_portfolio_moves_delegation`). An insert guard rechecks that the actor is a registered agent listed in `delegates`, that the approving human is in `editors`, and that the binding is that agent's active binding. Migration 0654 is additive. Existing portfolios get empty `delegates`, and existing receipts read `delegated = false`.

### Delegates and members of an existing portfolio

`ameesh portfolio change NAME --if-version N --decision-id ID` adds delegates (`--add-delegate AGENT`, repeatable) and appends projects at the end of the order (`--add-project ID`, repeatable, in the given order) in one versioned decision (#10191). Existing members keep their positions. Each named project must be active and readable with the caller's SQL rights; a missing, inactive, unreadable or already listed project, a delegate already named (renamed spellings included), or a human delegate refuses the whole change, with no partial write. Readers, editors and removals are not changed by this command.

A human editor changes without an approval. An agent listed in `editors` (for example the agent that ran `create`) has no such path: like any agent, it changes only as a bound delegate with an approval. A delegate changes from a session with an active L41 binding and `--approval -`, exactly as for a delegated move: the approving `human` must be an editor when the change is recorded, so an agent cannot name itself or another delegate without an editor. The change takes the next portfolio version, shared with moves, and its receipt appears in `order`'s `history` in version order:

```json
{"name": "field-programme", "version": 3, "decision_id": "acl-01", "actor": "human:coordinator",
 "kind": "change", "add_delegates": ["web-order"], "add_projects": ["acme/south"],
 "recorded_at": "2026-12-10T17:40:00.000000Z"}
```

`kind: "change"` distinguishes it from a move, whose fields are unchanged. A delegated change adds `delegated: true` and the `approval`. `add_projects` lists only the added projects the reader can see. Replay follows `move-before`: the same decision ID with the same lists, version and approval returns the original receipt; any other content is a conflict (exit status 3), and one decision ID names either a move or a change. A stale `--if-version` is a conflict.

```sh
ameesh portfolio change field-programme --add-delegate web-order --add-project acme/south \
  --if-version 2 --decision-id acl-01 --actor human:coordinator
```

Migration 0658 adds the append-only journal `roadmap_portfolio_changes`, with the delegation CHECK and the insert guard of 0654, and the role contract enables its row-level security. A service provisioned before 0658 without SELECT on the journal keeps reading orders and moving members; its `history` then omits changes, and it cannot apply `change`.

### Gantt snapshot

`ameesh portfolio gantt --id acme/project` returns `ameesh-portfolio-gantt/1` in a single repeatable-read snapshot. Repeat `--id` to select projects; without it, all visible active projects are selected. Each project contains its lifecycle milestones, the designated delivery milestone, and attached lots with attachment paths, issue reference, planned dates, estimate in minutes and measured start and close times. Each milestone keeps its optional `document` and `document_missing` as in `get`, and also has `lots` (the contributing lot IDs) and `progress` (`lots`, `started`, `closed`, and counts by lot `states`). `dependencies` contains directed `work_item_id` → `blocker_id` edges between attached lots, including edges to visible active projects outside the selection; the corresponding `project_ids` and `blocker_project_ids` identify their project memberships. Clients derive project dependencies from those edges. A separately provisioned read-only application also needs SELECT on `work_item_dependencies` and `work_item_estimates`, in addition to the existing project, lifecycle, link, package, lot and canon reads. Computing `scope_gap` for a stale attachment also needs SELECT on `roadmap_project_revisions`; the limited-login and supervisor contracts grant it. Attachment revision and scope gap appear on each gantt lot and its paths. The limited-login and supervisor contracts already grant `work_item_dependencies` and `work_item_estimates`; the supervisor grant includes the two delay columns added by migration 0661 (#10185) and the `level`, `group_key` and `samples` columns added by migration 0662 (#10181). This view does not calculate slippage or update targets.

When a later card revision removes the `documents` entry a milestone references, nothing is rewritten or blocked: `get` and `gantt` mark the milestone `document_missing: true`, and each canon sync reports a `project-milestone-document-missing` warning tied to the Project (`roadmap_project`), which blocks neither the canon nor any agent (#10194). A milestone without `document` behaves as before.

Each lot keeps `estimate_minutes` and also has an `estimate` object (#9913). The object was added to `/1` without changing any existing field, so clients that ignore unknown keys are unaffected:

- `minutes`: the estimate in force (p50), the same value as `estimate_minutes`.
- `kind`: `module` when the estimation module set that estimate, `human` for any other author (a human or an agent), and null when the lot has no estimate.
- `source`: the lot's `estimate_source` as recorded (#10181), for example `module`, `github-board`, or a source set by an import tool for a backlog placeholder or an EPIC plan, so a client can tell a board value from a placeholder or an EPIC plan. Null when the lot has no estimate in force or the author gave no source.
- `p80_minutes` and `metric`: the p80 and the measured quantity (`effort`) of the estimate in force. Both are null unless `kind` is `module`, because a human estimate has no p80.
- `effort_minutes` and `effort_p80_minutes` (#10185): the module effort p50/p80 of the estimate in force — the **load**. They equal `minutes`/`p80_minutes` when the module estimate is in force, and are null when a human estimate is in force or the lot has no module estimate.
- `delay_minutes` and `delay_p80_minutes` (#10185): the module delay p50/p80, from request to delivery — the quantity that dates a lot. They come from the latest module row, the one that makes the estimate in force. A row written without the delay columns (before migration 0661, by the previous version after it, or for an assignee without a computable delay) leaves them null and never reuses an older row's delay. They are null when the estimate in force is human, when the latest module row has no delay, or when no module row ever carried one (no backfill).
- `module`: the latest module estimate `{minutes, p80_minutes, metric, delay_minutes, delay_p80_minutes, level, key, samples}`, or null if the module never estimated the lot. Its effort and delay are those of the latest row; a row without a delay has null delay fields. It is set even when a human estimate is in force, so a client can still compare the human value with the module's p80 or delay. `level` is the fallback level that produced the effort (`project,type,size,profile`, `project,type,size`, `project,type`, or `type` for the widest fallback), `key` the group's values in that order (`project=acme,type=bug`) and `samples` the group's sample count (#10181). All three are null on a module estimate recorded before #10181.

A client that runs its own forward pass derives **dates from the delay and load from the effort**, never one from the other (owner decision #250096): read `estimate.delay_p80_minutes`, else `estimate.module.delay_p80_minutes`. The delay runs from the request (`created_at`), so a dated end is `request + delay`, never `start + delay`. When no delay is known, the lot has no module-sourced date: a client leaves it undated (or applies its own reference-table policy); it never reads `p80_minutes`/`minutes` as a delay. A client can show a `type`-level module estimate, or one with few `samples`, as low confidence. `source` and the three group fields were added to `/1` without renaming any field.

```json
{"id": 9913, "estimate_minutes": 240,
 "estimate": {"minutes": 240, "kind": "human", "p80_minutes": null, "metric": null,
              "source": "github-board",
              "effort_minutes": null, "effort_p80_minutes": null,
              "delay_minutes": null, "delay_p80_minutes": null,
              "module": {"minutes": 17, "p80_minutes": 37, "metric": "effort",
                         "delay_minutes": 8640, "delay_p80_minutes": 9000,
                         "level": "type", "key": "type=evolution", "samples": 54}}}
```

A Project card may declare `delegates: {links: [human:…, agent:…], dates: [human:…, agent:…]}`. The canon compiler resolves each principal in the same canon and rejects unknown or duplicate principals. A human date delegate other than the responsible human makes `accept-target` or `revise-forecast` effective only with a top-level `signed_decision`. This field holds the ID of an `ameesh decide` decision signed with an owner key whose answered option label contains the clause `roadmap-date:<project>#<event version>@<sha256>`. The clause covers the exact event: project, version (`expected_version + 1`), revision, delegate, operation, milestone, and date or proposal. `ameesh portfolio scope PROJECT FILE --actor human:ID` prints it from the decision file you will apply. The event records `signed_decision` and the signer in `signed_by`. The responsible human never supplies `signed_decision`. A bound agent date delegate records `milestone`, `accept-target` or `revise-forecast` with a top-level `approval` and its active L41 session binding instead of a signature; the event records `delegated: true`. The same delegate may `designate` `next_milestone` and/or `delivery_milestone` with that approval and binding, but only to a milestone it created itself and never to null; clearing or re-pointing to a milestone the responsible human created stays with the responsible human (#9896). Other lifecycle decisions remain with the responsible human. A milestone may use `kind: start` and is read alongside other milestones.

Link decisions use `attach`, `detach`, or `verify` with the same `relation`, `target_kind`, and `target_id` fields. A declared limited-login agent with a referenced active L41 binding may propose an attachment, detach an unverified attachment, or verify a proposed attachment with an approval reference. Agents cannot detach verified links. Link paths and receipts include `verification`, so a consumer can display attachments awaiting confirmation. Existing human attachments and detachments are unchanged. `verify` turns a `proposed` attachment into a `verified` one. It is authorized in exactly one of two ways. The responsible human or a human link delegate applies a top-level `signed_decision`: the ID of an `ameesh decide` decision signed with an owner key whose answered option label contains the clause `roadmap-verify:<project>#<proposal version>@<sha256>`, from the storage-owner connection; the digest covers the exact proposal: project, version, revision, relation, target, package canon and proposing agent. A bound agent declared in `delegates.links` applies a top-level `approval` `{human, at, ref}` with its active L41 binding instead: `human` is the project's responsible human or a human link delegate, `at` an ISO 8601 instant with a timezone, and `ref` the external approval reference (at most 500 characters); the event records `delegated: true` with the approval, and no signed decision is used (#9898). The Project card is the authority; ameesh checks the shape of the approval, not the external confirmation. `ameesh portfolio scope PROJECT FILE` prints the clause for a signed `verify` document; an approval-based verification has no clause. Receipts carry `signed_decision` and `signed_by` on the signed path, and `approval` and `delegated` on the agent path. The CLI checks the Ed25519 proof and supersession. The SQL guard recomputes the clause on the signed path and checks that the decision is answered and that its approval was consumed by that decision under a live owner key; on the delegated path it rechecks the link delegation, the enrolled limited login, the registered host, the active L41 binding and the exact approval shape. A decision or approval for another proposal, content or version is refused. Existing attachments retain `verified` status during migration.

Each attachment records the Project card revision in force. Link paths, the reverse `affected` view and `portfolio gantt` carry `attached_revision` and `scope_gap`: the contract fields among `outcome`, `acceptance_criterion`, `first_milestone` and `target` whose value differs between the attachment revision (read from the immutable `roadmap_project_revisions` history) and the current revision. The list is empty when the contract is unchanged; an unavailable historical revision is treated conservatively as every contract field. While an open attachment has a non-empty `scope_gap`, the lifecycle decisions that validate a milestone or the acceptance criterion (`observe`, `deliver`) are refused. Acknowledge the new contract with an explicit re-attachment: `attach` the same target and relation with the current `revision`, `work.link_version`, a new `decision_id` and a top-level `reason`. It journals a new attachment event at the current revision with that reason; no automatic relaunch or detachment occurs, and retrying the same decision replays its receipt only with the same reason. A re-attachment preserves the link's `milestone` (an omitted milestone keeps the existing one, a different one is refused) and preserves `verification`: a human re-attachment keeps a verified link verified, an agent re-attachment of a proposed link stays proposed, and an agent cannot re-attach a verified link. Attaching without a reason because the card changed, or verifying a proposal recorded under an older revision, is refused. `ameesh work show` exposes the same affected-project rows under `roadmap_projects`.

Contract migration 0634 (#9762) closes the N-1 transition: every new link event must carry `authority_version = 1`. The column has a refusing default, so an insert that omits it fails even for the storage owner, and a dedicated `roadmap_project_link_authority_contract` trigger refuses an explicit null independently of the business insert guard (which #9747 and #9768 replace). The guard still refuses any other version, an undelegated actor and an agent without an active L41 binding. Rows recorded before the transition keep their null marker and their `created_at`; they remain readable and are never rewritten. Applying 0634 is a non-additive (contract) migration: stop the executors, apply it, then restart them on the version that writes the marker.

For an agent using a limited SQL login, the administrator enrolls its login, agent and host in `limited_logins` and binds an active session on that host. The reviewed limited-login contract (`deploy/sql/_bureau-droits.sql`, replayed after each migration by `droits_limites`) grants the project read, the immutable revision history read for `scope_gap` (#11801), the link journal read and append, and the existing WorkPackage, work-item and canon-state reads; no `SECURITY DEFINER` function is granted or needed. The same contract covers the bureau login; each limited login acts only for its own enrolled agent. The link guard is invoker-security: it derives the agent from `session_user`, checks the registered host and the active L41 binding, reads the delegation in the project definition, forces its attach/detach events to `proposed`, refuses an agent re-attachment of a verified link and any re-attachment milestone change, and admits a `verify` only through the delegated approval path (`delegated = true` with an approval, #9898). Version serialization uses a transaction advisory lock shared with `change_link` and canon synchronization. An agent never uses a signed decision: a signed `verify` is applied only from the storage-owner connection with an owner decision for the exact proposal (see above), while an agent verifies only with the approval reference of a human link delegate. No connection, including the storage owner and the legacy N-1 path, can insert a human `verify` without that decision, and no agent event can carry `delegated` without its approval.
