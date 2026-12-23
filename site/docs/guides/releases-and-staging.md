# Releases and staging

This page follows a change from the moment an agent finishes it to the moment
it runs on the team's hosts: freeze, review, packet, merge gate, release,
staging. It describes the path the ameesh project itself uses, as delivered by
the development module (`dev`); each step is driven by the canon of the
project, so a team that does not declare a step does not get it.

## Vocabulary

| Term | Meaning |
|---|---|
| **lot** | a unit of work (a work item), with an assignee and a branch |
| **freeze** | the author declares one exact commit of the lot ready for review (`ameesh work milestone <id> frozen --sha SHA`); the project's static checks run first and a red result refuses the freeze |
| **verdict** | a reviewer's answer on the frozen commit: `ok` or `blocked` |
| **model family** | the vendor line of a model (for example the Claude, Codex or DeepSeek family); review rules count reviews from *distinct* families |
| **packet** | several frozen, reviewed lots composed on one integration branch and tested together, once, before they are merged |
| **train** | the service that composes packets, waits for their test run and promotes them; one host holds its lease at a time |
| **merge gate** | the check that refuses a merge unless the frozen commit, the required verdicts and the required test runs all agree |
| **release** | a tagged version, with generated notes |
| **staging** | the environment that runs the latest release before anything else does; for ameesh itself, the team's own agent hosts |

## From a finished lot to a merged packet

1. **Freeze.** The author freezes the lot at a full commit SHA. Reviewers are
   designated at that moment, from the model families the canon allows for
   the [review class](review-classes.md) of the change. The tests mapped to
   the changed files can be run at freeze, before any reviewer spends a turn
   (prevalidation).
2. **Review.** Each designated reviewer writes a verdict on the frozen commit.
   A corrected lot is frozen again; a blocking verdict on a commit that has
   been replaced no longer blocks.
3. **Composition.** Ready lots are composed into a packet. The composition is
   recorded with the lots it contains (`ameesh work packet record`, read back
   with `ameesh work packet show`). A lot whose tests turn red inside the
   packet is taken out and returned to its author with the cause; the packet
   is recomposed without it. Lots left out are listed with their reason in the
   release notes.
4. **Merge.** ameesh merges a packet itself once its full test run is green
   and the gate accepts every unit (`ameesh work merge-pr`; `--via-api` merges
   through the forge's API when the change touches CI workflows). When the
   merge produces exactly the tree the packet's run already tested, the target
   branch does not run the full suite again.

Since 2.4 a packet leaves as soon as it is ready: there is no fixed hourly
slot any more.

### Review designation

`ameesh work reviewer <id>` shows and corrects the designation of a lot:

- `--floor N` raises the number of reviews from distinct families the gate
  requires for this lot;
- `--exclude-family FAMILY` keeps one model family out of the review of a lot,
  for example for confidentiality: that family is never designated and its
  `ok` does not count, while the required number of reviews stays the same;
  `--clear-exclusions` withdraws the exclusions;
- `--remove` withdraws a designation.

When a family the rule needs is paused for longer than the canon's threshold
(budget pause or quota), the canon may allow a declared fallback to fewer
reviews. Using the fallback is recorded as a lowering of the requirement on
the lot, never applied silently. The owner can also sign a review exception
for one lot; the review it stands in for remains due and is not waived by
the merge.

## From a merged packet to a release

A project chooses when releases are cut in the `release` block of its canon
policy:

```yaml
release:
  trigger: packet-merge     # cut a release when a packet is merged
  debounce_seconds: 0       # wait this long for another merge first
```

With `trigger: packet-merge`, every merged green packet becomes a release:
the head is tagged, the notes are generated, and staging is deployed. The
other value, `cutoffs`, releases at fixed hours declared in the canon, which
is what the ameesh project did until 1.89 (two cuts a day).

**The version number follows the content.** A script reads what changed since
the previous tag and sets a floor:

- **major** — a breaking change: a migration that drops or rewrites data, a
  command, option or `AMEESH_*` setting removed;
- **minor** — a new migration, command, option or setting;
- **patch** — anything else.

The generated note of each release states that level and what triggered it,
lists the packets and lots included, and lists the lots excluded at the cut
with the reason. They are published in
[`docs/versions/`](https://github.com/manaty/ameesh/tree/main/docs/versions).

```
ameesh release calendar                  # the compiled cutoffs and the next one
ameesh release packet-watch [--dry-run]  # alert the composer and the pilot when ready lots wait and the target is free
ameesh release retag --version V --sha SHA --reason R   # declare a verified retagged release
ameesh release abandon …                 # give up a frozen cut whose test run is conclusively red
ameesh release stable designate|publish|pin|verify      # weekly stable channel and its pin file
```

The **stable channel** designates one release a week (`ameesh release stable
publish`, tag `stable/<week>`); a consumer that does not want every release
follows it through a single pin file, checked with `ameesh release stable
verify`.

## Staging

After a release is tagged, the staging run installs it host by host and writes
an **attestation**: which commit is now active on which host. A lot reaches
`delivered` when the release that contains it is attested active on staging.

What the run takes care of:

- **Migrations first.** Schema migrations are applied before the code is
  switched. `ameesh staging-migrations` is the read-only check of the pending
  SQL files against the project's policy, which says which non-additive changes are allowed.
- **Hosts that are off.** A *burst host* is a virtual machine that is started
  only when there is work and stopped otherwise. Staging waits, within a
  bound, for a burst host that is starting; a burst host that is provably
  stopped is postponed and catches up when it comes back
  (`ameesh host staging-off HOST` shows that proof). A staging run in progress
  forbids stopping the host it is working on.
- **Agents at work.** `ameesh host release-check HOST [--for 2h]` lists what
  would be interrupted by draining a host: open lots of the agents placed
  there, and scheduled wake-ups due inside the drain window.
- **Files staging cannot install.** Some files need an administrator's
  action (for example a system unit owned by root). After such an action,
  `ameesh staging-vm-reread --reason TEXT` re-reads the host against its
  attested commit, read-only, and clears the "checks stale" mark.
  `ameesh release catchup` declares a manual catch-up of a postponed host in
  the trace.
- **What is really deployed.** The attestation only proves the main runtime.
  `ameesh staging-components` reports every component of every host against
  the active release: see [Deployed components](../concepts/deployed-components.md).

```
ameesh release staging-needed [--apply]   # merged fixes that hold lots before staging; --apply runs staging without a tag
ameesh release attest --version V …       # the staging agent attests a handed-over staging
ameesh release inventory --version V --sha SHA   # the staging agent records the complete staging inventory proof before a tag
ameesh staging-migrations --repo DIR --sha SHA --project P --file PATH
ameesh staging-vm-reread --reason TEXT [--json]
ameesh staging-components [--json] [--no-local] [--reconcile [--dry-run]]
ameesh host release-check HOST [--for DURATION] [--json]
ameesh host staging-off HOST
```

## Production is a signed action

Nothing on this page reaches a production system by itself. A production
deployment is an irreversible action: it goes through
[the gate](../concepts/actions-and-gate.md) and needs a receipt signed by a
human. Since 2.16, the guard around the `gh` commands that agents run also
refuses a direct merge of a release branch into a production branch.

## Seeing where things stand

```
ameesh debit [--check]        # lots waiting by age, reviews due per reviewer, holds, idle agents with due work
ameesh ci status <lot>        # latest CI runs and failing tests of a lot
ameesh work packet show <lot|carrier>   # the recorded composition of a packet
ameesh progress               # lots, agents, milestones, budget
```

See also the [CLI reference](../reference/cli.md) and
[What changed since 2.0](../releases/since-2.0.md).
