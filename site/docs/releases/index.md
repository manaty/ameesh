# Releases

The latest release is **2.30.0** (14 December 2026). Every version is tagged
in the repository, and each one has a generated note in
[`docs/versions/`](https://github.com/manaty/ameesh/tree/main/docs/versions):
the packets and lots it contains, its migrations, and why its number is a
minor or a patch.

- [What changed since 2.0](since-2.0.md) tells the story of 2.1 to 2.29 by
  theme.
- [2.0.0](2.0.0.md) — 5 December 2026 — project management: estimates, human
  effort, milestone forecasts, delegated roadmap decisions.

## How to read a version number

Since 2.0, a release is cut each time a tested packet of changes is merged, so
there are several a day. The number follows the content: a **minor** version
adds a command, an option, an `AMEESH_*` setting or a schema migration; a
**patch** changes none of these. Nothing was removed between 2.0.0 and 2.29.5,
which is why the major number did not move. See
[Releases and staging](../guides/releases-and-staging.md).

All migrations from 2.0.0 to 2.29.5 are applied by `ameesh migrate`; take a
database backup first, as for any upgrade. They add tables, columns or
checks; the only one declared not additive is 0634 (see 2.2 below).

## 2.1 to 2.30, one entry per minor line

Each entry names what an operator or a user can see. Patch releases are
grouped with their minor line; the links go to the detailed note of the first
release of the line.

### 2.30 — 14 December 2026 (2.30.0)

- The wake-up delay of a CI host is measured when its runners are back, not
  when they are at rest (migration `0664`).
- `ameesh staging-components` reads the component carriers from the host
  registry and shares probes between hosts, so fewer host × component pairs
  stay inconclusive.
- [Note 2.30.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.30.0.md)

### 2.29 — 14 December 2026 (2.29.0 to 2.29.6)

- `ameesh staging-components --reconcile [--dry-run]` opens, updates and
  closes one lot per host × component whose installed version stays behind
  the active release.
- 2.29.4: a delivered lot whose change is installed outside staging carries a
  deployment hold until a host proves the installation; the report reads the
  most recent evidence for every host.
- 2.29.1 – 2.29.3: the auditor's report is sent only for a new gap; staging
  tolerates a wave of restarts and waits, within a bound, for a burst host
  that is being stopped.
- [Note 2.29.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.29.0.md) ·
  [Deployed components](../concepts/deployed-components.md)

### 2.28 — 13 December 2026

- New command `ameesh staging-components`: the host × component report
  against the release active on staging (observation only).
- [Note 2.28.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.28.0.md)

### 2.27 — 13 December 2026 (2.27.0 to 2.27.4)

- New command `ameesh repair-sweep`: the auditor's daily pass that summarises
  the repair report and groups alerts that have no lot by cause.
- 2.27.3 and 2.27.4: the registry of deployed components, version probes in
  host health, and the map from repository paths to components.
- [Note 2.27.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.27.0.md)

### 2.26 — 13 December 2026 (2.26.0 to 2.26.4)

- New command `ameesh work repair-proof`: replays the witness test of a defect
  on the tree before and after the fix.
- The preference given to subscription-plan agents reads the unused capacity
  of the agent's own account; a hold left on a delivered lot no longer counts
  as a wait.
- 2.26.3: staging waits for a burst host that is starting.
- [Note 2.26.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.26.0.md)

### 2.25 — 13 December 2026 (2.25.0 to 2.25.2)

- New command `ameesh work reproduction-plan`: a structured reproduction plan
  on a defect lot (symptom, witness test, scope, commit).
- 2.25.1: when a host stays closed for 30 minutes, the actionable lots of its
  agents return to the team queue.
- 2.25.2: the target branch reuses the packet's full test run when the merged
  tree is identical.
- [Note 2.25.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.25.0.md)

### 2.24 — 13 December 2026 (2.24.0 to 2.24.3)

- A burst host can declare a minimum time on (`min_on_s`); the "stop blocked"
  alert respects it. Migration 0663.
- 2.24.2: alerts carry a bounded cause key and the version of the host that
  emitted them.
- Housekeeping removes stale state clones only when a declared forge proves
  the content exists elsewhere.
- [Note 2.24.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.24.0.md)

### 2.23 — 13 December 2026

- A module's estimate keeps its provenance, and the Gantt shows the source of
  each estimate. Migration 0662.
- [Note 2.23.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.23.0.md)

### 2.22 — 12 and 13 December 2026 (2.22.0, 2.22.1)

- Planning estimates store effort and delay as two distinct values.
  Migration 0661.
- Housekeeping cleans state clones and caches as soon as a disk alert is
  raised.
- 2.22.1: corrections to how a review closes when its reviewer was
  withdrawn; staging recognises a burst host that was stopped earlier.
- [Note 2.22.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.22.0.md)

### 2.21 — 12 December 2026 (2.21.0 to 2.21.3)

- New command `ameesh work reopen <id> --note WHY`: reopen a closed lot, with
  the reason in the journal. Migration 0660.
- New setting `AMEESH_PIN_SCHEMA`, for test fixtures attached to a restored
  database.
- 2.21.2: the auditor publishes the estimate reference table on a schedule;
  estimates use the measured start when a lot has no start date.
- 2.21.3: the budget-drift alert names the hours of the gap.
- [Note 2.21.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.21.0.md)

### 2.20 — 12 December 2026

- `ameesh agent observe A B …` or `--agents A,B`: several agents in one
  read-only snapshot (schema `ameesh-agent-observations/1`).
- New setting `AMEESH_NODE`: the `node` binary used by a repository's release
  planner.
- [Note 2.20.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.20.0.md)

### 2.19 — 12 December 2026

- A project milestone can reference a document of its card. Migration 0659.
- `auth_blocked` is held per account, with a 30-minute hysteresis, instead of
  flapping.
- The train names the lots it defers at composition; the freeze refuses a
  migration number that is not contiguous with the target.
- [Note 2.19.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.19.0.md)

### 2.18 — 12 December 2026

- New setting `AMEESH_SESSION_LOT`, set by the runner: a role session no
  longer rewrites a lot that has its own session.
- `ameesh decide ask --question -` reads the question from standard input.
- [Note 2.18.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.18.0.md)

### 2.17 — 12 December 2026 (2.17.0, 2.17.1)

- New command `ameesh budget account BILLING_ACCOUNT [--json]`: read the daily
  envelope of one billing account.
- [Note 2.17.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.17.0.md)

### 2.16 — 11 December 2026 (2.16.0 to 2.16.3)

- New command `ameesh conversation tail`: a bounded read of an agent's own
  conversation journal.
- New command `ameesh portfolio change`: add delegates and projects to an
  existing portfolio order. Migration 0658.
- Staging purges its old snapshots; an agent's `gh` can no longer merge a
  release branch straight into production.
- 2.16.1: service-level alerts and budget pauses are grouped into one message.
- [Note 2.16.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.16.0.md)

### 2.15 — 11 December 2026 (2.15.0 to 2.15.3)

- `ameesh action standing request --recipient-domain DOMAIN`: a standing
  approval for e-mail can be bounded to recipient domains. Migration 0657.
- Review falls back to the declared smaller rule when a model family is held
  for quota; prevalidation at freeze reports the lot's own tests and the
  contract tests separately.
- Migrations 0655 and 0656 record why a host was asked to return.
- [Note 2.15.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.15.0.md)

### 2.14 — 10 December 2026 (2.14.0, 2.14.1)

- Portfolios: `portfolio create --delegate`, and `portfolio move-before
  --approval - [--to-end]` lets a bound agent move a project with a human
  editor's approval. Migration 0654.
- The owner can sign a review exception for one lot.
- Prevalidation at freeze runs the lot's direct witness tests first.
- [Note 2.14.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.14.0.md)

### 2.13 — 8 to 10 December 2026 (2.13.0 to 2.13.16)

- New setting `AMEESH_ATTACH_CRITICAL_IDLE_S` (default 1200): an interactive
  takeover of a critical agent that stays idle gives the lease back.
- `ameesh migrate --dry-run --json` reports the applied high-water mark per
  namespace; `ameesh work plan` accepts several projects in one call.
- The number of reviews required is bounded by the model families eligible
  for the change; health probes settle without a model turn; staging names
  the cause of a failed preflight and retries a host that came back.
- [Note 2.13.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.13.0.md)

### 2.12 — 8 December 2026 (2.12.0 to 2.12.3)

- `ameesh hosts HOST --hold --until 2h --reason R --lot N`: a host hold can
  name the lot it waits for, with a reminder before it ends. Migration 0652.
- The automatic drain of a host respects a staging run in progress.
- [Note 2.12.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.12.0.md)

### 2.11 — 8 December 2026

- `ameesh notify --hold-strict` (or `AMEESH_NOTIFY_HOLD_STRICT`): an opt-in
  strict maintenance hold for the alert pusher.
- `ameesh notify list --limit N --cursor TOKEN --type KIND`: bounded pages
  with a stable cursor.
- [Note 2.11.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.11.0.md)

### 2.10 — 8 December 2026 (2.10.0, 2.10.1)

- New command `ameesh gallery` and a Claude Code add-on, `/gallery`: a
  read-only panel of personal decisions, active lots and roadmap milestones.
- [Note 2.10.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.10.0.md)

### 2.9 — 7 December 2026

- New command `ameesh host staging-off HOST`: the proof that a burst host is
  stopped; staging postpones such a host instead of failing.
- [Note 2.9.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.9.0.md)

### 2.8 — 7 December 2026 (2.8.0, 2.8.1)

- `ameesh host release-check HOST --for DURATION`: a wake-up scheduled inside
  the drain window holds the release of the host.
- [Note 2.8.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.8.0.md)

### 2.7 — 7 December 2026

- New command `ameesh github usage [--hours N] [--local]`: forge API quota
  spent per host and hour.
- `ameesh work merge-pr --via-api`: merge through the forge's API, for pull
  requests that touch CI workflows.
- `ameesh work reviewer --exclude-family FAMILY | --clear-exclusions`: keep a
  model family out of the review of one lot.
- [Note 2.7.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.7.0.md)

### 2.6 — 7 December 2026 (2.6.0, 2.6.1)

- New command `ameesh work set-title <id> <title> --reason R`: correct the
  title of a lot, journaled.
- `ameesh notify raise --update`: change the text or severity of an open
  application alert. Migration 0651.
- Titles and reasons copied into the public repository pass a publication
  guard.
- [Note 2.6.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.6.0.md)

### 2.5 — 7 December 2026 (2.5.0 to 2.5.2)

- New command `ameesh notify send`: a one-shot notice to a human or a team
  route, delivered once, with no open state to resolve. Migration 0650.
- 2.5.2: a lot whose tests turn red inside a packet goes back to its author
  automatically, with the cause; a staging run in progress forbids stopping
  its host.
- [Note 2.5.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.5.0.md)

### 2.4 — 6 December 2026 (2.4.0 to 2.4.2)

- A packet leaves as soon as it is ready; the hourly packet slots are gone.
- A delegate can verify a roadmap link with the project manager's approval.
  Migration 0649.
- 2.4.1: `ameesh portfolio gantt` shows, per lot, the estimate in force and
  its p80.
- [Note 2.4.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.4.0.md)

### 2.3 — 6 December 2026 (2.3.0 to 2.3.4)

- `ameesh work plan <id> --estimate-clear`: withdraw the estimate in force of
  a lot, by its exact source. Migrations 0647 and 0648.
- New setting `AMEESH_EXECUTOR_ROLE`, for an installation whose executor
  database role is renamed.
- 2.3.3: mail sent to an agent about a closed lot is delivered, and says the
  lot is closed.
- [Note 2.3.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.3.0.md)

### 2.2 — 6 December 2026

- Releases are cut when a packet is merged (`release.trigger: packet-merge`
  in the canon policy).
- A publication guard keeps content of private repositories out of public
  issues; the new setting `AMEESH_PRIVATE_REPOS` adds repositories to the
  list it protects.
- Migration 0634 closes a compatibility window on roadmap project links:
  every new link event must carry its authority marker. It is declared *not
  additive*: an older package that still writes links without the marker is
  refused, so upgrade the package before, or together with, the schema.
- [Note 2.2.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.2.0.md)

### 2.1 — 5 December 2026

- New command `ameesh staging-vm-reread --reason TEXT`: after an
  administrator's action on a host, re-read its installed files against the
  attested staging commit.
- [Note 2.1.0](https://github.com/manaty/ameesh/blob/main/docs/versions/2.1.0.md)
