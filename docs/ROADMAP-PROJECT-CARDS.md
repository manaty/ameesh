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
