# Migration reservations (L122, #711)

Reserve numbers before writing migration files. The existing command remains
compatible, including its single-lot JSON object and target-branch scan:

```sh
git fetch origin
ameesh work migration 711 --repo /path/to/clone
```

The legacy next-free allocation reads the same source as the `migration-gap`
gate (#10900): the lot's target branch and its active reservations. The
proposed number is the smallest free number above the target head, skipping
active reservations of that target (a slot reservation on another target
branch does not count). A legacy scalar `work_items.migration` of another lot
in the same repository is skipped too, on any target: `0390` keeps its unique
index global to the repository. The default slot is aligned on the target
read for the allocation, even when the lot has no recorded `branch_target`.
Unmerged branches, the worktree and the installed package no longer count, as
for an exact number (`--number N`, #2620). The target is
`branch_target`, else the project target, else the repository's declared
target — `git config ameesh.target`; never the clone's default branch
`origin/HEAD`, and without a declared target the command refuses (#2660);
published `origin/` first. `--skip-branch` is still accepted and still refuses
a trunk branch (#1603), but it no longer changes the next-free scan. An exact
number reads only the target branch (#2620): a number carried by an unmerged
branch no longer refuses it, since a package renumbers that branch's migration
when it lands (#2400).

Landing consumers can reserve several symbolic slots in one transaction. Fetch
the target first, then pass its full commit SHA. Repeat `--slot` in the required
migration order; numbers are contiguous and the entire batch either succeeds
or rolls back.

```sh
git fetch origin
sha=$(git rev-parse origin/develop)
ameesh work migration 702 --repo /path/to/clone \
  --target-branch develop --target-sha "$sha" \
  --slot schema --slot backfill --json
```

The result is an array, in the requested slot order:

```json
[
  {"lot":702,"slot":"schema","id":21,"number":377,"project":"nexlink",
   "target":{"repo":"github.com/manaty/nexlink","branch":"develop"},
   "targetSha":"0123456789abcdef0123456789abcdef01234567","status":"reserved"},
  {"lot":702,"slot":"backfill","id":22,"number":378,"project":"nexlink",
   "target":{"repo":"github.com/manaty/nexlink","branch":"develop"},
   "targetSha":"0123456789abcdef0123456789abcdef01234567","status":"reserved"}
]
```

`slot` is the symbolic name used by a consumer's `@MIG(slot)@` marker. `id` is
the numeric database record identity; `number` is the migration number.
Slots are unique per lot. `default` belongs to the legacy single reservation.
`target.repo` is the lot repository's canonical GitHub origin,
`github.com/<owner>/<repo>` in lowercase: the same key the legacy projection
writes, so a clone reached through another scheme or port allocates in the same
space (a non-GitHub origin is refused). It is distinct from the local clone
path. Branches omit `origin/`, `refs/heads/` and `refs/remotes/origin/`.

The allocator uses the key `(target.repo, target.branch)`. `project` is
context data: projects sharing a repository and target share their numbers. The first
number is `max(migrations on the target at targetSha, active reservations of
the same key) + 1`. Source branches, other branches, the worktree and installed
package do not contribute to this floor. Legacy reservations are projected
into the same records and the legacy allocator also reads active slot numbers,
picking the smallest free number above the target head among the active
reservations of the same target (#10900). There is no independent migration
counter.

The target is inspected in the provided clone: its `origin/<branch>` ref takes
precedence over the local branch. The CLI does not fetch or attest remote
freshness. A landing coordinator must fetch, reserve and recheck the remote
target before applying a batch. A mismatch of the supplied SHA and the clone's
target is refused. A target ref moving during allocation rolls the transaction
back. Reservations at an earlier SHA remain `reserved` when their number is
absent from the new target. Target requalification never releases a reservation
of an open lot; these numbers still contribute to the allocation maximum (#4430).
When the ancestor's number is already present, the record becomes `landed`,
including when another lot reserves before the landing caller reports success.
Reservations whose SHA is not an ancestor remain active and contribute to the
maximum; a stale or diverged clone cannot release them. Requalifying one's own
slot to a non-descendant is refused. Missing history also refuses allocation,
requiring a fetch before ancestry can be proved. Requalification retains each
slot's technical identity.

Replaying the same batch at the same SHA preserves its numbers and creates no
new journal entries. A batch containing already reserved slots must replay
those same contiguous slots in order; partial replay mixed with new slots is
refused. A new independent batch may name other slots. Allocation requires an
open lot with a project and a known migration layout.

Read or transition the slots explicitly:

```sh
ameesh work migration 702 --list --json
# Optional --slot filters the read-only array.
ameesh work migration 702 --repo /path/to/clone \
  --slot schema --slot backfill --target-branch develop \
  --target-sha "$sha" --reservation-id 21 --reservation-id 22 --release --json
# After landing, pass the new target commit containing the numbered files.
landed_sha=$(git rev-parse origin/develop)
ameesh work migration 702 --repo /path/to/clone \
  --slot schema --slot backfill --target-branch develop \
  --target-sha "$landed_sha" --reservation-id 21 --reservation-id 22 --landed --json
```

A release matches the original reservation SHA. Landing requires that the
reserved SHA is an ancestor of the supplied target commit and that each
reserved number appears in its migration directory. The consumer remains
responsible for checking the migration contents. Repeated lifecycle transitions
are idempotent. Released slots can reserve again; landed slots retain their
history and cannot be released or reused. A landing transition (`merged`,
`promoted`) lands the slot even when `work_items.migration` is set to NULL in
the same statement or transaction; a release without landing (lot `closed`, or
projection cleared while the lot stays open) leaves it `released`. A lot
returning from `merged` to `blocked` keeps its landed number: the projection
never turns a landed record back into `reserved`, so the transition cannot
collide with a number another lot reserved meanwhile. A lot that already
landed keeps `landed` when it is closed with `work_items.migration` still
set (`merged -> closed`): the projection never turns it back into `released`
either, so the landing record is not lost. If that lot reserves a new number,
the record follows the new number as `reserved`. 0432 and 0467 each carry the
rules in full, since unapplied files are not guaranteed to be applied in
numeric order, but they do not leave the same state: 0467 also preserves
`landed` for a projection that gives `released` (`merged -> closed`), where
0432 only preserved it for `reserved`. Migration 0420 is not in the tree;
should it return, it is only a copy to align with these definitions. 0467 is
already applied and immutable, so its header's older claim that the last
applied leaves the same state is superseded by this paragraph. Explicit
cleanup and landing remain possible after the lot is closed or merged. The
reservation stays active across freeze, review and lot-state changes until
explicitly landed or released, or the lot enters a terminal state.

Migration `0419_migration_reservation_slots.sql` adds the reservation table,
a partial unique index on reserved numbers and a trigger for the old
`work_items.migration` projection. Existing legacy records have a null
`targetSha`; they appear under `default` and use `branch_target` when recorded.
When no target was recorded, `target.branch` stays null: SQL cannot determine
the Git default branch. That reservation conservatively occupies its number
on every target of the repository until a target is set or the legacy record
is released/landed. A SQL guard serializes this overlap check with named slots,
so an absent project or target cannot bypass uniqueness. They keep the original CLI lifecycle. New named
slots always have a pinned SHA and use the explicit lifecycle above. Releasing
a legacy primary number never promotes a named slot to `default`: the named
slot keeps its number, identity and status. A legacy allocation with no primary
number and active named slots is refused; use the named slot API instead.

Packet candidates adding numbered SQL migrations must hold an active reservation
on that repository and target. A missing reservation produces a
`migration-collision` cause; an unreadable registry is a candidate read error.
A candidate also leaves the ready list with a `migration-gap` cause when one of
its added numbers is not in the contiguous run that begins just above the target
head: a number reserved but not merged would leave a hole, and the later file
would land below the ledger's top and never be applied. A number at or below the
target head is refused for the same reason (`case: behind`). The run is computed
over the ready candidates of the package, which travel together because they
share one ordered schema history; a candidate removed for another cause no
longer fills its slot, so the check is repeated. The author renumbers and
freezes again; the composer never renumbers. Modifying an existing historical
migration does not require a new reservation.

The freeze gate applies the same check to the lot alone (#10334). When an
integration train serves the lot's target (`<project>:<branch>`), a gap
(`case: gap`) does not refuse the freeze: the train renumbers each added
migration to the first free number above its composed prefix (#10724, #10865).
The gap is printed as a warning and written in the freeze milestone note
(#10891). The train still refuses what it cannot renumber, and a number at or
below the target head, a target with no train, or a repository whose
migration layout cannot be read, or whose migration directory has no numbered
file yet on the target base, is still refused at freeze. The layout is resolved
as the train resolves it on its target clone: the configuration, otherwise
inference on the target base tree (same rule, an ambiguous tree gives none),
never on the lot's checkout; a gap is tolerated only in that same directory.

The named allocator takes a repository advisory lock (unknown legacy targets
span branches), then the target lock, then affected lot rows in id order.
Ancestry and lifecycle observations are made under the repository and target
locks, before lot rows are edited.
Upgraded legacy allocation, release, project/branch edits and lifecycle writers
also take repository locks before the lot row. Moving a legacy reservation locks
both old and new repositories in sorted order; release locks the old repository.
The repository is rechecked after locking the lot: if it changed concurrently,
the operation rolls back with a readable retry error instead of taking another
repository lock after the row lock. The named path retries a deadlock victim
from clients using the older lock order; every failed attempt rolls its records and journal back.
The upgraded `work_items` writers (`move`, `set_app`, `set_branch`, `close`,
`close_merged`, `reserve_migration`) retry a 40P01 victim the same way, with
bounded attempts: the retry re-runs in the repository-before-lot order and
finds the locks the other transaction released.

During rollout, install the additive schema and upgrade/restart legacy writers
before enabling named reservations. Pre-0419 code does not see named slots or
recognize the compatibility guard's constraint in its retry loop: it may receive
a uniqueness error or be a deadlock victim. The database rejects the conflicting
write, so no duplicate is accepted. Enabling the new code first on an unmigrated
schema fails because the reservation table is missing.
