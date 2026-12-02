# Roadmap projects

A roadmap project is a result the team commits to for someone: who benefits,
what changes for them, how acceptance is verified and which human answers for
it. Since v1.84 (#6884) ameesh keeps projects next to the work: the
definition lives in the canon, and decisions, milestones, versions and links to
lots are recorded in the database against the exact canon revision. Clients
read and write them through `ameesh portfolio`, which always prints one JSON
object (`ameesh-portfolio/1`).

## 1. Declare the project in the canon

Add a Project card to the canon and submit it through the canon's usual review.
The qualified ID is `<canon>/<id>`; renaming the title or moving the file keeps
it. All six fields below are required, and `responsible` must resolve to a
Member of the same canon.

```yaml
---
type: Project
id: collect
title: Offline field collection
beneficiaries: [Field operators]
outcome: Operators can complete a collection while disconnected
acceptance_criterion: The recorded field trial confirms that all samples survive reconnection
responsible: human:alice
---
```

Optional fields: `products` and `documents` (opaque references such as
`{type: document, ref: runbook-17, revision: "4"}`), and `related_projects` /
`predecessors` (another Project ID of this canon, or a qualified ID in another
canon). Use a new ID for each result of a split or a replacement.

```sh
ameesh canon check --canon acme      # errors with their member and path
ameesh canon sync --canon acme       # applies the Project set with the canon
ameesh portfolio get acme/collect
```

A sync that reads the canon partially, or finds an invalid Project card, keeps
the previous definitions. A removed card leaves the active list, but its ID and
history stay readable with `portfolio get`.

## 2. Record decisions

Every change is a versioned decision document (`ameesh-project-decision/1`)
applied with `ameesh portfolio apply ID FILE`. It carries a stable
`decision_id`, the canon `revision` and the `expected_version` read just
before, so a stale read is refused and a lost response is recovered by replaying
the same file with the same actor: the original receipt comes back.

```sh
project=acme/collect
ameesh portfolio get "$project" > project.json
jq '{
  schema:"ameesh-project-decision/1", decision_id:"kickoff-01",
  revision:.definition.revision, expected_version:.lifecycle.version,
  operation:"engage", data:{}, source:{kind:"decision",ref:"kickoff-minutes"}
}' project.json > engage.json
ameesh portfolio apply "$project" engage.json --actor human:alice
```

The operations are `engage`, `suspend`, `resume`, `abandon`, `reopen`,
`milestone`, `designate` (next and delivery milestones), `propose-target`,
`accept-target`, `revise-forecast`, `observe` (a dated result with its
proof), `target-version`, `distribute` (per product and platform), `deliver`,
and `attach` / `detach` to link a lot or a WorkPackage as a contribution or a
prerequisite. A target date can be a day, a month, a window or explicitly
unknown.

A human terminal acts with `--actor human:ID`; its real Unix account and host
must match an entry of `local_accounts` on that Member's card. A runner or a
bound session acts as its agent. Engaging, delivering or changing the state of a
project requires the responsible human recorded in the applicable canon
revision.

## 3. Read the portfolio

```sh
ameesh portfolio list --id acme/collect --id acme/ledger   # summaries, distinct lot counts
ameesh portfolio get acme/collect                          # definition, lifecycle, work, history
ameesh portfolio affected 123                              # projects lot 123 contributes to
```

A summary gives the title, outcome, responsible, state, initial delivery target,
delivery forecast, next milestone and last verification; an absent fact is
`null`, and undated projects remain selectable.

## 4. Share an ordered portfolio

A named portfolio has its own members, readers, editors and order. Each editor
reads the current version before moving a project, and sends a stable decision
ID with it.

```sh
ameesh portfolio create release-board --id acme/collect --id acme/ledger \
  --editor human:alice --editor human:bruno --reader human:reader --actor human:alice
ameesh portfolio order release-board --actor human:alice > board.json
ameesh portfolio move-before release-board acme/ledger acme/collect \
  --if-version "$(jq -r .portfolio.version board.json)" --decision-id ledger-first --actor human:alice
```

Exit status **3** means another editor advanced the order first: read it again
and confirm the intent before a new decision. The two portfolio tables are
protected by row-level security. On a local installation that only runs
`ameesh migrate`, apply the role contract once before creating the first named
portfolio:

```sh
python -m ameesh.droits_roles --sql-dir deploy/sql --only role-roadmap-portfolio.sql
```

## 5. Check it end to end

The executable acceptance scenarios cover offline collection, route automation,
accounting cutovers, decision recovery, client selection and shared ordering,
against a local Git canon and PostgreSQL:

```sh
python -m pytest -q tests/test_9656_project_acceptance.py
```

Run from an agent session, they skip as inconclusive, because they need real
human terminals; CI runs them in full.

## Reference

- [Portfolio contract v1](https://github.com/manaty/ameesh/blob/main/docs/api/portfolio-v1.md): every command, field and decision operation.
- [Project cards](https://github.com/manaty/ameesh/blob/main/docs/ROADMAP-PROJECT-CARDS.md): the canon card in detail.
- Schemas: [decision](https://github.com/manaty/ameesh/blob/main/docs/schemas/ameesh-project-decision-1.schema.json) · [response](https://github.com/manaty/ameesh/blob/main/docs/schemas/ameesh-portfolio-1.schema.json).
