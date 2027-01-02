# Roadmap Project cards

The federation's normal canon review accepts changes to the definition. Put a
Markdown card in the federation's Ameesh scope. A minimal card looks like this.

```yaml
---
type: Project
id: field-capture
title: Collect observations offline
beneficiaries: [Field operators]
outcome: Observations survive a network outage
acceptance_criterion: The field team recovers every recorded observation after reconnecting
responsible: human:alice
---
```

The qualified ID is `<canon>/<id>`. The canon follows the existing federation
identity rules. Declare the federation ID in `federation.yaml` to make it
independent of the checkout directory. The card ID uses the same local grammar
as WorkPackage IDs. Renaming the title or moving the file keeps this ID.
All six fields are required. The responsible human resolves to one Member in
the same canon. The outcome and acceptance criterion are nonempty strings.

An optional `execution_project` names the Application whose capacity plan
includes this card by default. An Application can instead select qualified
Project IDs explicitly with `roadmap_projects: [canon/project, canon/other]`;
an empty list selects none. `portfolio list` exposes `execution_project`.

Optional `first_milestone` and `target` are one-line planning notes, each at
most 200 characters. They appear in `portfolio list` and `portfolio get`; they
do not create a milestone or a commitment. `first_milestone` names the first
phase the team plans to reach and `target` is the team's own target label.

```yaml
first_milestone: Field kickoff
target: 2027-Q1
```

An optional `delegates` object names the principals allowed to act for the
responsible human. `links` lists humans or agents allowed to attach and detach
project links; a bound agent link delegate may also verify a proposal with an
approval reference, while only a human delegate (or the responsible human)
applies a signed verification from the storage-owner connection. The approval
names the responsible human or a human link delegate; the card is the authority
granted to the agent. `dates` lists the humans and agents allowed to record
milestones and date decisions. A human date delegate still needs an
owner-signed decision for `accept-target` and `revise-forecast`. A bound agent
date delegate records `milestone`, `accept-target` and `revise-forecast` with a
top-level `approval` reference and its active L41 session binding; the event is
journaled as delegated. The same delegate may `designate` `next_milestone`
and/or `delivery_milestone` with that approval and binding, but only to a
milestone it created itself and never to null (#9896); a human date delegate
cannot `designate`. The approval names the responsible human, the approval
instant and the client's external reference. The card is the authority granted
to that agent; ameesh does not verify the client's external approval. The SQL
guard also proves the writer is that agent's enrolled limited login on the
agent's registered host, not a connection that merely names it, and that the
L41 binding belongs to that agent and host. Other lifecycle operations remain
with the responsible human.

```yaml
delegates:
  links: [agent:field-bot]
  dates: [human:bruno, agent:field-bot]
```

A card rewrite that changes `outcome`, `acceptance_criterion`, `first_milestone`
or `target` leaves every already attached lot under the old revision visible
with its `attached_revision` and a `scope_gap` listing the changed fields.
Until the link is re-attached to the current revision with a top-level `reason`
and a new decision ID, `observe` and `deliver` are refused; the attachment
revision is exposed by `portfolio get`, `portfolio affected`, `portfolio gantt`
and `ameesh work show` (#11801). Re-attachment preserves the link's milestone
(an omitted milestone keeps the existing one, a different one is refused) and
its verification: a human re-attachment keeps a verified link verified, and an
agent cannot re-attach a verified link. No automatic relaunch or detachment
occurs.

Optional `products` and `documents` are lists of opaque references such as
`{type: document, ref: runbook-17, revision: "4"}`. Each entry requires
`type` and `ref`; a revision is optional. Local entries of `related_projects`
and `predecessors` name another Project ID in this canon. Qualified IDs can
reference another canon. Use a new ID for each result of a split or a
replacement. To keep a link to a predecessor whose card was removed, pin its
earlier revision in the same canon.

```yaml
predecessors:
  - id: old-capture
    revision: home:projects/old-capture.md@<full-git-commit>
```

Run `ameesh canon check` to see errors with their member and path. Then run
the usual `ameesh canon sync` against the accepted remote branch. It applies
the Project set in the transaction that verifies the canon, preserving the
previous definitions on partial reads or invalid Project declarations. After
removal the qualified ID and history remain available, and the active list
excludes it. The applicable revision identifies the accepted snapshot that
introduced the current definition or reactivated the project. A commit that
leaves both unchanged preserves the revision and its history entry.
