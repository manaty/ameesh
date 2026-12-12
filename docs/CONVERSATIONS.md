# Conversation log (L78)

An agent has one shared conversation across its sessions. The detail is
stored in `conversation_log` (migration 0368), with the agent, session,
turn, per-agent sequence, kind, qualified author, text and timestamp.
This does not grant an author's messages any approval authority; L77
verifies human identity and input priority separately.

The kinds are `human_message` (message humain), `input` (entrée: mail,
event or instruction), `text` (texte), `tool` (outil), `turn_end`
(fin de tour) and `state` (état: sleep, wake-up, restart or rotation).
Text is capped at 20,000 characters per entry, with `truncated` set when
clipped. Metadata allows only tool name, status, cost, duration, token
counts and dropped-event count. Tool arguments, results, raw protocol
objects and reasoning are excluded. ACP tool titles are excluded too; only
a bounded identifier or a known ACP tool kind is retained. An adapter's
arbitrary `display` is never stored: text is extracted from explicitly typed
assistant-message/chunk/final fields. Plain `TextStream` output stays in the
ordinary disk trace, without being copied into shared conversation detail.

`conversation_heads` serializes writers for an agent through commit.
Sequences therefore follow commit order; a subscriber cannot skip a
late commit with an earlier cursor. A stable `event_id` deduplicates
replayed inputs or final answers while the entry is retained.

The `ameesh_chat` notification contains only `agent` and `seq`; it is
published at commit, never with message text. Consumers re-read using
`conversation.history(db, agent, after=last_seq, limit=100)`. The
`ameesh-conversation/1` result gives ascending `entries`, `last_seq`,
`oldest_seq`, `next_seq`, `more` and `gap`. `gap` explicitly reports a
missing sequences before or within the returned page, and a missing tail
when `more` is false. This includes holes behind a pending R12 entry that
survives detail retention. Continue pagination with `next_seq` while `more`
is true. Limits are 1–500 entries.
LISTEN consumers use `storage.of(db).wakeups.subscribe(['ameesh_chat'])`;
clients without LISTEN poll the same history API. Notifications are hints,
so every reconnect must read from its last cursor even without a signal.

`progress --json` includes `agents[].conversation`: the latest 20 entries
in ascending order, their schema and the durable `last_seq`. Agent cards
follow the existing project filter. The raw R12 outbox is never exported.
The base supervisor role reads only conversation state; text and metadata
require the explicit supervisor content role.

## Producer API

L77 can record a verified input using the synchronous API:

```python
from ameesh.conversation import Log

log = Log(db, cfg, agent=agent, project=project, lot=lot)
log.append('human_message', text, author='human:alice',
           event_id=input_id, session=session, turn=turn)
log.drain_threads()
```

Identity verification is the caller's responsibility. Ordinary `input`
entries can use the mail/event identifier as `event_id`; they do not
duplicate mail already recorded in the readable thread.

`project` names the readable R12 thread and is never defaulted. Resolve it
with `fil.conversation_project`: the project of the lot the entry belongs to,
else the project declared by the agent's card (`team`, else `chantier`). An
avatar — or any agent whose card declares no project — has a private
conversation: its entries keep `conversation_log.project` NULL and queue no
R12 copy; a lot-tied entry is still published in that lot's thread (#7668).

L76 attaches a nonblocking sink to L75's reader callback:

```python
from ameesh.conversation import Recorder

recorder = Recorder(cfg, agent=agent, turn=turn.id, session=session,
                    project=project, lot=lot, reader=adapter.reader)
driver = resident.driver_for(adapter, cwd=cwd, on_event=recorder.on_event)
# After the logical turn completes (including its steered inputs):
recorder.finish(final=result.final, status=result.status, cost=result.cost,
                usage=result.usage, duration_s=result.duration_s)
recorder.close()
```

The sink validates the configured reader object against the built-in Claude,
Codex, DeepSeek and ACP readers, then accepts only that reader's protocol.
`TextStream`, missing readers and unknown readers cannot supply assistant
text or tool events, even if stdout contains JSON shaped like agent events.
The runner's final answer uses the same validated source.

Earlier conversation producers had no reliable provenance. Their unmarked
rows remain stored but are quarantined from history, progress, replay content
and pending thread delivery. New storage writes carry a private policy marker;
it is not accepted from caller metadata and is omitted from exported metadata.
Quarantine preserves sequence heads, so history reports gaps and advances its
cursor over hidden rows. Already delivered R12 thread files are outside this
read quarantine.

The writer owns a separate database connection; the callback only selects
bounded fields and queues them. Agent text is grouped into slices of
approximately 500 ms, also flushed before a tool or turn boundary. The
queue holds at most 256 events. Saturation drops live detail with a counted
`state` entry; it cannot block the harness reader. Inputs and final answers
wait up to five seconds for queue capacity at a turn boundary, and report
failure if not queued. `close()` waits up to ten seconds for the writer;
an unavailable writer reports an error without stopping the agent. The
ordinary runner also uses this sink for one-turn-per-event harnesses.
Its original `events.jsonl` trace remains available if the database fails.

An interactive `ameesh attach` has no Recorder (#7047, design 5322 §2.2).
`_attach_env` sets `AMEESH_ATTACH=1`, and the agent-mail hook
(`attach_journal`) records the human prompt (`UserPromptSubmit`) and the
final answer (`Stop`:
`last_assistant_message`, otherwise the assistant text after the last user
entry of the transcript, subagents excluded) as `human_message` and
`turn_end`, both with an R12 copy. Event ids are
`attach:<session>:<turn>:<seq>`: `<turn>` is the prompt's millisecond
timestamp (a lost local state never reuses an id), `<seq>` counts the turn's
entries (a `Stop` that delivers mail continues the turn). The hook writes
only under the attach's own live lease (`attach:…` owner): a driven turn,
even with an inherited `AMEESH_ATTACH`, keeps its Recorder alone. A database
failure is reported on stderr; the turn and mail delivery go on. Harnesses
without hooks (ACP) do not record attach exchanges.

The prompt's author (#10070) is, first, the human of a verified distant grant
(`AMEESH_ATTACH_HUMAN`). A local attach `attach:<user>@<host>` is written
`human:X` when the canon proves the station is X's: the lease host is this
host, every configured canon that declares the Host card resolves its
`responsible` (`canon.resolve_human`) to the same `human:X`, none is
untrusted, and `<user>@<host>` is one of X's `local_accounts`. Every
configured canon must load, with distinct ids: one canon that does not load
(or a duplicate id) could declare the host with another responsible, so no
owner is proven. A go typed there is then an accord of X (#7631,
`check_accord_entry` compares the author with the approver). Otherwise (no
owner, another user, canons that disagree, an unreadable or duplicate canon)
the author stays `human:<user>@<host>` and its go is refused. Entries written before #10070 are not rewritten: retype the go.

## Reading one's own journal — `ameesh conversation tail` (#10071)

The journal is private and has a bounded read for its owner: the agent that
wrote it, or the responsible human. The read is read-only: it never drains
the R12 outbox, never writes to a project thread, and never republishes the
conversation (#7668).

```sh
ameesh conversation tail <agent> [--kind human_message] [--go] [--grep TEXT] \
                         [--limit N] [--since 24h|2026-12-11] [--json]
```

* **Who**: an agent session reads only its own journal, and only through a
  name bound to that session (runner lease, or `ameesh mail bind`); an
  inherited `AGENT_MAIL_NAME` is not a binding and is refused. A human
  session reads only the journal of the agent whose `responsible` they are;
  another agent or another human is refused. There is no read across agents.
* **What**: the newest `--limit` entries (default 20, max 500) matching
  `--kind`, `--since` (duration or ISO date), `--go` (the message starts with
  the explicit go word) and `--grep` (case-insensitive substring), in
  ascending order. Each entry carries `seq`, `ts`, `kind`, `author` and a
  bounded text excerpt; `--json` also exposes `lot`, `project`, `truncated`,
  and `go`/`accord` when the entry can be cited. The scan is bounded by the
  page, `TAIL_SCAN` and the journal's retention; `more` says older entries
  were not read.
* **Authority**: finding a go proves nothing. The go remains a human
  `human_message`; `check_accord_entry` (#7631) verifies its author, date,
  closed grammar and gesture. To cite the go in a receipt:

  ```sh
  ameesh conversation tail avatar-smichea --kind human_message --go --json
  # -> seq 21871, accord "avatar-smichea#21871"
  ameesh action request act_… --approver human:smichea --accord avatar-smichea#21871
  ```

  Only a `seq` from the approver's own journal entry is accepted; the reading
  command grants no authority and changes no grammar.

## Readable thread and retention

Every human message and final answer of a project conversation has a durable
R12 outbox in its log entry (a private conversation queues none, #7668).
`Log.drain_threads()` locks pending entries, publishes them with
`fil.record`, then acknowledges successful posts. Failure keeps the entry
pending for the next drain (including at recorder startup). A crash after
posting but before acknowledging may create a duplicate; its metadata
contains the same agent/sequence/turn for auditing. The full thread copy
is bounded at 100,000 characters; truncation is explicit.

Detail defaults to 90 days (0033 §9). `Log.prune(days=90)` removes older
entries, retaining the sequence head and any undelivered R12 copy younger
than thread retention. Recorder startup prunes its agent's detail, then
drains pending copies. A deployment can call the same API periodically for
dormant agents or choose a longer canon retention.

### Thread expiry (L361)

Shared threads keep **one year** of entries by default (0033 §9):
`thread_retention_days` in the host configuration, or
`AMEESH_THREAD_RETENTION_DAYS`; `0` keeps them forever.

* **Who**: the runner's housekeeping pass (`AMEESH_HOUSEKEEPING_INTERVAL`)
  expires this host's thread files at most once a day and logs each thread
  it shortens. `ameesh fil expire [--days N] [--dry-run]` does the same by
  hand.
* **What**: the oldest run of entries dated before the cut-off. The scan
  stops at the first newer entry, the first entry without a readable date,
  and the first text that is not a complete ameesh entry (a heading it does
  not recognise, a hand-written note): text that cannot be dated is never
  removed, nor anything after it. The file stays in append order; an R12
  copy delivered late with an old date leaves with its neighbours.
  Everything after the cut is kept byte for byte, including a torn last
  entry. A thread whose header holds such text does not expire at all;
  `fil expire` and the runner's log say so.
* **How**: under the thread's exclusive lock, the kept part is written to a
  new file in the same directory, under an unpredictable name created
  exclusively (never through a link; leftovers of an interrupted expiry are
  only unlinked), synced, then renamed over the thread: a crash leaves the
  old file or the new one. A writer or reader that locked the replaced file
  notices it no longer carries the thread's name and reopens: no append is
  lost.
* **Ids**: entry ids (`<project>/<lot>#<offset>`) are logical offsets and do
  not change. The header holds the shift between logical and physical
  offsets, so `fil tail` cursors, `thread_index.last_entry_id`, mailbox
  traces and `conversation_log.thread_entry` keep pointing at the same
  entry. A cursor on an expired entry reads from the oldest kept one.
* **Audit**: the header says, in plain text and in an `ameesh` comment,
  the cut-off date, the date of the last expiry and how many entries have
  been removed in total.
* **Index**: expiry takes the thread's `thread_index` row lock before the
  file lock, the order the R12 drain already uses, and indexing takes the
  same row lock. The index then holds the number of entries kept and the
  most recent one; an emptied thread quotes no entry. An entry expired
  between its write and its indexing is neither counted nor quoted. The
  recount records, in the same transaction, the thread's logical end
  (`thread_index.counted_until`, migration 0395): an entry before it is
  already counted and indexing it later does not count it twice. The file is
  not proof of a recount: after an expiry without a database (`fil expire`
  without one), or whose recount did not commit (failure, crash after the
  rename), the index is behind the file's last expiry, and the next indexing
  or expiry of that thread first recounts it from the file as it is.
  Between two entries with the same timestamp, the later one is the most
  recent.
* **Mediated executor host** (L109): no transaction or lock holds from one
  remote request to the next, so `threads.lock` and `threads.expired` stay
  out of the executor contract. Expiry there goes through a single
  server-side operation, `threads.recount` (L361b): the host rewrites its
  thread file under the file's own lock, then the op locks the index row,
  takes the census the host computed from the rewritten file (`kept`, the
  most recent entry, the file's logical `end`) and writes it in the same
  transaction. A census older than the row's `counted_until` is not applied;
  at equal `end` it is applied only if it does not lengthen the line
  (`kept <= entries`): at a constant logical end an expiry only shortens the
  thread, so a longer census was read before it and is stale. An index left
  behind by a lost recount (failure, crash after the rename) is repaired by
  the next expiry from the file as it is. Without a connection there is no
  index, so nothing expires:
  `fil expire` answers with an error and changes nothing, and `--dry-run`
  lists the entries past retention and succeeds. The runner, which has no
  local housekeeping there, expires through its executor connection (or
  opens one) and, when the index is missing, says so at most once a day (a
  day of the monotonic clock; an error of the notice is logged, the next one
  still comes). Indexing an entry there is the same absolute census (L361c):
  the host computes the file's census after writing the entry, and
  `threads.recount` writes it — an entry indexed while an expiry census is in
  flight is therefore neither counted twice nor erased by a shorter census
  that lands after it. The mailbox trace (`agent_mailbox.meta`) stays a
  separate, membership-checked `threads.index` write, with `count` false:
  the trace marks the box without counting or quoting — it never writes
  `entries` or `last_*`, so an entry expired meanwhile cannot come back
  through it.
* **R12 outbox**: an undelivered copy older than thread retention is
  deleted by `Log.prune` (its thread entry would expire on arrival);
  younger ones still wait for delivery, past detail retention.

L79 supplies the terminal client and L83 the web input.
