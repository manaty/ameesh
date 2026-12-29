# Check the pending staging migrations

The blocking check receives the applicator's actual pending inventory. It
reads the specified files and optional `.ameesh/staging-migrations.json` from
one exact Git commit. It never applies SQL, modifies the checkout, or reads a
staging credential.

```sh
ameesh staging-migrations --repo /path/to/project --sha FULL_COMMIT_SHA \
  --project project-name --file path/to/001_example.sql --file path/to/002_example.sql
```

For a longer or empty inventory, pass `--files-from FILE`, containing one
repository-relative path per line. This local inventory file only selects
paths: SQL and policy contents always come from the frozen Git tree. The
applicator must check precisely the files and commit it will apply, and stop
when the command returns nonzero. Output is a JSON report with a per-file
result. A missing file or malformed policy returns nonzero with a named
reason. Doubtful or unreadable SQL requires a signed owner agreement, as for
destructive SQL. A missing policy uses the generic SQL
defaults: additive SQL passes, undeclared relaxation or destruction refuses.

The generic defaults live in ameesh. They inspect static SQL inside understood
DO blocks, retaining the SQL of every branch and taking the worst class.
Function bodies are stored definitions, rather than SQL run by CREATE. Dynamic
EXECUTE, unknown procedural conditions and malformed blocks remain doubtful
and refuse without that signed agreement. A restore declaration alone cannot
authorize doubtful SQL. The real 796/797 incident files are regression fixtures: both
classify as relaxation and require a declaration and restore file.

The project policy schema is `ameesh-staging-migrations/1`. Start with
`deploy/staging-migrations-policy.example.json`. Its `declarations` object is
keyed by the full migration path. Optional `exceptions` contains reviewed
project SQL forms, grouped by `additive`, `relaxation` or `destructive`; each
entry has `pattern` (whole-statement regular expression) and `reason`.
Exceptions cannot override a matching destructive default.

Since #11412 a migration may instead be declared in its own file,
`.ameesh/staging-migrations/<migration file name without .sql>.json`: the
same entry as in `declarations`, plus `path` (the full migration path). Two
lots then never touch the same declaration file. The common file stays read
during the transition; a migration declared in both is refused, and so is a
file under that directory that is not the own file of the migration it names.

Timestamp numbering (#11412, per project). A repository that carries
`.ameesh/migrations.json` with
`{"schema": "ameesh-migrations/1", "numbering": "timestamp"}` (read on the
target) reserves no migration number. The author names the file
`<YYYYMMDDHHMMSS>_<name>.sql` (the writing time, provisional); the packet
composition replaces it with a composition timestamp strictly above the
target, in composition order, so staging and production apply the same order.
No lot waits for another lot's number, no gap is to be filled, and
`ameesh work migration` refuses with that remedy. The own declaration file,
the restore file (same prefix) and the declaration's checksum follow the
rename; the signed decision stays valid while the SQL bytes are unchanged
apart from that renaming. Numbered migrations already delivered are never
renamed; a project without the file keeps the contiguous numbering.

Optional `registries` declares tables that record newly created tables, for
example `[{"table": "ops.registry", "key_column": "table_name", "reason": "table catalog"}]`.
Names are unquoted lowercase SQL identifiers. A single literal VALUES row with
`ON CONFLICT` on the declared key and `DO NOTHING` is additive only when the
key names a table created unconditionally by the same migration. Project
destructive and relaxation exceptions still take precedence.

For a relaxation, add this entry before applying:

```json
{
  "checksum": "<SHA256 of the SQL bytes>",
  "lot": 1234,
  "restore": "rollback/001_restore.sql"
}
```

When the train renumbers an added migration (#10710), it moves the
declaration key to the new path (and any renamed restore path) when the SQL
checksum is unchanged and matches the declared checksum, or when the bytes
are exactly the deterministic renumbering of the old migration (renamed
basenames substituted, own number rewritten in comment lines only, #10865);
the declaration checksum then follows the new bytes. Any other byte change
leaves the declaration under the old path and the gate refuses it. The final
train commit carries one `ameesh-migration-path: {"from":…,"to":…,"lot":N}`
line per renamed file. If a declaration is still keyed by the old path (with
the old frozen checksum), the gate resolves it through that trace, accepts it
when the SQL bytes are the frozen migration or its exact deterministic
renumbering, and records `renumbered_from` in the report row. A declaration
keyed by the current path is authoritative, and is still checked against the
carrier lot's frozen declaration and migration bytes when the train
renumbered the file.

The gate only trusts an authenticated train composition commit: its author
and committer are `ameesh train <train@ameesh.invalid>`, its message carries
the `Integration train` JSON header with `base` and `members`, the lot is
declared in `ameesh-work:` and `ameesh-migration:` trailers, the old and new
names match that numbering, and the old file blob in the member parent is
byte-identical to the new blob in the composed tree or transforms into it by
the exact deterministic renumbering only (renamed basenames and own number in
comment lines). A trace line in any other commit message, or with a
mismatched lot, numbering or content, grants nothing. Trace lines are read
across the whole reachable history of the frozen head, not a fixed recent
window: the binding stays enforced however many commits were added after the
train composition. Records are kept by destination and provenance even when
an older train reused the same source path with another destination; an
ambiguous correspondence for the checked destination is refused, never
treated as no renumbering.

For a renumbered migration, the gate proves the correspondence: the SQL bytes
at the new path must equal the migration bytes frozen in the carrier lot's
commit or their exact deterministic renumbering, and the current declaration
must match the declaration frozen in the carrier lot's policy (or the
target/base policy when the declaration was committed there first), modulo
the authenticated file renames; only `decision`, `approval_option` and the
mechanically renumbered checksum may follow (#10702, #10865). Since #10925,
the carrier `lot` may also move to the lot of a signed owner decision covering
the same migration — the gate re-verifies `decision` and `approval_option` for
that new lot through the ordinary signed-decision proof channel — and trigger
declaration fields (`rejects_previous_writes`,
`previous_writes_justification`) may be added when the frozen declaration
does not carry them. Existing trigger fields stay fixed, and any other core
change or lot change without a valid signed owner decision on the new lot is
refused. The binding applies even when an additive migration carries a
renumbered declaration, although an additive migration still needs no
declaration. Any other modified SQL or correspondence is refused. A signed
staging authorization naming the old number (declaration and owner decision)
thus follows the renumbered migration. Since #10946 (and #10961 for multi-sum
scopes), the cited owner decision must bind the file's full SHA-256 by one of
two dated paths. The cutoff is 2026-12-21T00:30:00Z, read from the signed
request creation time (never from text), a dated constant
(`expire: 2027-01-20`).

* New decisions (created at or after the cutoff): only an explicit structured
  approved-checksum field carried exclusively by the selected option
  (`approved_sha256`, `approved_checksums`, `authorized_...`) is proof. A
  field on the request as a whole or on the answer never counts: choosing a
  refusal option must not approve the migration. Free text (question, label,
  answer text) and generic checksum fields are not proof.
  `ameesh decide ask --approved-sha256 <SHA256>` attaches the field to the
  affirmative option (`--approved-option KEY`, default `--recommend` or the
  sole option) and shows it to the owner. The selected option may carry
  several approved sums: the file is accepted when its exact full sum is one
  of them.
* Legacy decisions (created before the cutoff, closed set): their signed scope
  (question, selected option, answer) may cite one or several distinct full
  64-hex SHA-256 sums. The file is accepted when its full sum (or the carrier
  lot's frozen sum for a proven renumbering) is one of them, with the report
  warning `décision héritée, liaison textuelle` (naming the multiple scope
  when there is more than one); when no signed sum matches the file it is
  refused naming the file sum(s) and the signed sum(s); no sum is accepted
  with the report warning `décision héritée sans somme, liaison non vérifiée`
  (2.43.27 behaviour for this closed set). No negation heuristic is applied;
  proof metadata and rejected options are excluded. A partial or prefix sum
  never counts.

For a new decision, a missing or invalid approved field, a sum absent from
the selected option's list, or an approved sum in a rejected option is refused
naming the sums. For a proven renumbering, the carrier lot's frozen file sum
(old number) is accepted as well as the renumbered file's current sum.

The frozen entry itself is the declaration reviewed with the migration's lot.
No extra note is required. The restore path must be a regular nonempty file in
the same frozen tree, with a name ending in `_restore.sql`. This checks its
presence; migration review and rollback tests establish its correctness.

For verdict carry (separate from the renumbered gate binding above), adding or
changing only the owner decision reference fields (`decision`,
`approval_option`) of an existing entry without changing its SQL path,
`checksum`, `lot`, `restore`, trigger fields or the rest of the file is a
mechanical adaptation (#10702): acquired favorable reviews are carried without
re-review, and the gate re-verifies the signed owner decision on the frozen
entry before application. Changing `lot`, `restore`,
`rejects_previous_writes` or `previous_writes_justification` is not carried: the
gate trusts the reviewed restore presence and trigger declaration, so such a
change requires review. Any SQL or checksum change requires review.

Every file creating a trigger (including constraint and replacement triggers)
must also declare `rejects_previous_writes` as a JSON boolean and
`previous_writes_justification` as a nonempty short explanation. Missing or
invalid fields refuse application. For example:

```json
{
  "checksum": "<SHA256 of the SQL bytes>",
  "lot": 1234,
  "rejects_previous_writes": false,
  "previous_writes_justification": "The reviewed function only records writes",
  "restore": "rollback/001_restore.sql"
}
```

With `false`, the file remains a relaxation requiring its frozen restore
(unless another statement requires owner agreement). The reviewer must check
the called function's body against the assertion, for BEFORE and AFTER triggers.
The classifier does not infer that body's behavior. With `true`, the same
signed owner agreement as a destructive migration is required, using `decision`
and `approval_option` attached to the carrier lot; a restore alone is insufficient.

For a destructive or doubtful migration, the entry contains `checksum`, `lot`, `decision`
(the integer decision ID), and `approval_option` (the key of the owner's
agreement option). The command reads the ordinary ameesh decision proof
channel only when it encounters a destructive or doubtful file. The decision must be
answered on that carrier lot and project, with the specified agreement option.
Since #10967 the decision may instead be answered on another lot of the same
project, but only when the owner signature is verified and the selected option
carries the file's exact full SHA-256 (or, for a proven renumbering, the
carrier lot's frozen sum) in an explicit structured approved-checksum field; a
legacy free-text-only decision, a missing or invalid approved field, a
different sum or another project is refused, and the refusal names both lots
and both sums. The same-lot rules below are unchanged.
The existing `verify_proof` and `require_current` checks re-verify the owner
signature and reject superseded authority. The owner answer needs no special
text format, but (#10946, #10961) the signed decision must prove the file's
full 64-hex SHA-256. New decisions (created from 2026-12-21T00:30:00Z, signed
request timestamp) require an explicit structured approved-checksum field
(`approved_sha256`, `approved_checksums`, `authorized_...`) carried
exclusively by the selected option -- never by the request as a whole nor by
the answer. `ameesh decide ask --approved-sha256 <SHA256>` attaches it to the
affirmative option (default `--recommend`, or `--approved-option KEY`) and
shows it to the owner, so selecting a refusal option approves nothing. The
selected option may carry several approved sums: the gate accepts the file
when its full SHA-256 is one of them. Legacy decisions (created before the
cutoff): their signed scope (question, selected option, answer) may cite
several full SHA-256 sums; the gate accepts the file when its sum — or the
carrier lot's frozen sum for a proven renumbering — is one of them and warns
`décision héritée, liaison textuelle`, naming the multiple scope when there is
more than one; when no signed sum matches, the decision is refused naming the
file and signed sums; no sum is accepted with the warning
`décision héritée sans somme, liaison non vérifiée`. A partial or prefix sum
never counts. The gate refuses when no valid approved field is present,
refuses an invalid approved field, and names the file sum(s) and the signed
sum(s) on a mismatch. The reviewed policy entry binds the file digest to this
decision, and
when the train renumbered the migration (#10710, see above) the gate also
proves the SQL bytes and declaration match the carrier lot's frozen ones.

Before a release tag, the cutoff runs the same blocking guard on the frozen
candidate tree (`staging_migrations.check_inventory`, the function the
applicator uses) over the migrations pending on staging for that candidate.
Declarations, checksums, restores, trigger fields and signed owner decisions
with `approved_sha256` are checked exactly as at application; a decision still
waiting for signature counts as a refusal. A refusal leaves no tag, no staging
handoff, names each refused migration and what is missing, and returns the
cutoff to the pilot. For the generic semver cutoff the inventory is the
release's migration delta. For Nexlink without `staging_handoff`, the cutoff
reads the live staging ledger: the inventory is every candidate migration
not yet applied on staging, so a migration already in `main` and absent
from staging is included. For Nexlink with `staging_handoff`, the release
host reads no staging credential. The cutoff opens a durable preflight lot per
cutoff and asks the staging agent for a complete inventory proof. The agent
reads both staging ledgers (`public.schema_migrations` on hub and content,
read-only) and records `ameesh release inventory --project … --version … --sha …`
as a signed structured event on that lot, bound to the project, both explicit
target identifiers, the frozen candidate SHA, the cutoff and the request event,
with a canonical digest over the complete rows. The cutoff verifies the
authorized author, both targets explicitly complete with their exact project
refs, the rows and digest, and the candidate/cutoff/request binding; it computes
the candidate migrations absent from that snapshot and runs the blocking guard
on them before the tag. An absent, stale (more than one hour after its read),
unreadable, incomplete or superseded proof refuses without tag; no migration may
change on staging between the proof read and the tag, and each cutoff uses its
own snapshot — an earlier delta attestation is never an initial proof. The
staging attestation and retag checks use the same proven pending inventory, so
an attestation omitting a pending migration is refused. The live staging ledger
remains the applicator's own inventory; the pre-tag guard uses the candidate's
complete snapshot, and any staging change after that snapshot is outside it.

Project application is separate: Nexlink's applicator integration is #7374.
ameesh's staging sequence is integrated (#7368): before its migrations step,
and again in the read-only preflight, it computes the migrations actually
pending on the target database with `ameesh.staging_migrations_preflight`
(read-only `schema_migrations` query, migrations directory of the frozen
snapshot), then runs the gate on exactly those repository paths and stops
the sequence on a refusal, before any SQL write and any executor restart. The
repository now carries an empty `.ameesh/staging-migrations.json`; a project
declaration is added to that file with the migration's lot. A project's gate is
active only once its applicator integration is delivered. Manually executed
SQL outside the applicator is outside this control.

A new `ADD COLUMN ... NOT NULL` is additive only for a recognized built-in
column type (optionally qualified by `pg_catalog`) with a constant default:
a quoted literal, boolean, number or empty array (optionally with a built-in type cast from the recognized list).
An inline `CHECK` on the new column keeps that shortcut when the check provably
accepts the default (the value N-1 writers produce by omitting the column):
only the added column, literals, comparisons, `IS [NOT] NULL`, `IN` and the
boolean operators are evaluated. Any other column, function, cast or operator,
and any check that rejects the default, keeps the add destructive (#7531).
Absent defaults, NULL, function calls and computed expressions retain the
destructive classification. Custom types and domains also remain destructive:
a domain CHECK can reject the default on an N-1 insert even if adding the
column to an empty table succeeds. This lets N-1 writers omit the new column: 0576
(`profiles text[] not null default '{}'`) is additive.

A nullable `ADD COLUMN` is additive because old writers simply omit the
column: a PostgreSQL built-in scalar type without a default, or a constant
default with an inline `CHECK` that accepts the value N-1 writers produce
(NULL or that default). A domain type is not proven: it may be `NOT NULL` or
carry its own default, so an omitted column is not necessarily NULL and an
N-1 insert can fail (#7655).
A single `ALTER TABLE` may carry several additions: 0565/0568 add several
nullable columns in one statement (#7655), and every action is judged on its
own. A single unsafe action (`DROP COLUMN`, an unmarked constraint, a
mandatory column without a proven constant default) keeps the whole statement
in its old class.

Enabling row level security on a table created by the same migration is
additive only when that table is proven new by a bare `CREATE TABLE` (never
inside a conditional `DO` block). A replayable `CREATE TABLE IF NOT EXISTS` is
not proof: the table may pre-exist, so RLS on it keeps its old doubtful class,
as does RLS on any other table (#10907). Likewise a same-name `DROP CONSTRAINT
IF EXISTS` / `ADD CONSTRAINT ... CHECK` pair without the L151 `constraint not
tightened` marker keeps its previous class: the pre-existing constraint may
have had a different, weaker definition, and the re-add may tighten it
(#10907 blocking review).

The L151 review markers are honored as the frozen migration's declaration,
with a narrower scope than `migrations.non_additive`:

* `-- ameesh: constraint not tightened` makes an `ADD CONSTRAINT ... CHECK
  (...)` additive and a `DROP CONSTRAINT [IF EXISTS] <name>` additive only when
  the migration re-adds the same constraint name. `UNIQUE`, `PRIMARY KEY` and
  `FOREIGN KEY` additions keep their destructive class, and a dropped
  constraint that is not re-added remains a relaxation. 0570/0578/0579 replace
  a widened CHECK and 0565 adds its CHECKs on new columns, all without an
  owner decision (#7655).
* `-- ameesh: trigger compatible with previous code` makes the trigger
  creation additive, including the `DROP TRIGGER IF EXISTS <name> ON <table>`
  that recreates the same trigger name on the same table. A trigger on a table
  created by the same migration is additive without the marker (0572). An
  unmarked trigger on an existing table remains a relaxation requiring its
  declaration and frozen restore (`rejects_previous_writes`, see above).

A `CREATE OR REPLACE FUNCTION` or `PROCEDURE` is additive only when the frozen
tree proves its name absent from every migration of a lower version in the
same migration directory: under `OR REPLACE`, a new name creates a new object
rather than replacing one, but `OR REPLACE` alone never proves newness. The
proof is read from Git at the frozen SHA, never from the worktree; a mention
in an earlier migration, even in a comment, keeps the routine a relaxation.
The migration directory and number width come from the checked path itself, so
a project storing three-digit files in `supabase/migrations` gets the same
proof as ameesh's four-digit `src/ameesh/migrations` (#10921). Only simple
names in `public` are proven: unqualified names and `public.f` are searched by
their bare name, while quoted names and every other schema (`storage.*`,
`auth.*`, `extensions.*`, ...) are never proven absent — platform routines do
not appear in migrations. 0567 and 0575 thus pass without a declaration
(#7655); 0583/0584 replace the function created by 0567 and remain declared
relaxations.

A `REVOKE ALL ON FUNCTION ... FROM ...` is additive only for a public routine
whose privilege state is proven to remove nothing that earlier code could
use: either the routine was created new earlier in the same migration (a bare
`CREATE FUNCTION`, or `CREATE OR REPLACE` proven new by the frozen tree), or
earlier frozen migrations of the same directory created that exact routine
name and signature and already revoked all privileges from every named role,
with no later grant of them. The history proof reads earlier migrations that
name the routine and those with broad privilege changes
(`GRANT`/`REVOKE ... ON ALL FUNCTIONS IN SCHEMA public`, `DROP SCHEMA`); a
grant to `PUBLIC` restores access to every role. A `DROP` on the bare routine
name, a quoted routine identifier, an `ALTER ... RENAME`, any other
unrecognised statement naming the routine, a conditional `DO` block or
dynamic SQL cancels the proof. `CREATE OR REPLACE` on an existing routine
does not make its revoke additive; the initial privilege state must be proven
from earlier migrations (#10921). Thus 857 creates its
`public.google_directory_*` routines and revokes them additively, while 858
replaces one of them and repeats the same revoke, proven a no-op from 857, so
only its routine replacement and trigger remain a relaxation.

The complete 799 fixture remains doubtful because its outer DO contains an
unsupported RAISE EXCEPTION; classifying its new trigger as relaxation does
not authorize other statements.
