# What changed since 2.0

ameesh 2.0.0 was released on 5 December 2026. Nine days and 89 releases later
the project is at **2.29.5** (14 December 2026). Releases are small because
one is cut every time a tested packet of changes is merged.

This page groups what those releases delivered by theme. The list by version
is on the [Releases](index.md) page, and each version has a detailed note in
[`docs/versions/`](https://github.com/manaty/ameesh/tree/main/docs/versions).
Nothing was removed: a 2.0 installation upgrades by installing the package
and running `ameesh migrate`.

A few words used below: a **lot** is a unit of work; a **packet** is a set of
reviewed lots tested and merged together; **staging** is the environment that
runs each release first; a **burst host** is a virtual machine started only
when there is work.

## Releases cut by the work itself

- **A release per merged packet** (2.2). The canon policy of a project chooses
  `release.trigger: packet-merge`; each green packet that is merged is tagged,
  gets generated notes and is deployed to staging.
- **No more hourly slots** (2.4). A packet leaves as soon as it is ready.
- **The number follows the content.** Each generated note says why the version
  is a minor or a patch: a new command, option, setting or migration makes a
  minor.
- **Notes that say what was left out.** Each note lists the lots excluded at
  the cut and the reason (a red test, a head that moved, a later cut).
- **A publication guard** (2.2, 2.5, 2.6). Titles and text from private
  repositories are kept out of public issues, commit messages and release
  notes; `AMEESH_PRIVATE_REPOS` extends the list of protected repositories.

See [Releases and staging](../guides/releases-and-staging.md).

## Packets and the merge gate

- **A red lot goes back by itself** (2.5.2). When a lot's tests fail inside a
  packet and the failure is attributed to it, the lot returns to its author
  with the cause and the packet is recomposed without it.
- **Tests before reviewers** (2.14, 2.15). At freeze, the lot's own witness
  tests run first, and the result separates "the lot" from "the contracts it
  might break".
- **A frozen lot stays reviewable** (2.5.2). A validated lot whose only new
  commits are tests can be frozen again without restarting its review.
- **No repeated full run** (2.25.2). When merging a packet produces exactly
  the tree its test run already covered, the target branch reuses that run.
- **Merging pull requests that touch CI** (2.7): `ameesh work merge-pr
  --via-api`.
- **Composition is explained** (2.19). The train names the lots it defers and
  why; the freeze refuses a migration number that does not follow the target.

## Review designation

- **Exclude a model family from one lot** (2.7): `ameesh work reviewer <id>
  --exclude-family FAMILY`, for example for confidentiality. The required
  number of reviews does not change.
- **The required number follows who can review** (2.13). The need is bounded
  by the families eligible for the change.
- **Declared fallbacks, never silent ones** (2.13 – 2.19). When a family is
  paused or held for quota beyond the canon's threshold, the declared smaller
  rule applies and is recorded on the lot as a lowering of the requirement.
  An `ok` from the author's own family does not switch the fallback off.
- **An owner-signed review exception** (2.14) for one lot; the review remains
  due.
- **Old verdicts stop blocking** (2.4). A blocking verdict on a commit that
  has been replaced becomes information.

## Staging that copes with real hosts

- `ameesh staging-vm-reread` (2.1) re-reads a host after an administrator's
  action.
- `ameesh host staging-off` (2.9): staging postpones a burst host that is
  provably stopped, and (2.26.3, 2.29.3) waits within a bound for one that is
  starting or stopping.
- `ameesh host release-check --for` (2.8): a wake-up scheduled inside the
  drain window holds the host.
- A staging run in progress forbids stopping its host (2.5.2); the automatic
  drain respects a staging run (2.12.1).
- The staging preflight names the cause of a failure and retries a host that
  came back (2.13.11); the health check tolerates the wave of restarts a
  staging causes (2.29.2).
- Staging purges its old snapshots (2.16).

## Knowing what is really deployed

The largest addition of the period (2.27.3 to 2.29.4). A release installs
several components by different paths, and only the main runtime was proven
by staging. ameesh now has:

- a **registry** of deployed components per project (2.27.3);
- **version probes** in host health, which never execute an
  administrator-owned helper to read it (2.27.4);
- the **host × component report**, `ameesh staging-components` (2.28): up to
  date, behind (with its age), incompatible, due soon, inconclusive;
- **one lot per host × component** that stays behind, opened and closed by
  `ameesh staging-components --reconcile` (2.29.0);
- a map from **repository paths to components** (2.27.4), and a **deployment
  hold** on a delivered lot whose change is installed outside staging
  (2.29.4);
- a `deployed` block in the canon policy that sets the bounds and switches
  the writing parts on.

See [Deployed components](../concepts/deployed-components.md).

## A repair loop, in observation

ameesh measures how defects are found and fixed before it automates any of
it. Everything in this theme observes; nothing here opens a lot, blocks a
merge or repairs anything on its own.

- **Alerts say where they come from** (2.24.2): each alert carries a bounded
  cause key and the version of the host that emitted it.
- **A structured reproduction plan** (2.25): `ameesh work reproduction-plan
  <id> --symptom-kind … --witness TEST --scope PATH`. No free text; an
  incomplete plan is refused. `ameesh debit` reminds defect lots that have
  none.
- **Proof before and after** (2.26): `ameesh work repair-proof <id>` runs the
  plan's witness test on the base tree (expected red) and on the frozen tree
  (expected green). A missing or inconclusive proof holds nothing back.
- **The report** `ameesh repair-report` counts all of this over a fixed
  window and now reads the repair policy declared in the canon (2.24).
- **A daily sweep** (2.27): `ameesh repair-sweep` summarises the report and
  groups alerts that have no lot by cause, once per window.

## Hosts that start and stop

- **A hold can name its lot** (2.12): `ameesh hosts HOST --hold --until 2h
  --reason R --lot N` reminds one hour before the end and alerts if the hold
  expires while the lot is still open.
- **A minimum time on** for burst hosts (2.24), respected by the "stop
  blocked" alert.
- **Work does not stay on a closed host** (2.25.1). After 30 minutes of a
  durable closure, the actionable lots of the host's agents return to the
  team queue.
- **Quieter alerts** (2.9 – 2.13). Disk and probe alerts of a stopped burst
  host are settled, a host that is waking is not reported as unsampled, and
  the virtual-machine service sends one message per wave instead of one per
  host.
- **Housekeeping** (2.21.3 – 2.24) removes the build outputs of retired
  agents and stale state clones — the latter only when a declared forge
  proves the content exists elsewhere.

## Accounts, budgets and quota

- `ameesh budget account BILLING_ACCOUNT` (2.17) reads the daily envelope of
  one billing account.
- **`auth_blocked` is held per account** with a 30-minute hysteresis (2.19),
  instead of alternating between blocked and healthy.
- **Budget drift is located** (2.21.3): the alert names the hours of the gap
  and whether the spender is outside the ledger.
- `ameesh github usage` (2.7) attributes forge API quota per host and hour;
  an exhausted quota is no longer read as an invalid token (2.6.1).
- **A turn that ends without a single token** does not settle its mail
  (2.16): the messages are not counted as read.

See [Budgets and cost](../concepts/budgets.md).

## Notifications to humans

- `ameesh notify send` (2.5): a one-shot notice to a person or a team route,
  with the same routes, quiet hours and retries as an alert, but nothing to
  resolve.
- `ameesh notify raise --update` (2.6) changes the text or severity of an
  open alert; `ameesh notify list` pages with a stable cursor (2.11).
- `ameesh notify --hold-strict` (2.11): an opt-in strict maintenance hold.
- A direct signal waits until the person's own agent has left it unread, and
  signals are grouped per human (2.13.8).

## Project management, continued

2.0 introduced estimates, forecasts and delegated roadmap decisions; the
following releases completed them.

- **Lots**: `ameesh work set-title` (2.6), `ameesh work reopen` (2.21),
  `ameesh work plan --estimate-clear` (2.3), several projects in one
  `ameesh work plan` call (2.13.3), a declared acceptance criterion that
  holds the closure after the merge (2.13.9).
- **Estimates**: effort and delay stored as two values (2.22), the source of
  each estimate shown on the Gantt (2.23), the reference table published on a
  schedule (2.21.2), the estimate in force and its p80 in
  `ameesh portfolio gantt` (2.4.1).
- **Portfolios**: a bound agent can move a project with a human editor's
  approval (`portfolio move-before --approval -`, 2.14), and
  `ameesh portfolio change` adds delegates and projects (2.16).
- **Roadmap**: delegated link verification (2.4) and a milestone that
  references a document of its project card (2.19).

See [Project management](../guides/project-management.md) and
[Roadmap projects](../guides/roadmap-projects.md).

## Agents, sessions and tools

- `ameesh conversation tail` (2.16): an agent reads its own conversation
  journal, a human reads their agent's.
- `ameesh agent observe A B …` (2.20): several agents in one read-only
  snapshot.
- **An idle takeover gives the lease back** (2.13). When a human attached to
  a critical agent stays idle past `AMEESH_ATTACH_CRITICAL_IDLE_S`, the agent
  returns to its runner; a human turn in progress is never cut.
- **A role session does not rewrite a lot that has its own session** (2.18).
- `ameesh gallery` and the Claude Code add-on `/gallery` (2.10): a read-only
  panel of decisions, active lots and milestones inside the harness.
- **Standing approvals for e-mail bounded by recipient domain** (2.15):
  `ameesh action standing request --recipient-domain DOMAIN`.
- **A public contract for module authors** (2.16 – 2.26): readable-body
  check, pricing a turn from a harness event stream, reading an account's
  budget, observing agents in-process, and test fixtures for process lots,
  reservations and restored databases.

## Not covered here

This page only lists what the release notes and the repository history show.
Account login, the hosted approval service and the cluster profile did not
change in a way the 2.1 – 2.29 notes record; their pages describe them as of
2.0.
