# CLI reference

This reference is written from the real `--help` output of ameesh, compared
with release **2.29** (the commands added from 2.1 to 2.29 are marked with
their version). The built-in help follows the English drive (L148, L156); a
few recently added subcommands still carry French labels, and the French
spellings of the renamed commands and options remain hidden aliases
([Switch from a v0 setup](../guides/switch-from-v0.md)).
Run `ameesh <command> --help` for the authoritative text.

Five entry points are installed by the package:

| Command | What it is |
|---|---|
| `ameesh` | the mesh command and its subcommands |
| `agent-mail` | alias of `ameesh mail` (the harness hooks call it) |
| `agent-runner` | alias of `ameesh run` |
| `ameesh-approve` | the human approval service, run under its own Unix user |
| `ameesh-it-proof` | one-shot IT execution proof producer, isolated and never an agent credential |

From a clone, `bin/ameesh`, `bin/agent-mail`, `bin/agent-runner` and
`bin/ameesh-approve` do the same with `PYTHONPATH=src`, or use
`PYTHONPATH=src python3 -m ameesh …`. `ameesh-it-proof` has no launcher in
`bin/`: it is installed only as the console script of the isolated proof
service.

**Closed output.** When the reader closes `ameesh`'s standard output (for
example `ameesh alerts --json | head`), the command stops quietly, without a
traceback, with exit code **141** (128 + `SIGPIPE`, as the shell reports it).
A broken pipe anywhere else (a harness, a socket) is still an error.

**Version.** `ameesh --version` (or `ameesh version`) prints the installed
package version, read with `importlib.metadata` (from a clone without
installation: the `pyproject.toml` next to `src/`). `ameesh doctor` prints it
on its first line.

## Mailbox: `ameesh mail` / `agent-mail`

```
agent-mail send <dest|all> <text…|-> [--from NAME] [--lot ID|REF]
                [--new-lot "title" [--estimate 2h] [--app PROJECT]]
                [--kind request|reply|notify|event] [--urgent] [--ack] [--cc NAME[,NAME…]]
                [--attribution JSON] [--sign --key FILE] [--expires 24h] [--queue]
                # a body of `-` is read on standard input: send <dest> - <<'EOF' … EOF
                # (quoted delimiter: nothing is expanded, no shell command runs)
agent-mail forward <OLD> <NEW> [--dry-run] [--json]   # redeliver a dead mailbox
agent-mail list                       # agents, host, lease, unread
agent-mail inbox [NAME]               # unread messages of NAME, without marking them read
agent-mail wait [--agent NAME] [--timeout S] [--poll S] [--delay S] [--since ID]
                                      # read-only watch (attach wake hook, #7863): exit 2 on a
                                      # non-passive arrival, 0 at the timeout; never marks read
agent-mail whoami [--session ID --harness H]   # bound identity and its source (runner, explicit,
                                               # session); --cwd = diagnostic
agent-mail bind <NAME> --session ID --harness claude|codex|deepseek [--pid N] [--force]
agent-mail bind --import FILE         # import bindings from a local bridge file
agent-mail unbind --session ID --harness H
agent-mail bindings [--all] [--json]  # active session bindings (--all: revoked ones too)
agent-mail alias <NAME> <DIR> [PROJECT]
agent-mail status "<current work>"    # status text (registry + terminal title); the status stays the runner's
agent-mail hook <claude|codex|deepseek>   # hook: reads JSON on stdin, delivers unread mail
agent-mail statusline                 # Claude Code status line
agent-mail migrate                    # versioned migrations
agent-mail doctor [--notify-test | --probe]
```

**Body from standard input (#3504).** `send <dest> -` reads the message body
on standard input; use it with a quoted here-document whenever the body cites
a command, so the sender's shell runs nothing:

```sh
agent-mail send <dest> - --lot <id> <<'EOF'
The command `ameesh work close 12 --abandoned` stays text here.
EOF
```

The body arrives verbatim (surrounding whitespace trimmed, like an argument
body); an empty or non-UTF-8 input is refused before any delivery. The `-`
alone after the recipient means stdin; a `-` mixed with argument text is
refused. An argument body containing the confirmation of an ameesh command
(`delivered to …`, `milestone … added to lot #…`, `decision #…`,
`work item #… closed:`, `lot #… → merged (commit …)`) gets a warning on
standard error: it probably came from command substitution.

**Caller attribution (#6005).** A caller that starts role turns outside any
ameesh lot (an Contoso run, for instance) can attach a small attribution to the
message that opens the turn:

```sh
agent-mail send builder - --attribution \
  '{"source":"contoso","environment":"staging","run_type":"builder","run_id":"r-42","repo":"contoso/contoso-agent","issue_number":1679,"run_kind":"fix"}' <<'EOF'
Build the fix for the reported issue.
EOF
```

The JSON object is bounded (1 KiB serialized) and its keys are allow-listed:
`source`, `environment`, `run_type`, `run_id`, `repo`, `issue_number`,
`pr_number`, `run_kind`. Text values are at most 128 characters,
`issue_number`/`pr_number` are positive integers; an unknown key, a control
character or an oversized value is refused at send time. The turn that serves
the message records it on its `turn_costs` row beside `work_item_id` (turns
inside a lot keep the lot as the authority); several different attributions
on one turn leave it unattributed rather than guessing. It is **data only**:
never admission, budgets or authorization. `ameesh cost turns` shows it and
`ameesh cost attribution` groups spend by it.

The session identity is `$AGENT_MAIL_NAME` (set by the runner). If
`$AMEESH_RUNNER_ID` and `$AMEESH_LEASE_EPOCH` are also set, the lease must be
alive and held by that runner. The working directory never gives an identity.
Hooks never fail the agent: any error exits 0 silently. A hook fired inside a
subagent (its input carries `agent_id`: a Claude Code subagent or in-process
teammate, a Codex subagent) delivers nothing, marks nothing and writes nothing:
the agent's mail waits for the main session's next hook. A message from an agent
never carries the owner's authority; the sender is shown.

**Session bindings** (v1.4.0). A session started by a human (an *external*
session) has an identity only if it is **bound**: `bind` links the harness's
own session id to an agent on this host, and the hook finds it by the session
id the harness passes. With `--pid`, the bound PID must be an ancestor of the
hook (recommended: without it, anyone who knows the session id on this host
receives the agent's mail). Without `AGENT_MAIL_NAME` and without a binding,
the hook **delivers nothing and writes nothing**. An agent in `execute` mode
(run by a runner) is refused unless `--force`, since an external session would
steal its mail; an agent holding a live lease never binds. `unbind` revokes the
binding of one session.

`send all` reaches only the sender's **team** (or project); a sender with
neither keeps the global broadcast, and stopped agents are left out (`--queue`
includes them).

**Undeliverable mail** (2026-10-11). With the database, `send` deposits
nothing (exit code 2) when the recipient is not in the registry — no agent is
created, and close names are suggested (edit distance, prefix, and for a role
name such as `orchestrator` the orchestrators of the sender's team) —, when the
recipient is **stopped** (unless `--queue`; the message says since when, why,
who is responsible and which agent took over its work, when known), or when
the sender identity is a stopped agent (the session's bound identity,
`whoami`, is shown). A send never writes the recipient into the registry.
Mail left more than 15 minutes in a stopped or unknown mailbox raises the
`mail_undeliverable` alert. `forward` redelivers the pending mail of a stopped
(or unknown) agent to a live one, keeping the original sender and date; the
original is no longer pending.

`--kind event` wakes the agent like a message, coalesced (see
`AMEESH_EVENT_COALESCE`); `--urgent` pierces the coalescing and, from an
authorised sender, interrupts the current turn.

**Batched mail** (L125). An idle agent is woken only when the batching window
(`AMEESH_MAIL_BATCH`, default 90 s, per agent `ameesh set <agent>
mail_batch=…`) has elapsed since its oldest waiting message; that one turn
carries everything that arrived meanwhile. A message sent with `--urgent`, or
by a human, wakes it at once. Passive mail never opens a turn by itself and is
read on the next turn: an acknowledgement (`--ack`, or a very short message
that is only a thank-you or a receipt), a copy (`--cc NAME`: the person in copy
gets an `event`, without being woken) and a `send all` announcement without
`--urgent`. `send B,C` is refused: use `--cc C`.

## Runner: `ameesh run` / `agent-runner`

```
agent-runner [--host H] [--runner-id ID] [--agents a,b] [--once [--wait S]]
             [--dry-run] [--max-turns N] [--lease-ttl S] [--poll S]
             [--idle-nudge S] [--migrate]
             [--take-idle S] [--take-max-per-hour N]
             [--take-lot-idle S] [--take-lot-max-per-hour N] [--take-interval S]
             [--balance-hours H] [--balance-min USD] [--balance-window S]
agent-runner register <name> <claude|codex|deepseek> [--cwd DIR] [--prompt TEXT]
             [--session ID] [--chantier C] [--model M] [--budget USD]
agent-runner stop <name>
```

| Option | Meaning |
|---|---|
| `--host` | host whose agents this runner claims |
| `--runner-id` | lease identifier (default `host:pid`) |
| `--agents` | comma-separated list of agents |
| `--once` | a single pass (exit 0 if a turn happened, 3 otherwise) |
| `--wait` | with `--once`: wait for work up to N seconds |
| `--dry-run` | print the commands without running them |
| `--max-turns` | stop after N turns |
| `--lease-ttl` | lease duration in seconds (default 300) |
| `--poll` | fallback poll interval in seconds (default 5) |
| `--idle-nudge` | nudge after N seconds of inactivity (default 1200) |
| `--migrate` | apply migrations before starting |
| `--take-idle` | take a backlog item for an idle agent after S seconds (default 1800; 0 turns it off) |
| `--take-max-per-hour` | backlog takes per rolling hour, for the whole mesh (default 2) |
| `--take-lot-idle` | take the best unassigned lot of an idle agent's team after S seconds (default 900; 0 turns it off) |
| `--take-lot-max-per-hour` | team lots taken per rolling hour, for the whole mesh (default 6) |
| `--take-interval` | seconds between two takes by this runner (default 60; 0 turns the runner's take off) |
| `--balance-hours`, `--balance-min`, `--balance-window` | thresholds of the `balance_low` alert (runway in hours, USD floor, averaging window), the same as `ameesh alerts`; a pay-per-token agent never takes under that alert |

Since #804 the runner triggers the take itself, for the agents it serves, on
the host where they run: the same `backlog.auto_take` and the same safeguards
as `ameesh notify` (idle, budget, hosts on hold, `balance_low`, hourly caps
counted in the database), with the same `AMEESH_TAKE_*` settings. The remaining
place is re-read before each take, so simultaneous passes no longer consume
the same place. Distribution no longer depends on a central notifier;
`ameesh notify` keeps its own take where it runs.

`register` registers an agent in the registry; `stop` marks it stopped (no new
lease; the current turn finishes).

### `ameesh attach`

```
ameesh attach <agent> [--wait] [--ttl S]
```

Interactive session on the agent's lease, same session. `--wait` waits for the
end of a running turn; `--ttl` sets the lease duration. While the session is
idle, a new non-passive message is announced by the host's desktop
notification (sender, number, one subject line; nothing is marked read), and
when the session ends the executor's mail turn serves the remaining unread
messages immediately, without waiting for the batching window (#7861).

## Refusal proof: `ameesh refusal emit`

```
ameesh refusal emit --reason "…" [--file FILE]
```

A harness that refuses a turn **before any provider request** (no credential,
a quota already exhausted, a policy stop) can say so positively, so that the
runner releases the turn's budget reservation instead of keeping it (`kept`)
as an uncertain outcome. For every turn the runner prepares a private skeleton
— schema `ameesh-refusal/1`, harness, a fresh per-turn token, the turn id — in
the agent's state directory (mode 0600) and exports its path as
`AMEESH_REFUSAL_FILE`. Before issuing any provider request, the harness — or
the wrapper that drives it — runs `ameesh refusal emit --reason "…"`: the
command validates the skeleton, rewrites that same file atomically with the
reason, and exits 0. It opens no database and makes no provider call.

The harness then exits with the reserved code declared by its descriptor (`86`
in the shipped ones). The runner releases the reservation only when the proof
is valid **and** the process exited on its own with exactly that code, wrote
no stream line and no usage, and was not interrupted; anything else stays
`kept`. Qualification is narrow: only `claude`, `codex` and `deepseek`, each
with its own stream format (`claude-stream-json`, `codex-json`, `dsh-json`),
are honoured. A host-configured `stream = "text"` command, or a descriptor
without a `refusal` block, never qualifies and its marker is ignored. The
reason is one printable line of at most 500 characters; a missing
`AMEESH_REFUSAL_FILE`, an invalid or symlinked skeleton, or an empty reason is
refused with exit 1 without writing. See
[Budgets and cost](../concepts/budgets.md#daily-envelope-per-billing-account)
for the reservation lifecycle.

## Observability

```
ameesh list [--json]                       # every agent (--json: schema ameesh-agent/1)
ameesh projects [--project P] [--all] [--json]  # projects in progress: who works on what (ameesh-projects/1)
ameesh show <agent> [--json]               # one agent
ameesh hosts [HOST] [--history N] [--json] # host resources: last reading, limits, short history
ameesh debit [--json] [--check] [--hours H] [--threshold DURÉE] [--ci-hours H] [--ci-slow DURÉE]
                                           # measured mesh debt (schema ameesh-debit/1)
ameesh events [--after ID] [--limit N] [--json] | prune [--days N] [--dry-run]
                                           # append-only event log (L85)
ameesh decisions [--all] [--for human:ID] [--json]  # what waits for a human
ameesh turn current [--local] [--expect-turn ID] [--json]  # the calling turn (ameesh-turn-context/1)
ameesh turn observe (--turn ID | --request ID) [--json]    # supervisor read (ameesh-turn-observation/1)
ameesh sandbox list [--agent A] [--state S] [--scope SCOPE] [--limit N] [--json]
                                           # read-only sandbox turns (ameesh-sandbox-turns/1)
ameesh sandbox show [--json] TURN          # one sandbox turn (ameesh-sandbox-turn/1)
ameesh progress [--json] [--html FILE | --serve [--port 8765]] [--project P] [--since SINCE]
                [--no-gantt] [--no-versions] [--stale-after S]
ameesh plan add|list|accept|done|cancel|propose|show   # roadmap and dated commitments (L96)
ameesh budget [show|set|unset] [--json]    # budget caps stored in the database (L70)
ameesh budget account BILLING_ACCOUNT [--json]  # daily envelope of one billing account, read-only (ameesh-account-budget/1; 2.17)
ameesh budget release|reconcile|tranche|cycle|prepaid …  # kept reservations, blocked markers, shared and prepaid envelopes
ameesh accounts list|use|auto|healthy|check  # provider accounts and failover (L30, L226)
ameesh accounts profiles                   # declared account profiles, redacted: never a key or a path
ameesh accounts login <harness> [account] [--approver human:ID] [--wait S]  # private OAuth login challenge, signed by a human
ameesh accounts exception …                # register a signed one-turn owner exception
ameesh reservations [--account A] [--agent A] [--state all|open|kept] [--limit N] [--json]
                                           # account reservations still counted (ameesh-reservations/1)
ameesh prices [--json]                     # price list in force, per model (ameesh-prices/1)
ameesh db status [--json]                  # primary, standbys, replay lag; exit 1 on a database cluster alert
ameesh heavy [--nice N] [--max-duration 90m] -- <command> | --status [--json]
ameesh harness list|show|check|versions    # harness descriptors and versions per host (L120)
ameesh serve [--port 8780] [--token-file F] [--human human:ID] | --openapi  # read API (L84)
ameesh module <name> …                     # installed project module commands
ameesh cost report [--json]                # agent, harness, model, spend, gauges
ameesh cost spent [agent] [seconds]        # spend (USD) over a sliding window
ameesh cost over [agent]                   # exit 0 if the plan's pace is exceeded
ameesh cost turns [--agent A] [--since SINCE] [--limit N] [--json]      # usage per turn
ameesh cost attribution [--since SINCE] [--until UNTIL] [--by K1,K2] [--agent A] [--json]
                                           # spend grouped by caller attribution (#6005)
ameesh cost gauges [--harness H] [--since SINCE] [--json]               # history of plan gauges
ameesh cost balance [--provider deepseek] [--record] [--since SINCE] [--json]
```

`ameesh progress --serve` (L304) serves the same page and its JSON at
`/api/progress.json` locally, read-only, with a Refresh button; `--html FILE`
writes a standalone static page instead. `--no-gantt` drops the roadmap
section, `--no-versions` skips the GitHub reads of the **versions** tab
(L160f): per project and product, the last published version and the next
release (its open lots, planned date, state and content — the release notes
of the release branch, otherwise the lots merged since the last tag), every
datum carrying its source and read time.

`ameesh budget show` lists the caps in force; `set --per-hour X [--per-day Y]
[--agent A]` writes one in the database (reloaded live, no restart), and
`unset` removes a database cap (a config-file cap stays). `ameesh accounts`
shows the declared accounts, the active one and the switches; `use` forces an
account, `auto` hands back to the automatic choice, `healthy` lifts an
`auth_blocked`, and `check` probes every credential of the host (L226a).
`ameesh heavy --max-duration 90m` caps the command's duration (default
`AMEESH_HEAVY_MAX_S`, then `heavy_max_seconds`, then 60 minutes; `0` = none):
a message then SIGTERM/SIGKILL and exit 124. A test suite a turn launches
outside `ameesh heavy` gets the same cap, recognised on its argv (#453).

`--since` takes a duration (`16h`, `2d`) or an ISO date. `cost balance
--record` reads the balance now (read-only, free).

`ameesh cost attribution` (read-only) groups the ledger's USD by caller
attribution over the period: `--by` picks the keys (default: every key except
`run_id`, i.e. `source`, `environment`, `run_type`, `run_kind`, `repo`,
`issue_number`, `pr_number`), `--until` bounds the end. The `unattributed` line
is always shown
— turns without attribution, inside or outside a lot — and the JSON form
carries the same groups, the remainder and the total. Voided rows and mediated
device declarations are excluded, as in `cost spent`.

`ameesh list` shows a **PROJECT** column (the agent's team, else its
chantier, the `--chantier` of `register` and `adopt`) and groups agents by project, a **LOTS** column (open lots assigned
to each agent) and prefixes the status of an external agent with `ext/`.
`ameesh projects` shows, per project, each agent's state (working, paused,
idle, stopped, with the reason), its current lot (the last open lot the agent
quoted in its own mail, else its session's lot, else its most recent open
assigned lot; never a merged or closed lot), unread mail, 24 h spend and
whether it runs on a plan or pays per token, plus the open lots nobody can
move forward; it flags projects with open work and no active agent. The same
view heads `ameesh progress` (text, HTML page, `projects` key in JSON). `ameesh hosts` shows,
per host, the last resource reading published by its runner (available memory,
swap used, 1-minute load, free disk of the working directory, turns in
progress), the effective limits and where each comes from, and the short
history (`--history`, default 10 readings); `--json` gives one object per host
(schema `ameesh-host/1`).

`ameesh debit` measures the debt the milestones hide: lots in `qa` or
`blocked` by age, reviews still owed, blocking verdicts untreated, holds and
armed wakes, idle agents with work due, turns and merges per hour, CI job
durations (canon of 24/10/2026). `--json` prints the full
`ameesh-debit/1` report; `--check` exits 2 when an agent wait exceeds
`--threshold` (default 2 h; human and external waits are excluded).

`ameesh events` reads the append-only event log, written by a trigger in the
same transaction as each change: lot transitions, turns, costs, thread
entries, decisions, receipts, alerts and pilot gestures. `--after ID` resumes
after a position (default: the last 20 events), `--limit` bounds the page (max
1000), `--json` prints an `ameesh-events/1` object; `prune --days N
[--dry-run]` applies the retention by hand, one year by default.

`ameesh turn current` reads the turn-context document the runner wrote for
the calling turn (`ameesh-turn-context/1`, `0600` in the agent's state
directory) and checks it against the environment — agent, lease owner and
epoch. Unless `--local` is given it then rechecks the live lease and the
accounting marker in the database. Without `--json` it prints `<agent>
<turn-id>`; `--json` prints the whole document. An authorization reused later
must carry `--expect-turn <captured turn id>`: another turn is refused
(`turn-mismatch`). Exit 3 means no turn, an unreadable, stale or mismatched
context, or an unavailable verification; nothing is written.

`ameesh turn observe` is the supervisor's read of one turn or one mail request:
the request and turn states, the agent, the lease, the accounting state and
`quiescent` — never a body, a payload or a secret. It serves the same document
as `GET /api/v1/turns/{turn}` and `GET /api/v1/requests/{request}`
(`ameesh-turn-observation/1`), is read-only, and exits 3 when the target is
unknown. Only `--json` is a contract; the text rendering may change.

`ameesh sandbox list` and `ameesh sandbox show` read the bounded
external-sandbox turns (#2202, #4972) without Kubernetes I/O: state, scope and
exact scope digest, profile/placement/canon references, job identity and phase,
deadlines, bounded usage counters, verdict, result hash, refusal and the
execution receipt, plus a separate tranche accounting block. `list` filters by
agent, state and exact scope digest, and `--limit` bounds the page (1–1000,
default 100); `show` takes one turn id. Both are read-only closed projections
(`ameesh-sandbox-turns/1`, `ameesh-sandbox-turn/1`) that never return a prompt,
a result payload, provider credentials or a supervisor handoff; an unknown turn
exits 3, and `--json` is the contract.

## GitHub: `ameesh github`

```
ameesh github read <path> [--ttl S]        # one REST GET through the host's shared cache (L848, L860)
ameesh github gestes [--since 24h] [--agent A] [--match S] [--json]  # gh commands journaled per turn
ameesh github identity <agent> [--json]    # the GitHub identity an agent resolves to
ameesh github usage [--hours N] [--local] [--json]  # API quota spent per host and hour (2.7)
```

`github usage` attributes the quota between hosts, and between the shared
client and the `gh` commands run directly in turns, against the lowest
remaining quota seen. `--hours` shows up to 24 closed hours; `--local` shows
the current hour of this host only, without the database.

`github read` is the watch scripts' entry point: it serves a GitHub REST path
(`/repos/owner/repo/…`) through the same disk cache as `ameesh notify`, with
`If-None-Match` revalidation (a 304 costs no quota) and a stop when the
resource's quota is exhausted; the path is normalised without its leading
slash. It prints the JSON body on one line. Exit codes: 0 a served read
(network, revalidation or cache), 1 a GitHub or transport error, 2 a usage
error, 3 quota exhausted with nothing cached for that path — wait for the reset
instead of looping. Reads only: writes (a merge, a run restart) still go
through `gh`, and the token is neither written nor journaled. `github gestes`
lists the `gh` commands run by agents per turn (who cancelled, merged or
labelled), and `github identity` shows the GitHub identity an agent resolves
to (#1645). See `docs/EXPLOITATION.md` and the GitHub-watch process
(`processus/demandes-github.md` in the canon).

## Operating agents

```
ameesh set <agent> key=value [key=value …]   # model=… effort=… tier=… session_policy=par-lot|taille|jamais
                                             # lot_wake=on|off context_max_tokens=15M|0
                                             # turn_max_seconds=30m|2h|0 turn_mail_max=20|0
                                             # turn_grace_seconds=20m|0 mail_batch=90s|2m|0
                                             # mode=execute|externe
                                             # (empty value = default; effect at the next turn)
ameesh agent observe <name> [--account-profile NAME] [--json]
                                             # read-only snapshot: admitted profile, placement, lease, bounds,
                                             # redacted budget (ameesh-agent-observation/1)
ameesh agent observe A B … | --agents A,B [--json]
                                             # several agents, at most 50, one error per unknown agent
                                             # (ameesh-agent-observations/1; 2.20)
ameesh agent review-hold <agent> --reason R [--clear] [--actor A] [--json]
                                             # hold new review designations and verdicts (#5087)
ameesh alerts [--json] [--follow] [--interval S] [--long-turn S] [--idle-mail S]
              [--dead-grace S] [--session-tokens N] [--stale-lot S]
              [--orphan-lot S] [--delegation-grace S] [--mail-undeliverable S]
              [--turn-churn N] [--short-turn S]
ameesh notify [--once] [--dry-run] [--json] [--interval S]
              [--hold-file PATH | --probe] [alert thresholds…]
ameesh notify --test human:ID [--json]
ameesh notify --hold-strict …                # opt-in strict maintenance hold (or AMEESH_NOTIFY_HOLD_STRICT; 2.11)
ameesh notify send --app APP --type KIND (--to human:ID | --route ROUTE) --text TEXT
              [--key KEY] [--severity normal|urgent] [--require-live] [--actor A] [--json]
                                             # one-shot application notice, nothing to resolve (2.5)
ameesh notify raise --app APP --type KIND --key KEY (--to human:ID | --route ROUTE) --text TEXT
              [--severity normal|urgent] [--update] [--require-live]
                                             # open an application alert; --update changes its text or severity (2.6)
ameesh notify resolve --app APP --type KIND --key KEY [--actor A] [--json]
ameesh notify list [--app APP] [--type KIND] [--all] [--limit N] [--cursor TOKEN] [--json]
                                             # application alerts, in bounded pages (2.11)
ameesh watch enable --agent A [--every 30m] | disable --agent A | show [--json]
ameesh restart <agent> --brief FILE|- [--wait S] [--json]
ameesh adopt <agent> --session ID --harness claude|codex|deepseek [--account ACCOUNT]
             [--cwd DIR] [--brief FILE|-] [--chantier C] [--force] [--json]
ameesh resume <agent> [--brief FILE|-] [--fresh] [--json]
ameesh interrupt <agent> <message…> [--from SENDER]
ameesh host drain HOST [--for 8h] | undrain HOST | status [HOST]   # durable host withdrawal (L232e)
ameesh handoff plan AGENT --repository R [--dry-run] | show OPERATION  # reserved host move (L232a)
ameesh role status [ROLE] [--json] | role canary [--json]  # elected roles, leases and epochs (L165)
ameesh role run <agent> [--min-left S] [--dry-run] [--json] -- <command…>
                                           # run a mechanical pass on the live lease holder only
ameesh role timers [--role R] [--install|--check|--remove] [--no-apply] [--no-sync] [--json]
ameesh service install|uninstall|status [--agent A]… [--no-runner] [--no-notify] [--dry-run] [--json]
```

| Option | Meaning |
|---|---|
| `alerts --json` | one JSON object per line (schema `ameesh-alert/1`) |
| `alerts --follow` | stream: new alerts and resolutions |
| `--long-turn` | threshold of a long turn, seconds (default 1800) |
| `--idle-mail` | unread mail of an idle agent for S seconds (default 300) |
| `--dead-grace` | lease expired for S seconds (default 30) |
| `--session-tokens` | tokens re-read per turn above which the session is too big (default 15 M) |
| `--stale-lot` | lot without activity for S seconds (default 21600 = 6 h) |
| `--orphan-lot` | `intake`/`build` lot without activity nor a turn of its assignee for S seconds (default 1800) |
| `--delegation-grace` | grace period after a delegation's deadline before `delegation_expired` is raised (default 300) |
| `--mail-undeliverable` | mail pending for S seconds in the mailbox of a stopped agent or of a name absent from the registry (default 900; 0 disables `mail_undeliverable`) |
| `--turn-churn`, `--short-turn` | `turn_churn`: at least N short turns in the last hour (default 12), a turn being short under S seconds (default 120; L125) |
| `set … lot_wake=` | wake a runner when an open lot of the agent becomes actionable (default on; per agent, local state of its host) |
| `set … context_max_tokens=`, `turn_max_seconds=`, `turn_mail_max=`, `turn_grace_seconds=`, `mail_batch=` | per-agent ceilings and batching window (see [Configuration](configuration.md#runner)) |
| `set … mode=` | `execute` (default: run by a runner under a lease) or `externe` (a human's session, mailbox only, never woken by ameesh) |
| `notify --once` | a single pass, then exit |
| `notify --dry-run` | print what would be sent; send nothing, write no state |
| `notify --host-canon-grace` | `host_canon_invalid`: a canon followed by a host's admitted agents is not `ok` for S seconds (default 1800; 0 disables; #9660) |
| `notify --host-canon-no-lease` | `host_gate_closed`: the host publishes fresh readings but none of its admitted agents held a lease for S seconds (default 86400; 0 disables) |
| `notify --host-canon-operator` | fleet operator (`human:<id>`) told in addition to the host's responsible human |
| `notify --take-idle` | auto-take from the improvement backlog: wakeable agent idle without a lot for S seconds (default 1800; 0 disables; L119) |
| `notify --take-max-per-hour` | auto-takes per sliding hour, whole mesh (default 2) |
| `notify --test` | a test message on each channel of that human (exit 0 if all pass, 1 otherwise, 2 without a channel) |
| `notify --hold-file` | maintenance hold file (else `AMEESH_NOTIFY_HOLD_FILE`): while it is set, no pass (local console included) touches the database, the long-running service stays alive and keeps its dedicated liveness proof fresh; `--once`/`--dry-run` never write it; `{"frozen": false}` lifts it (#9677) |
| `notify --probe` | read-only liveness proof of the long-running service: `running`, `held` or `dead`; exit 0 when alive, 1 when dead (#9677) |
| `restart --wait` | wait up to S seconds for the runner to apply the request |
| `adopt --account` | look for the session file under this declared account only |
| `adopt --force` | adopt even if a process still holds the session (warning in stderr and in the thread) |
| `resume --fresh` | forget the recorded session and open a fresh one on a deterministic resume brief |
| `interrupt --from` | sender (else the bound identity); must be an authorised sender |

`ameesh notify` takes the same threshold options as `ameesh alerts`. See
[Operate agents](../guides/operate-agents.md) for the schemas, the alert types,
`adopt`, `resume` and the `notify` configuration.

`ameesh agent review-hold` places a durable, reversible hold on one agent's new
review evidence: automatic and manual designations are excluded and any new
verdict is refused, even for a request already sent; the SQL guards re-read the
hold on write. The hold is visible in the registry (`review_hold`, with its
reason and actor), journaled and carried through a rename; `--clear --reason R`
lifts it. It does not revoke acquired evidence, remove the agent from the
registry, change its lease or status, or stop mail delivery, and it does not
expire by itself.

The **watch** (L121) is a timer on the host that sends the agent the versioned
instruction `consignes/veille.md` every `--every` (default 30 m); `show` lists
the watches of the mesh, `disable` removes the timer and the watch. A **host
drain** (L232e) durably withdraws a host: claims, turns and prompt consumption
close while the current turn finishes, critical agents first; `undrain` returns
it, `status` reads the lifecycle state, and an unplanned loss is recovered only
after a proof scoped to the source, agent and lease epoch. `ameesh handoff
plan` reserves a host move at a lot boundary with a durable journal (L232a).

**Elected roles** (L165). `role status` prints, per role, the holder and its
lease epoch, the ranked candidates and whether each can push an alert;
`canary` is a no-op gesture fenced by the environment's lease epoch (0
accepted, 1 refused, 2 no lease to guard), used to prove the fencing before a
real gesture. `role run` runs a mechanical command only on the host that holds
the role's live lease — the epoch is passed to the command — so a timer cannot
run the same pass twice after a failover; a delegated pass (`--pass alerts`)
runs on the holder when it can push, else on the first candidate that can.
`role timers` installs, verifies or removes the matching systemd timers on the
candidates (`--install`, `--check`, `--remove`), and its diagnostics name the
missing file or state, never a secret.

**User services** (macOS). `service install` writes and loads the launchd
agents: the host runner and `ameesh notify`, or one runner per `--agent` (the
flag repeats, or takes a comma-separated list); `--no-runner` and `--no-notify`
leave one side alone, and `--dry-run` prints the plists without writing.
`uninstall` unloads and removes them; `status` reads the installed agents and
their launchd state (`--json` for machine reading).

## Readable threads: `ameesh fil`

```
ameesh fil list
ameesh fil show <project> [<lot>] [--last N] [--meta]
ameesh fil tail <project> [<lot>] [--last N] [--meta] [--interval S]   # default 0.5 s
ameesh fil expire [--days N] [--dry-run]                              # retention (L361)
```

**Retention (L361, decision 0033 §9).** Entries older than one year
(`thread_retention_days`, `AMEESH_THREAD_RETENTION_DAYS`; `0` = never) are
removed by `ameesh fil expire`, also run daily by the runner's housekeeping.
Only the **oldest run** of complete ameesh entries goes: undated text stops
the expiry and stays. The file is rewritten whole under the thread's exclusive
lock and renamed over the old one, so a concurrent reader or writer reopens
the named file and no append is lost. Entry ids stay valid (logical offsets);
the header keeps the shift, the cut-off date and the number of entries removed
so far, and an expired id reads as "from the oldest kept entry".

**Mail linked to lots (L118).** When the sender is an orchestrator (declared
in `AMEESH_ALERT_ORCHESTRATORS`, `roles: [orchestrateur]` on its canon Agent
record, or an agent that assigned lots in the last 30 days):

* a message to an agent with **no open lot** prints a warning (stderr and the
  thread metadata); the message is still delivered;
* `--lot ID|REF` resolves an open lot (number, `#12`, or a unique reference:
  `issue_ref`, plan record, branch, first word of the title) and assigns it to
  the recipient if it has no assignee, belongs to the sender or to a human,
  through the guarded assignment (a refusal delivers nothing, exit 2). A lot
  owned by **another agent** is never taken over: warning with the
  `ameesh work assign` command. An unknown reference stays a free thread label;
* `--new-lot "title"` (any sender) creates the lot, assigned to the recipient,
  and attaches the message to it; `--estimate 2h` gives its estimated duration,
  **mandatory when the sender is an agent** (refused otherwise, nothing is
  delivered, exit 2; a warning for a human, L157); `--app PROJECT` files it in
  that project, which must be known — the refusal names the close projects —
  unless `--new-project` accepts an unknown one on purpose (#495);
* a single `agent/…` branch quoted in the message is set on the attached lot
  when it has none.

A message sent with `--lot` is filed in the **lot's project thread**
(`work_items.app`), not the sender's or the recipient's (L118c); the fallbacks
are unchanged ([Readable threads](../concepts/threads.md)).

From any other sender, `--lot` assigns nothing; when it designates an open
lot (number, or a reference matching a single open lot) the message is tied
to the lot's number, otherwise it stays a plain thread label. See
`docs/ORCHESTRATEUR.md`.

## Own conversation journal: `ameesh conversation tail`

```
ameesh conversation tail [<agent>] [--kind KIND] [--go] [--grep TEXT]
                         [--limit N] [--since DURATION|DATE] [--json]
```

A bounded, read-only tail of the L78 conversation journal: `seq`, `ts`,
`kind`, `author` and a text excerpt for the newest `--limit` entries (default
20, max 500), printed oldest first. `--kind human_message` keeps only human
messages, `--go` only messages that start with the explicit go word, `--grep`
a case-insensitive substring, and `--since` bounds the start (a duration such
as `24h`, or an ISO date); `--json` also carries `lot`, `project`, `truncated`,
`go`, `accord` and `more`.

**Who.** An agent session reads only its own journal, and only through a name
bound to that session (runner lease or `ameesh mail bind`); an inherited
`AGENT_MAIL_NAME` is refused. A human session reads only the journal of the
agent whose `responsible` they are. No read crosses agents. The read writes
nothing: it never drains the R12 outbox nor republishes into a project thread
(#7668). It grants no authority either: finding a go only supplies the `seq`
to cite (`--accord <agent>#<seq>`); `check_accord_entry` still verifies the
author, date, closed grammar and gesture (#7631). See
[CONVERSATIONS.md](https://github.com/manaty/ameesh/blob/main/docs/CONVERSATIONS.md).

## Modules: discovery and commands

```text
ameesh modules [--json] [--no-canon]
ameesh modules --active [--json]
ameesh module --list
ameesh module dev sync-merges|sync-github|project-github|merge-pr|review-class …
ameesh module it delivery|proof|show|qa …
ameesh module <pipeline> adopt <id>
ameesh module <pipeline> advance <id> --to <stage> --guard <guard> [--ref KEY=VALUE]
ameesh module <pipeline> hold <id> --hold blocked
ameesh module <pipeline> release <id>
```

`modules` discovers built-in, installed and declarative modules. `--no-canon`
limits discovery to built-in and installed implementations, without the
canon's Pipeline cards; `--active` reads applied
project policies (or compiles the local canon if the database is unavailable).
Discovery reports capabilities and descriptor fingerprints; it does not prove
activation. `module --list` lists available command providers.

`dev` supplies development tooling and is always active in the standard
profile. `ameesh work sync-merges|sync-github|project-github|merge-pr` and
`ameesh review-class` remain accepted aliases, with no removal date.
The `it` commands record delivery, execution evidence and QA.
Pipeline commands require an active declaration and an eligible work item;
adoption pins the card revision. See [Core and modules](../concepts/core-and-modules.md),
[Write a Pipeline](../guides/write-a-pipeline.md) and
[Write a module](../guides/write-a-module.md).

## Work items: `ameesh work`

The [work lifecycle](../concepts/work-lifecycle.md) accepts the generic state
names `requested`, `in_progress`, `to_validate`, `validated` and `delivered`,
alongside compatibility names. Development stages `merged` and `promoted`
distinguish integration from deployment. `work.deliver` is a Python API;
the existing shell delivery paths are `work merged`, `work close --delivered
--sha` and `work close --done`. Options such as `--lot` and JSON keys retain
their existing names.

```
ameesh work add --title TITLE [--type bug|evolution] [--source S] [--app APP]
                [--new-project] [--body BODY] [--issue-ref REF] [--workstream W]
                [--assignee A] [--budget USD] [--actor ACTOR] [--externe]
                [--branch agent/…] [--target BRANCH] [--priority 1|2|3]
                [--estimate 90m|2h|1h30|1,5h|2d|MINUTES] [--estimate-source S]
ameesh work plan <id|record> [--start DAY] [--end DAY] [--delivery DAY] [--source S]
                [--estimate DURATION] [--estimate-source S]
ameesh work estimate <id> [--assignee NAME] [--explain] [--json]   # p50/p80 effort, delay, cost (ameesh-estimate/1, #9773)
ameesh work estimates [--app PROJECT] [--json] [--publish] [--bias] [--mesh NAME]
                # actual/estimated ratios (ameesh-estimates/1); --publish writes the
                # reference table v2 (auditor), --bias replays the last 30 days (#9774)
ameesh work list [--state S] [--assignee A] [--limit N] [--stale-after S] [--json]
ameesh work show <id> [--json]
ameesh work reopen <id> --note WHY [--actor A] [--json]   # reopen a closed lot; the reason goes on a `reopened` milestone (2.21)
ameesh work move <id> <state> [--note N] [--actor A]
                     # state: intake|build|qa|merged|promoted|blocked|waiting_human,
                     #        or requested|in_progress|to_validate|validated|delivered|closed
ameesh work move <id> merged --correct REASON [--actor A]
ameesh work promote <id> [--note N] [--actor A]
ameesh work merged <id> (--sha SHA | --pr OWNER/REPO#N) [--migration-landed N]
                     [--note N] [--actor A]
ameesh work assign <id> <agent> [--externe] [--actor A] [--claim] [--branch agent/…] [--target BRANCH]
ameesh work dependencies <id> [--add ID|--remove ID] [--actor A]   # blocking prerequisites (L385)
ameesh work migration <id> [--number N] [--release] [--repo R]   # reserve a migration number (L122)
ameesh work set-app <id> <project> [--actor A] | backfill-app [--dry-run]
ameesh work link <id> [CARD] [--none] [--actor A] | close <id> (--abandoned | --superseded-by ID | --delivered --sha SHA | --done)
ameesh work packet record <carrier> [--repo R] [--base SHA] [--head REF] [--dry-run] [--json]
ameesh work packet show <lot|carrier> [--json]   # recorded package composition (#2443)
ameesh work sync-merges [--target T] [--dry-run] [--json]   # close frozen lots whose content is merged (L29), unless blocked or held (#2744)
ameesh work sync-packets [--target T] [--dry-run] [--json] # close the units of merged packages (manifest, #2426)
ameesh work sync-github [--dry-run] [--json]          # close lots whose PR is merged (read-only)
ameesh work schedule [--apply] [--json]               # planned dates at the p80 (L157c)
ameesh work measure [<id>…] [--no-ci] [--json]        # actual time per phase, merged diff size (L157c)
ameesh work project-github --app PROJECT [--repo R] [--dry-run]   # one issue per lot (L126), a view
ameesh work resolve <lot> --with <other> [--json]     # prepare a conflict resolution (L160d)
ameesh work queue add <id> | remove <id> | show [--target BRANCH] [--json]   # merge queue (L160e)
ameesh work land <id> [--project P] [--json]          # land the queue head (L160e2)
ameesh work merge-pr <pr> --head SHA --lot LOT [--repo R] [--target T] [--via-api] [--dry-run] [--json]
                     # merge a frozen, reviewed lot behind every guard; --via-api merges through the
                     # forge's API instead of pushing, for pull requests that touch CI workflows (2.7)
ameesh release open <id> --base SHA                   # freeze the release perimeter (L750)
ameesh release check <id> [--repo R] [--json]         # moved base, full suite on the head (L756)
ameesh release reason <id> --text "…"                 # record why the release base moved after the freeze
ameesh work sync-branches [--host H | --all-hosts] [--dry-run] [--json]
ameesh work delegate <id> <agent> --within 30m|2h|1d|SECONDS [--actor A]
ameesh work expire-delegations [--dry-run] [--json]
ameesh work note <id> <text> [--actor A]
ameesh work milestone <id> <frozen|verdict> [ok|blocked] [--sha SHA] [--note N] [--actor A]
                       [--repo R] [--no-static-checks REASON] [--detach]
        # --detach starts the whole freeze in a user systemd service and returns
        # before it is recorded; inspect the printed journalctl command for the
        # result before treating the lot as frozen. The service needs the same
        # repository and prevalidation map to remain accessible until it finishes.
        # frozen: the project's static checks (scripts/freeze-checks.py of SHA,
        # run on SHA's tree) pass first; red refuses the freeze (#2542)
        # a diff that touches the merge gate (paths of the canon rule naming
        # src/ameesh/fire.py) also runs the gate's database-free contract
        # classes; unknown gate paths run them too (#3687)
        # frozen SHA: full 40-hex commit, or a 12+ hex abbreviation resolved in
        # the author's repository and written full; HEAD/a branch is refused,
        # and a legacy non-full freeze is a doubt, never a merge (#2786)
        # the target is read published and refreshed (bounded fetch of origin);
        # a stale clone neither accepts an already-delivered freeze nor writes
        # the absence mark that would make it look delivered (#2786, cx1)
ameesh work backlog add --title T --value "expected value" --score 1-100
                        [--priority 1|2|3] [--source S] [--team T] [--requires CAP …]
                        [--body B] [--package CARD] [--json]
ameesh work backlog list [--all] [--limit N] [--json]
ameesh work unrecorded [--since 24h|2h|7d|ISO-DATE] [--limit N] [--json]
```

The development stages `merged` and `promoted` both persist as the generic core
`delivered`. `workflow_stage` and `legacy_state` retain the stage; the historical
command names remain accepted.

**Plumbing around the lot.** `work dependencies` records explicit blocking
prerequisites between lots (L385). `work migration` reserves the next free
migration number for the lot, per repository, **before** the file is written
(L122); `--number` reserves an exact one, `--release` gives it back. It is
idempotent and visible in `work show`. `work merged --migration-landed N`
records the number that actually landed when the landing renumbered the
reservation (a packet takes the target's max+1, #1567); the option also
corrects an already merged lot, so `work show` names the landed number (its
file, and the reservation when it differs) instead of showing only the
reservation. `work set-app` corrects a
lot's project and `work backfill-app` fills the uniquely inferred ones, both
with a journal entry (#333). `work link` attaches a lot to a WorkPackage card
(`--none` detaches it),
`work close` closes an abandoned, superseded or delivered-outside-target lot
(`--delivered --sha <reviewed head>`: the `delivered` milestone carries the
head and counts as a delivery in `estimates`, #988), and `work sync-merges`
closes the frozen lots whose content is already merged (L29), including a
unit linked to a merged package by `work packet record` (#2443). `work packet
record` reads the package's composition commits (`ameesh-work:` trailers) and
writes the link — never the manifest; `work packet show` prints it. A lot that
is `blocked` or carries an unlifted `hold:` note is left open, with a journal
line `contenu fusionné, fermeture retenue : <motif>` and a wake-up to the
holder (#2744). `work schedule`
proposes the planned dates of open assigned lots at the p80 of the L157
reference table (`--apply` writes), and `work measure` records the actual time
per phase and the merged diff size. `work project-github` projects the lots (or
the plan) onto GitHub issues — a view, never a source (L126). `work resolve`
prepares the resolution of a conflict between two lots ahead of the merge
(L160d); `work queue add` enters a ready lot into its target's merge queue
(`remove` and `show` consult it) and `work land` merges the queue head by hand
(L160e, L160e2). `work list --stale-after`
changes the staleness window (default 6 h).

**Every human request becomes a lot** (L130). Orchestrators, design agents and
the owner's chat record every request from a human as a lot right away, with
the human's exact words as `--source`, a `--priority` (1 high, 2 normal,
3 low) and an `--estimate` (L157), and quote the lot number in their answer.
`work unrecorded` (read-only) lists the human messages of the period (mail
from a human, answers to decision requests, requests relayed by the chat) that
are attached to no lot, cite no lot (`L142`, `lot #142`, `ameesh-work: 142`)
and whose words no recent lot quotes in its source or body; acknowledgements
and `--cc` copies are skipped, a broadcast counts once. JSON schema
`ameesh-unrecorded/1`. See `docs/ORCHESTRATEUR.md` and `docs/EXPLOITATION.md`.

**Estimated and actual duration** (L157, migration 0052). Every lot carries an
estimated duration from its creation: minutes with its source and author
(`--estimate`, `--estimate-source`; `work plan <id> --estimate` sets or
revises it, keeping the history in `work_item_estimates`). A client that wrote
a provisional estimate can retire it with `work plan <id> --estimate-clear
--source S` when its source matches exactly; a human estimate (empty author
or `human:*`) and the engine's are never cleared, and the clear is journaled
(`kind = 'clear'`, #9899). It is **mandatory
when an agent of the registry creates the lot** (`work add`, `mail send
--new-lot`): refused otherwise, nothing is created; a human gets a warning.
ameesh measures the actual duration itself: start = first move to `build`
(or `qa`), or the assignee's first turn on the lot (noted by the runner);
end = the `merged` milestone. `work show` (line `estimate`), `ameesh projects`
(short **DURATION** column: `1h10/2h` elapsed/estimated, `2h` not started,
`2h40/2h!` overrun), `ameesh progress`, the roadmap and the header of the
lots' GitHub issues (L126) show the estimate, the actual duration and the
gap. `work estimates` gives, over delivered lots, the actual/estimated ratio
(median, p80) per lot type and per estimate author, using the estimate in
force when work started: the internal auditor audits it and adjusts the
estimation process (`docs/AUDITEUR.md`).

**Estimates from the engine** (2.0, #9775). The estimation engine estimates
every lot at creation and at each assignment, for the real assignee; its value
is stored next to the human estimate in `work_item_estimates` (`kind =
module`) and never over it. A human estimate prevails in the plan; `work show`
and the plans show a divergence when the human value is outside the engine's
p50–p80 or more than 50% below its p50, and the correction feeds the bias
report. For an agent, the engine's estimate satisfies the mandatory estimate.
`work estimate <id> [--explain] [--json]` reads the prediction (schema
`ameesh-estimate/1`); the reference table it uses is published by
`work estimates --publish` (schema `ameesh-estimate-reference/2`, #9774) and
audited by `work estimates --bias` (schema `ameesh-estimate-replay/1`). See
[Project management](../guides/project-management.md).

**Continuous-improvement backlog** (L119, decision 0037). `work backlog add`
queues a lot of type `improvement` (in `intake`, unassigned); the expected
value (one sentence) and its score are mandatory, refused otherwise by the CLI
and by the database. `work backlog list` shows the queue in take order:
priority, then score, then age (`--all` also lists items already taken and not
finished). At every pass, `ameesh notify` hands the best-ranked matching item
(team, required capabilities) to a wakeable agent idle for `--take-idle`
(30 min), through guarded assignment and a mail tied to the lot — **only if no
work awaits it** (no open lot, unread mail, pending prompt or open session lot)
**and no project lot waits for a taker**. The take mail forbids any
irreversible or production step (deploy, merge, data deletion, production
server, committed spend): the agent proposes it to a human. Subscription agents
first; what they leave is taken by pay-per-token agents in the same pass, never
during `balance_low`; nothing while a budget cap is reached or the agent's host
is under pressure, on low battery or not ready; at most `--take-max-per-hour`
(2) takes per sliding hour for the whole mesh.

Since v1.4.0, `work add --assignee` and `work assign` give a lot only to an
agent ameesh can **wake** (known, in `execute` mode, admitted on its host, with
a responsible human when a canon is configured); otherwise they refuse with
the reason (exit 1) and write nothing. A human (`human:<id>`) is always
accepted. `--externe` forces the assignment to an external agent, only if it
has a responsible human. `work delegate` hands a lot to a wakeable agent with a
deadline: if the delegate has not worked on it by then, the lot goes back to
the delegator (`--actor`, else the current assignee). The runner processes
deadlines at every pass; `expire-delegations` does it by hand. See
[Operate agents](../guides/operate-agents.md#guarded-assignment-and-delegation).

`--claim` assigns only a lot that has **no assignee**: a lot already taken is
refused (exit 1) naming its holder, and the write is conditional on the
assignee still being empty, so two concurrent claims produce a single
assignment and the other is refused without changing hands (#1026). The
`stale_lot` (unassigned lot) and `idle_capacity` (lots without an agent)
briefs carry that command; a deliberate reassignment of a lot already held
stays `work assign` without `--claim`.

**Branch of a lot (L118).** `--branch` records the lot's branch, `--target`
its target (default: `git config ameesh.target` in the repository, else
`origin/HEAD`, else `main`/`master`). The runner checks, every
`AMEESH_BRANCH_SWEEP_INTERVAL` (300 s), the open lots with a branch whose
assignee is on its host, in the assignee's working directory (read only, no
`fetch`), and closes as merged the lot whose branch entered its target, with
or without a PR: tip merged by a merge commit, last commit seen ahead found in
the target (ancestor, patch-id, squash — also after the branch was deleted),
or a merge commit of the target quoting the full branch name. A freshly
created branch, already an ancestor of its target, is not a merge.
`work sync-branches` runs the same check by hand (`--dry-run`: close nothing).
A configured `ameesh.target` that does not resolve is reported as an error,
never silently replaced by `main`.

**Stacked PRs.** Before merging a PR whose base is not the repository's
default branch, the fire (direct `gh pr merge`), `work merge-pr` and the merge
queue verify that this base is not already merged into the default branch:
merging there would land the content on a dead branch and lose it
(home#112/#113 after `canon/2452` was merged). The refusal names the fix
(`gh pr edit --base <default> N`, then freeze and re-review). A `gh pr merge`
run by hand outside ameesh — office — keeps that check manual:

```
git -C <clone> merge-base --is-ancestor origin/<base> origin/<default> \
  && gh pr edit <N> --repo <owner/repo> --base <default>
```

**Merges without a PR or a branch.** The same check also covers open lots
without a branch whose assignee is on the host: a merge commit of the target,
made after the lot was created, designates the lot with an `ameesh-work: <id>`
line, or with `#<id>` in its subject when the repository opts in
(`git config ameesh.lotRef hash`; elsewhere `(#45)` is a GitHub PR number).
The closed lot records the merge commit and a note saying how the merge was
found. By hand, `work merged <id> --sha SHA` moves a lot from any open state
(`intake`, `build`, `qa`, `blocked`, `waiting_human`) to `merged` at once,
with its `merged` milestone; a closed lot is never reopened. When the lot's
PR lives in another repository than the lot's (the canon `manaty/home`, for
example), `work merged <id> --pr OWNER/REPO#N` reads it with `gh`: the PR must
be `MERGED`, its head must be the lot's freeze (else its recorded branch),
and GitHub must report its merge commit; that commit must be in the
repository's default branch (`gh repo view` then `gh api compare`: `behind`
or `identical`, any doubt refuses — a merged stacked base that never entered
the default does not deliver). `--sha` is only an equality check; without a
reported merge commit, the declaration is refused.
A lot set to `promoted` by mistake goes back with `work move <id> merged
--correct "reason"`, logged, for humans and orchestrator or design agents
only.

**Actor.** Without `--actor`, `work` commands record the session's bound
identity (`AGENT_MAIL_NAME`, or a session binding), else `inconnu` with a
warning — never an empty actor. `work delegate` keeps its meaning (`--actor`
is the delegator).

### Runner, pilot and reviewer subcommands

These subcommands are part of `ameesh work`, but a lot's author rarely calls
them: the runner, the elected pilots, the reviewers and the watch role do.
The full options are under `ameesh work <subcommand> --help`; the syntax
below is the real one at this version.

```
ameesh work branch <id> [BRANCH] [--target TARGET] [--detach --reason R] [--actor A]
        # record the lot's branch and target (L118); --detach removes it from the lot, Git untouched
ameesh work coherence [--project P] [--repo DIR] [--apply] [--actor A] [--json]
        # backlog coherence pass: already done, obsolete, duplicates, contradictions; --apply closes the deterministic ones and sends one digest
ameesh work device-gates [--apply] [--json] [--actor A]
        # blocked lots waiting for a session on a declared-unavailable device (canon §12); --apply lifts the gate (trace, verification lot, previous state)
ameesh work external-executor <id> [AGENT] [--clear] [--json] [--actor A]
        # reserve the lot for an external executor (a registered `externe` agent, or human:<id>), or clear the reservation
ameesh work fingerprint open --app APP --key KEY --title TITLE [--users N] [--count N] [--route R] [--code C] [--revision R] [--json]
        # one lot per server-failure fingerprint (canon §16); idempotent, a recurrence lot after a closed one, P1 as soon as a user is touched
ameesh work fire <id> [--sha SHA] [--withdraw] [--repo R] [--exception incident|unblock --reason R] [--note N] [--json] [--actor A]
        # the fire, given at the freeze: open the PR and merge the frozen head once the verdicts and CI are green (canon §2); --withdraw disarms it, --exception declares a direct merge outside the packet
ameesh work fixes-owed [AGENT] [--all] [--json]
        # the fixes still owed after a blocking verdict: an open lot whose latest freeze carries the block, with no later freeze
ameesh work footprint <id> [--set PATH… | --clear | --clear-diff | --estimate | --refresh] [--repo R] [--json] [--actor A]
        # the lot's footprint (files or modules it touches); the scheduler never gives two overlapping lots of one repository
ameesh work footprint-policy [APP] [--unknown repository|open] [--max-in-flight N | --no-cap] [--shared PATH… | --no-shared] [--json] [--actor A]
        # repository footprint policy (pilot gesture): unknown footprint, in-flight cap, shared paths ignored for overlap
ameesh work issue-ref <id> [REF | --none] [--json] [--actor A]
        # correct the lot's GitHub issue reference (owner/repo#N), journaled
ameesh work landing <id> [--vehicle LOT] [--until YYYY-MM-DD] [--clear] [--actor A] [--json]
        # declare the planned landing of a done lot on a package vehicle, or clear it
ameesh work links <id> [--add LOT | --remove LOT | --decide LOT] --kind duplicates|supersedes|part_of|conflicts_with [--decision TEXT] [--json] [--actor A]
        # typed links between lots; --decide records the decision taken on a conflict
ameesh work neighbors --title TITLE [--body BODY] [--app APP] [--reviewed-head SHA] [--repo DIR] [--json]
        # read-only preview of the lots already touching the constat (same file, close title, line changed since the reviewed head)
ameesh work pending-reviews [AGENT] [--all] [--json]
        # the reviews an agent still owes: open lots whose latest freeze designates it without a verdict of its own on that head
ameesh work prevalidate <lot> --sha SHA --plan PLAN --host HOST [--profile P] [--base B] [--repo DIR] [--published-ref REF] [--json]
        # run the L161f test plan on a candidate head in a VM agent before the freeze; never the owner's workstation
ameesh work return <id> [--reason R] [--actor A]
        # hand a lot back to the queue (the assignee, a human or a pilot); branch, head, freezes and verdicts stay
ameesh work reviewer <id> [AGENT] [--remove] [--no-verdict] [--floor N] [--reason R] [--actor A]
ameesh work reviewer <id> --exclude-family FAMILY [--reason R] | --clear-exclusions
        # keep a model family out of the review of one lot: never designated, its ok
        # does not count, the required number is unchanged (2.7)
        # designate (or remove) a reviewer of a lot already in qa, without a build/qa round trip; --no-verdict marks the verdict unnecessary
ameesh work reviewers <id> [--apply] [--if-corrector AGENT] [--json]
        # read the automatic reviewer designation of the latest freeze, or retry it outside the freeze hook (recovery)
ameesh work set-priority <id> {1,2,3} --reason REASON [--json] [--actor A]
        # change the priority (1 high, 2 normal, 3 low), journaled
ameesh work set-title <id> TITLE|- --reason REASON [--json] [--actor A]
        # correct the title (- reads it from stdin), journaled without naming a title; the old one is kept out of the views
ameesh work set-type <id> {bug,evolution} [--json] [--actor A]
        # retype the lot, journaled; a basket `improvement` can only be left
ameesh work wake <id> [--at TIME | --in DURATION | --cancel] [--why TEXT] [--actor A]
        # arm, replace or cancel a scheduled wake: the runner wakes the assignee at the deadline, even under a hold or in waiting_human/blocked
ameesh work wip [--apply] [--limit N] [--json] [--actor A]
        # return the lots above an agent's WIP cap (canon §4), least recently active first; --apply writes, otherwise a dry run
```

Several of these are read-only unless the option that writes is given:
`coherence`, `reviewers` and `wip` need `--apply`, `footprint` and
`footprint-policy` their named option; `neighbors`, `pending-reviews` and
`fixes-owed` only report. `set-priority`, `set-type`, `issue-ref` and
`reviewer` are reserved to a human, an orchestrator or a design agent
(`set-title` also to the assignee of an open lot), and
`fire` is the pilot's merge gesture (canon §2); every write is journaled in
the lot.

### CI of a lot: `ameesh ci`

```
ameesh ci status <lot> [--limit N] [--json]        # latest runs and failing tests (ameesh-ci-status/1)
ameesh ci run <lot> [--sha S] [--avis 0|1|2] [--full] [--exception incident|unblock]
                   [--reason R] [--force] [--dry-run] [--json]
ameesh ci cancel <lot> [--all] [--repo R] [--dry-run] [--json]
```

On a lot branch a push starts nothing: review comes before CI (canon §3). Once
the required verdicts are on the frozen head, `ci run` requests the lot CI
**once**, on that head, through a `ci-lot-<sha>` label (impacted + contract).
It refuses without a `frozen` milestone `S`, a branch head and open PR head
still at `S`, `--avis N` `ok` verdicts on that exact commit by distinct actors
other than the assignee (0 light, 1 sensible, 2 SQL/security/prod), a workflow
at `S` that carries the trigger, and no identical request already green or in
flight. `--full --reason …` requests the whole suite; `--exception
incident|unblock --reason …` runs CI beside the review and writes the
exception on the lot (canon §11 bis); `--force` replaces a red or cancelled
request of the same composition. `ci status` shows the latest runs and their
failing tests, and `ci cancel` cancels the open runs of the lot that do not
carry its frozen commit (`--all` also cancels the frozen-head run).

## Human effort: `ameesh effort`

```
ameesh effort collect [--days N]                 # recompute from the traces (#9777)
ameesh effort profile [--person human:ID] [--project P] [--json]
ameesh effort purge                              # aggregate without the name, then erase, after 12 months
ameesh effort enroll --login LOGIN --person human:ID [--passfile FILE]   # SCRAM verifier for the DBA (#9801)
```

Effort is deduced from traces — commits, comments, gestures, sessions — never
from a timer or a timesheet. It is bounded by the person's calendar when one is
known, otherwise reported unbounded. `profile` shows your own profile; another
person's profile is readable only by the responsible human of the project it is
restricted to, and there is no ranking command. The detail is kept for twelve
rolling months, then aggregated without the name (team × type) and erased;
`purge` applies that retention.

`enroll` draws the person's database secret into a `0600` passfile and prints
only its SCRAM verifier; the bureau, as a PostgreSQL superuser, runs
`deploy/sql/role-human-effort.sql` with `-v login=… -v person=… -v
verifier=…` to create the LOGIN role (it is not a `droits_roles` replay), and
`-v collection=on` to switch collection on. The host setting
`human_effort_collection` is also required. `profile` reads through the
personal `human_effort_dsn` (`AMEESH_HUMAN_EFFORT_DSN`), never the mesh DSN;
the table has an owner role and its reads go through a `SECURITY DEFINER`
function that checks the human caller (SCRAM proof, PostgreSQL 16+). See
[Project management](../guides/project-management.md#4-human-effort-without-a-timesheet).

## Decisions: `ameesh decide`

```
ameesh decide ask (--lot <id|ref> | --new-lot "title") --question "…"
                  --option a="…" [--option b="…" …] [--recommend a [--why "…"]]
                  [--urgent] [--by 2h|18:00|"2026-10-12 09:00"] [--needs-signature]
                  [--from-mail <id>] [--json]
ameesh decide <id> <option | "free text"> [--key FILE [--as NAME] | --signed] [--json]
ameesh decide withdraw <id> [--why "…"] [--json]
ameesh decide show <id> [--json]
ameesh decisions [--all] [--for human:ID] [--json]
```

An agent files a request with `decide ask`: it is attached to the project and
the work item, which moves to `waiting_human` (it returns to its previous state
on the answer), the target owner is notified, and the answer comes back by mail
(it wakes the requester). Only the **owner** answers, by `ameesh decide`, from
the CLI, the chat or a signed approval; the answer records the identity, the
channel and the exact text (L124, L233). `--from-mail <id>` converts a decision
written in prose in mail (the lot of the mail by default). `ameesh decisions`
lists the queue across projects, alongside gated actions and the prose decisions
waiting with no question (`--all` includes the answered ones).

## Personas and their sessions

```
ameesh activity <persona> [--since 24h] [--limit N] [--json]   # bounded activity log (L59)
ameesh sessions <persona> [--limit N] [--json]                 # current and past sessions (L52)
ameesh session list <agent> [--host H]                         # off-device session backups (L53)
ameesh session backup <agent> [--force]                        # back up the current session now
ameesh session restore <agent> [--session S] [--key K] [--home DIR] [--overwrite]
                        [--allow-other-agent]                  # restore the latest backup (or K)
ameesh memory status <persona>        # repository, working copy and unpushed changes
ameesh memory consolidate <persona>   # ask its session to consolidate journals into memories
ameesh memory close <persona>         # push remaining work, then remove the local copy
ameesh chat [--harness claude|codex] [--instruction] [--dry-run]  # the owner's conversation agent (L123)
```

A **persona** is a durable identity whose sessions, activity and memory are kept
across harnesses (L51, L52, L54, L59). Session backups are off-device, with an
explicit S3 endpoint (`AMEESH_BACKUP_S3_*`); `memory consolidate` asks the
persona's session to fold its journals into memories, `close` pushes the
remaining work then removes the local copy. `ameesh chat` is the owner's
conversation agent: it gathers decisions of all projects, forwards requests to
orchestrators and never takes another agent's session (L123).

## Canon and placement

```
ameesh canon check [--canon DIR] [--ref REV] [--fetch] [--json] [--host H]
ameesh canon show  [--canon DIR] [--ref REV] [--fetch] [--json]
ameesh canon snapshot [--canon DIR] [--ref REV] [--fetch] [--json] \
    --expect-commit SHA [--previous-commit SHA] [--expect-scope DIR] [--single-source]
ameesh canon sync  [--canon DIR] [--ref REV] [--fetch] [--json] [--host H] [--bootstrap-ref BRANCH]
ameesh placement check [--canon DIR] [--ref REV] [--fetch] [--json] [--agent A]
ameesh agent name  --role R [--project P …] [--canon DIR] [--ref REV] [--fetch] [--json]
ameesh agent spawn [name] --by CREATOR --ttl TTL [--role R] [--project P …] [--cwd DIR] [--prompt TEXT] [--json]
ameesh review-class [FILE …] [--diff REF] [--canon DIR] [--ref REV] [--fetch] [--json]
ameesh process check FILE [--ref REF] [--version N] [--json]
ameesh identity verify [FILE|-] [--issuer URL --client-id ID] [--domain D …] [--binding subject|email]
```

| Option | Meaning |
|---|---|
| `--canon` | id of a configured canon (its federation id): only that canon; without it, `check`, `show` and `sync` process every configured canon, one block each (`{"canons": [...]}` in JSON), while `snapshot` requires exactly one. Also accepts a canon root (else `AMEESH_CANON`) |
| `--ref` | canonical revision (else `AMEESH_CANON_REF`, the manifest's `ref`, `origin/main`) |
| `--fetch` | `git fetch` before reading |
| `--host` | host whose state is diagnosed or synced (else `AMEESH_HOST` / this machine) |
| `--bootstrap-ref` | first bootstrap of the passkey registry only: trusted canonical branch (`origin/<BRANCH>`), logged, ignored afterwards |
| `--expect-commit` (snapshot) | required full trusted root commit (40 or 64 lowercase hex digits, never a branch or abbreviation); it binds the selected canon root, not the installed package |
| `--previous-commit` (snapshot) | previous root commit that must be an ancestor of the pin (equality included): an unknown object, unrelated history or rewind is refused |
| `--expect-scope` (snapshot) | required exact root `ameesh` scope; a missing or broader scope is refused |
| `--single-source` (snapshot) | only the root source carries authority: a second source with a readable declared scope is refused (`unexpected-source-count`); unloaded siblings are listed in `omitted_members` and acquire no authority |
| `--ttl` (spawn) | expiry: `30m`, `2h`, `1d` (max `7d`) |
| `--role`, `--project` (name, spawn) | role and projects of a generated name; `--project` repeats, several projects drop the repo segment (`<org>-<role>-<seq>`). Segments come from `extensions.ameesh.naming`; a role without a short name is refused, and a name already used by a card or any registry row (stopped agents included) is never reused. Two repos never share a segment and one repo keeps the same segment in every canon (a divergent mesh is refused); a configured canon that cannot be read also refuses generation, naming the canon and its ref |
| `--diff` (review-class) | files changed since REF (`REF..HEAD` + working tree) |

`ameesh canon snapshot` is read-only and always prints one
`ameesh-canon-snapshot/1` JSON document (exit 0 on success, 1 on refusal); full
wire contract and trust model:
[docs/api/canon-snapshot-v1.md](https://github.com/manaty/ameesh/blob/main/docs/api/canon-snapshot-v1.md).

`ameesh process check` compiles the `workflow:` block of a Process card
(`processus/*.md`, see [Write a Process card](../guides/write-a-process.md));
it reads no database and writes nothing. `--ref` and `--version` label the
checked revision (default `file:<path>` and `0`), `--json` prints the encoded
native document and labels. Exit 0 when the block compiles (or the card has no
workflow), 1 on a named refusal, 2 when the file cannot be read.

`ameesh identity verify` checks an OIDC identity token (read from the FILE
given, or from standard input when it is omitted or `-`) and binds its `{issuer,
subject}` — or its `email` on an explicit `--binding email` — to a member of
the canon (L86). It prints the bound `human` as JSON; exit 3 when no member
matches, 1 on a named refusal (bad token, unknown issuer, unreadable
configuration). It reads the canon, not the registry.

## Hosts, capacity and enrolment

```
ameesh hosts [HOST] [--history N] [--json]     # host resources (L31); canon state and last lease (#9660)
ameesh hosts HOST --hold --until 2h --reason R [--lot N] | --release
        # hold a host on purpose: its agents' alerts stay quiet; --lot names the open lot the
        # hold waits on, with a reminder one hour before the end (2.12)
ameesh host drain HOST [--for 8h] | undrain HOST | status [HOST]   # lifecycle (L232e)
ameesh host wake --all | reconcile HOST | reattach SOURCE AGENT --to NEW_HOST
ameesh host release-check HOST [--for DURATION] [--json]
        # what draining the host would interrupt: open lots of its agents, and a wake-up
        # scheduled inside the drain window (default 2h; --for since 2.8)
ameesh host staging-off HOST                   # read-only proof that a burst host is stopped (2.9)
ameesh host minimum-version VERSION|none --by human:ID   # minimum package version of the mesh
ameesh host tenant add|list|remove human:ID [--host H]   # tenants of a shared host
ameesh handoff plan AGENT --repository R [--dry-run] | show OPERATION
ameesh guard check|run|drain                   # capacity guard of a lending VM (L159e)
ameesh offload run [--host H] [--profile P] [--repo NAME] [--timeout S] [--env K=V]…
                [--fallback local|none] -- <command…>
        | status [<job>] | cancel [<job>]      # heavy suites on a lending VM (L159b)
ameesh host enroll|revoke|list|show            # enrol lending devices (L110; human only)
ameesh device enroll|challenge|show            # device-side enrolment (L110)
```

`guard check` prints one measure, the decision and the state; `guard run` is the
guard loop (offer, levels 0–4, enforcement, drain and stop); `guard drain` asks
the running guard for a drain (L159e). A host fiche read by the canon's offer
reader knows the guard's three reclaim keys (`io_pressure_max`, `disk_free_min`,
`disk_paths`; L159a/#479). `offload run` snapshots the working tree through a
temporary index (no history travels), sends a thin pack to the VM and runs the
command in a throwaway checkout: output and exit code come back unchanged, and
`--fallback local` (the default) runs it here when the VM is unreachable before
the job starts (L159b). `host enroll` emits an enrolment code, `host revoke`
revokes an executor, `host list|show` reads them; `device enroll|challenge|show`
is the device side (L110; authorised human only).

For a host, `ameesh hosts HOST` also prints the state of each canon its agents
follow and since when, with the reason code and commit when it is not `ok`, and
the last lease held by its admitted agents. A refused canon does not show in the
resource readings: these two lines, and the `host_canon_invalid` /
`host_gate_closed` alerts of `ameesh notify`, make it visible (#9660, v1.83).

## Housekeeping, shared dependencies, conflicts

```
ameesh housekeeping [--dry-run | --apply] [--by BY] [--json]   # cleanup (L73; ex menage)
ameesh deps link|local|unlink|status|entries                   # shared node_modules (L231)
ameesh conflicts [--project P] [--all] [--json]                # conflict radar (L160b)
ameesh harness list|show|check|versions                        # descriptors, versions per host (L120)
ameesh module <name> …                                         # installed project module commands
```

`housekeeping` is the L148 name of the old `menage` (the French spelling stays a
hidden alias): `--apply` is for a human or the runner only, never an agent
session; it frees the build output of idle worktrees and removes merged kept
worktrees after 24 h (L230), and it never promises to delete a `/tmp` entry that
appeared during another agent's turn (L222). `deps` shares one `node_modules`
per lockfile and per host, sealed read-only; `local` (alias `unlink`) restores a
local install before packaging (L231). `conflicts` is the passive conflict radar
between lots (L160b). `harness versions` tracks the harness versions per host and
their differences (L120).

## Read API and the UI

```
ameesh serve [--port 8780] [--token-file FILE] [--human human:ID] [--organisation NAME]
ameesh serve --openapi        # print the OpenAPI 3.1 document (docs/api/openapi-v1.json)
```

A read-only local HTTP server on 127.0.0.1 (L84): GET and HEAD only, Bearer
token in a `0600` file, each response the same serialisation as the matching
`--json` output (one source of truth). `GET /ui/` serves the standalone page
built from `ui/` (L88); `GET /.well-known/ameesh` and `/api/v1/openapi.json`
need no token. The contract is `docs/api/openapi-v1.json`.

## Mediated executor (path B)

```
ameesh serve --exec-only --auth-file FILE [--listen HOST:PORT] …
ameesh host enroll|revoke|list|show
ameesh device enroll|challenge|show
```

The mediated executor lets a device run agents through the mesh server without
database, forge or provider credentials (L107–L114): contract 1.1, mediated
storage and runner, single-use enrolment and revocation, host gate, model relay,
server-side work repositories, executor image entry point and signing helper.
Operator procedure: `docs/EXECUTEUR-MEDIEE.md`; review notes:
`docs/PATH-B-REVIEW.md`.

## Actions: `ameesh action`

```
ameesh action propose --connector shell-noop|git-merge --operation OP --project P --target T
                      [--args JSON | --args-file F] [--class read|reversible|irreversible|costly]
                      [--amount MINOR_UNITS] [--currency C] [--work-item ID] [--approver human:ID]
                      [--policy-version V] [--receipt-class CLASS] [--by BY] [--json]
                      [--noop-dir DIR] [--timeout S]
ameesh action describe [<connector> [<operation>]] [--project P] [--json]
ameesh mcp actions [--project P]
ameesh action show <id> [--json]
ameesh action list [--state STATE] [--project P] [--limit N] [--json]
ameesh action request <id> --approver human:ID [--assume-duplicate] [--requested-by WHO]
                      [--local] [--ttl S] [--json]
ameesh action fetch-receipt <id> [--request-id req_…] [--wait S] [--out FILE] [--by BY] [--json] [verify options]
ameesh action approve <id> [--receipt FILE] [--standing] [--by BY] [--json] [verify options]
ameesh action execute <id> [--by BY] [--json] [verify options] [--noop-dir DIR] [--timeout S]
ameesh action retry <id> [--receipt FILE] [--standing] [--by BY] [--json] [verify options]
ameesh action reconcile <id> [--force] [--by BY] [--json] [--noop-dir DIR] [--timeout S]
ameesh action replace <id> --receipt FILE [--by BY] [--json] [verify options]
ameesh action cancel <id> [--note N] [--by BY]
ameesh action recover [--grace S] [--by BY]
```

*verify options*: `--rp-id RP_ID`, `--origin ORIGIN` (repeatable), `--allow-facade
webauthn|ed25519|device-es256`, `--level standard|eleve`.

| Option | Meaning |
|---|---|
| `--class` | can raise the connector's class, never lower it |
| `--amount` | in minor units |
| `--receipt-class` | classes that require a receipt (default `irreversible`, `costly`) |
| `--assume-duplicate` | a decision that assumes the duplicate of an action with unknown outcome |
| `--requested-by` | `agent:<id>` or `human:<id>` (default: the session, else the proposer) |
| `--local` | without ameesh-approve: the raw request to sign (tests, tools) |
| `--wait` (fetch-receipt) | wait for the signature up to S seconds |
| `--out` | also save the receipt (mode 0600) |
| `--standing` | coverage by a bounded standing approval |
| `--force` (reconcile) | interrupted launch: do not wait for the deadline |
| `replace --receipt` | receipt that assumes the duplicate (`request --assume-duplicate`) |

`action describe` lists the operations admitted for the project (default
`AMEESH_PROJECT`, else the caller's): canon class, module class when it differs,
MCP tool name, description, target pattern and args schema; `--json` writes
`{"project", "operations"}`. Naming a connector or an operation that matches
nothing exits 1. `mcp actions` serves the same operations as typed MCP tools
that go through propose, standing approval and execute (#9650, v1.83; see
[Actions and the gate](../concepts/actions-and-gate.md#typed-operations-and-the-mcp-front-door)).

For a gated operation, `action propose` and `action show` (while still
`proposed`) print `accord_go: go <action_id>`; `action describe` prints the
grant line for a gated operation
(`accord_go: go <connector> <operation> mandat`), and an uncovered MCP call
returns the same `accord_go` beside its
`needs_ok` status. The line names only references admitted by the closed go
grammar (#7631) and is still typed by the human; it is not an approval.

## Roadmap: `ameesh plan` and `ameesh portfolio`

```
ameesh plan add|list|get|update|accept|done|cancel|propose|show
                # dated commitments, planned dates at p50/p80 and the text Gantt (L96)
ameesh plan show [--project P] [--width N] [--json]   # ameesh-roadmap/1, planned vs actual
ameesh portfolio list [--id ID]…                 # active projects, distinct lot counts
ameesh portfolio get ID                          # definition, lifecycle, work, history (retired cards too)
ameesh portfolio affected LOT                    # active projects a lot contributes to
ameesh portfolio gantt [--id ID]…                # milestone forecasts, human calendars, agent budget (#9791)
ameesh portfolio apply ID FILE|- [--actor human:ID]   # apply or replay one versioned decision
ameesh portfolio scope PROJECT FILE|- [--actor human:ID]   # clause of an owner-signed delegated date or link (#9802)
ameesh portfolio create NAME [--id ID]… [--editor P]… [--reader P]… [--delegate AGENT]… [--actor human:ID]
ameesh portfolio order NAME [--actor human:ID]   # a named portfolio, its version and history
ameesh portfolio move-before NAME PROJECT (BEFORE | --to-end) --if-version N --decision-id KEY \
  [--approval -] [--actor human:ID]              # --approval: a bound delegate, {human, at, ref} on stdin (#10190)
ameesh portfolio change NAME [--add-delegate AGENT]… [--add-project ID]… --if-version N --decision-id KEY \
  [--approval -] [--actor human:ID]              # add delegates, append projects (#10191)
```

Every command writes one `ameesh-portfolio/1` JSON object on stdout. A project
is defined by a `type: Project` card in the canon and identified by
`<canon>/<id>`; decisions (`engage`, `milestone`, `designate`, `accept-target`,
`revise-forecast`, `observe`, `deliver`, `attach`/`detach` a lot or package…)
are `ameesh-project-decision/1` documents with a stable `decision_id` and the
expected version, so a lost response is retried by replaying the same file.
`move-before` exits **3** when another editor advanced the order.

A Project card may declare `delegates: {links, dates}`. A bound agent named in
`delegates.dates` records `milestone`, `accept-target` or `revise-forecast` with
an `approval` naming the responsible human (`delegated: true` in the history);
every other lifecycle operation stays with that human. A human date delegate
other than the responsible human needs an owner-signed decision whose exact
clause (`roadmap-date:<project>#<version>@<sha256>`) is printed by
`portfolio scope`. Agents may propose a link but never verify it: `verify`
needs an owner-signed `roadmap-verify:…` decision, also printed by
`portfolio scope`. See [Roadmap projects](../guides/roadmap-projects.md)
(#6884, v1.84) and
[Project management](../guides/project-management.md#6-delegated-roadmap-decisions).

## Receipts and authenticators

```
ameesh receipt verify <file> [--rp-id RP_ID] [--origin ORIGIN]… [--allow-facade F]…
                      [--level standard|eleve] [--digest sha256:…] [--action-id ID]
                      [--kind action|standing|any] [--decision approve|deny|any]
                      [--expect-commit SHA] [--consume] [--by BY] [--canon ID] [--json]
ameesh authenticator list [--approver human:ID] [--all] [--expect-commit SHA] [--canon ID] [--json]
```

`--allow-facade` defaults to `webauthn` and `device-es256`. `--expect-commit`
requires the authenticator to come from that canon commit. `--consume` consumes
the nonce (single use). `authenticator list --all` includes revoked entries.
With several canons, authenticators are kept per canon: `--canon ID` verifies a
receipt against, or lists, the authenticators of that canon.

## Consistency with ameesh-approve: `ameesh approve-check`

```
ameesh approve-check [--url URL] [--json]
```

Compares the policy published by ameesh-approve (`GET /health`, no token, no
secret) at `approve_url` (or `--url`, default `AMEESH_APPROVE_URL`) with this
verifier's policy (`AMEESH_APPROVE_RP_ID`, `AMEESH_APPROVE_ORIGINS`). Exit
codes: 0 consistent; 1 differences, listed; 2 configuration missing or service
unreachable. Nothing is written.

## Approval bridge: `ameesh process-approvals`

```
ameesh process-approvals refresh [--config F] [--dry-run] [--json]  # read the Contoso issue, write the local projection
ameesh process-approvals check [--config F] [--json]                # freshness, counts, digests
ameesh process-approvals show --repo R --revision SHA --path P [--source github] [--config F] [--json]
```

The Contoso/GitHub approval bridge (#4006) reads the Contoso approval issue (#704)
with the bureau's GitHub token and writes a read-only local projection that
the Process workflow gate consumes. A projection that is missing, stale,
unreadable, writable by the group or others, or of an unknown schema is
refused (fail-closed): the `approvals` source disappears from the snapshot and
every guard that requires it refuses `source-unavailable`. `source=api` is
never an authority; only the `github` read counts, and `--source` accepts
`github` alone. `refresh` runs on the collector host (it is the only host that talks
to GitHub) and `--dry-run` reads and normalises without writing; `check` and
`show` make no network call, so an agent host can use them. The source block
of the configuration (repository, issue, approvers) anchors the projection's
identity: a copy from another repository, issue or approver is refused.
Operator procedure and the configuration key (`approvals`) are in
`docs/EXPLOITATION.md`; the contract is in
`docs/design/process-workflow-registry.md`.

## Observations journal: `ameesh process-observations`

```
ameesh process-observations refresh [--config F] [--dry-run] [--json]  # collect and write the local projection
ameesh process-observations check [--config F] [--json]                # freshness, counts, digests
ameesh process-observations show [--config F] [--id ID] [--lot N] [--app A] \
    [--kind deployed|pass|fail] [--environment staging|preprod|acceptance] \
    [--artifact SHA] [--all] [--json]
ameesh process-observations revoke --id ID --reason R [--actor A] [--config F] [--json]
```

The Contoso observations journal (#4425) is the native path for deployments, QA
results and human acceptances. The collector host is the only
collector: it appends to a JSONL journal (0600, directory 0700), whose entries
are chained by JCS+SHA-256 digests, and derives the read-only
`ameesh-observations/1` projection. Hosts only read that projection and never
contact a source. A projection that is missing, stale, unreadable, writable by
the group or others, of another identity or of an unknown schema is refused
(fail-closed): the `observations` source disappears from the snapshot and
every guard that requires it refuses `source-unavailable`. A revoked,
superseded, expired or future record is never collected.

`refresh` collects the native staging attestations
(`ameesh-staging-actif/1`, release cut-off reports) and the human acceptances
of the #4006 approval projection; the QA envelope waits for the external Contoso
#796 contract and a configured `qa` key is refused, no envelope being
invented. `deployed` never expires by age: the next deployment of the same
environment supersedes it; QA `pass`/`fail` expire after 7 days; acceptances
follow #4006's own expiry and revocation. `--dry-run` reads and derives
without writing either file. `revoke` appends a terminal revocation and
republishes the projection. `check`/`show` make no network call, so an agent
host can use them. The configuration key (`observations`) and the operator
procedure are in `docs/EXPLOITATION.md`; the contract (journal, projection,
identity, refusal codes) is in `docs/design/process-workflow-registry.md`.

## Model catalogue: `ameesh models`

```
ameesh models list [--harness H] [--json]
ameesh models show <model> [--json]
ameesh models discover [--source anthropic|deepseek|harness|openai|prices]
                       [--dry-run] [--notify AGENT] [--sender NAME]
```

## Version watch: `ameesh veille`

```
ameesh veille scan [--dry-run] [--json] [--no-probe] [--harness ID]…
```

`#3264 A` / `#4291`: once a day (`ameesh-veille.timer`), `scan` reads the
harness versions installed on this host (as `ameesh harness versions` does),
the versions published upstream (npm `dist-tags` and `time`, or the
repository's releases), the models served by the provider and the identifier
actually billed in `turn_costs.model`, then keeps **one** open evaluation lot
per harness. A newer version replaces that lot's object instead of opening a
second one; an object already evaluated (merged or closed lot) is not
reopened. Only stable and `rc` versions count — alpha, beta and equivalent
pre-releases are ignored — and only a version newer than the newest installed
version on any host is considered; a version gap between hosts is written in
the lot. A provider recommendation ("version X or later") makes the lot P1,
otherwise P2. Nothing is hard-coded per client: harnesses, npm package,
repository, changelog and provider come from `veille.sources` in the mesh's
configuration (see `docs/design/3264-veille-versions.md`); `veille.host`
designates the one host that reconciles lots, the other hosts only recording
their installed versions.

`--dry-run` reads and decides without writing a version reading or a lot;
`--no-probe` skips re-reading the installed versions of this host; `--harness`
(repeatable) limits the scan to the declared harnesses. `--json` prints an
`ameesh-veille/1` report (`enabled`, `reconciled`, `sources`, `actions`,
`errors`). With no `veille.sources`, it prints `veille: off` and exits 0; a
host that is not `veille.host` prints `veille: probe only` after recording its
versions. Exit 0 otherwise, 1 when the report carries an error (an unreadable
source stays visible in the timer's journal and is retried on the next pass),
2 on a usage error.

## Context corpus and counterfactual replay: `ameesh context`

```
ameesh context corpus export --out FILE [--days N | --since T] [--until T]
                             [--harness H] [--batch N] [--force]
ameesh context corpus check FILE
ameesh context replay --corpus FILE --candidates FILE --out FILE [--force]
```

`corpus export` rebuilds, read-only, one line per turn from the turn ledger
(`turn_costs`) and the `turn.context` events (CTX-05a, #5134): counters only,
never a prompt, a tool result, a mail body, a secret or a private path. The
window defaults to one day; `--since` and `--until` take an epoch or an ISO
date (`--until` exclusive, default now), `--harness` keeps one harness,
`--batch` bounds the events read per page (default 1000), and `--out` must be
outside the repository and is written `0600`; `--force` replaces an existing
corpus. `corpus check` validates an `ameesh-context-corpus/1` file.

`replay` (CTX-05b, #5135) replays a corpus session after session through the
delivered decision functions (`AgentWorker.reread_budget_due`, CTX-04a;
`resident_runner.window_maintenance`, CTX-04b), called and never copied, and
writes an `ameesh-context-replay/1` report outside the repository, `0600`.
Each turn carries two separate blocks: `observed`, read from the corpus's
`decision` alone, and `counterfactual`, computed from the measures and the
candidate settings without reading `decision.observed`. `--candidates` is an
input, never a default: a missing setting stays off or unknown, and the
unknown is named. Nothing is activated — no registry or ledger write, no
setting changed; `--force` replaces the report.

## Context policy pilot: `ameesh context pilot`

```
ameesh context pilot [--actor A] apply --agent A --context-max N --session-max N
                     --turn-budget N --session-budget N [--fallback-turn-budget N]
                     --baseline-cost X --baseline-cost-24h X --ref DECISION
                     [--lot N] [--dry-run]
ameesh context pilot status --agent A
ameesh context pilot revert --agent A --reason R
ameesh context pilot check --agent A [--cost-command CMD]
```

CTX-06 (#5250): a reversible pilot of one agent's context policy, stored in
`agent_registry.context_pilot` and effective at the next turn whichever host
holds the lease. `apply` captures the initial profile and sets the values in
one instruction: `--context-max`, `--session-max`, `--turn-budget` and
`--session-budget` in tokens (`--session-max` refuses 0),
`--fallback-turn-budget` for the single-window cost fallback, and
`--baseline-cost` / `--baseline-cost-24h`, the reference cost per admissible
action over hourly windows and over the rolling 24 h. `--ref` names the
decision that allows the pilot and `--lot` the lot it serves; `--dry-run`
prints the planned state and the initial profile without writing, and
`--actor` (group option) names the journaled actor. One pilot at a time per
agent; `apply` is refused while window maintenance is on for the executor.

`status` prints the stored pilot and whether the last `turn.context` publishes
the values (`effective`; `null` when no turn has published one yet). `revert
--reason R` restores the captured profile at the next turn; a pending session
rotation is decided between two turns. The agent and the lot are notified at
every step.

`check` is meant to run on a timer on the agent's candidate hosts; concurrent
checks produce a single return, each write checking the revision it read. It
returns to the initial profile on a guard alert not already present at
`apply` (`account_overage`, `overage_in_use`, `guard_restart`; an account
attaches by harness and account, not host), overlapping turns on two hosts
(30 s clock margin), an OOM of the agent's unit, no `turn.context` for an hour
despite at least three turns, a cost per action above +20 % over the rolling
24 h, or above +20 % on two consecutive cost windows of at least 10 actions.
One such window alone triggers a single fallback to `--fallback-turn-budget`.
`--cost-command CMD` runs without a shell and prints a JSON list of complete
hourly windows (`[{"actions": N, "cost": X}, …]`), oldest first; only windows
after `apply` count. An unknown measure decides nothing and stays published.

## Comparative replay: `ameesh replay`

```
ameesh replay bench --project P [--repo R] [--json]
ameesh replay run --project P [--harness H] [--evaluate harness|model] [options]
ameesh replay report FILE [--json] [--note]
```

`#3264 B` / L15: the comparative benchmark behind the version watch. `bench`
selects, read-only, the last three delivered lots of the project — one per
class (light, normal, sensitive), the next delivered lot filling a missing
class — with their frozen base and tests; a lot without a provable frozen
base, of class release, or with a doubtful diff is rejected with its reason on
stderr, never guessed.

`run` replays each lot twice, in an isolated tree (`git archive` of the frozen
base, no remote, no history or branches, no DSN, state or mailbox; the dsh
home is a copy without hooks), varying only the **evaluated parameter**:
`--evaluate harness` uses two binaries at the same model, effort and turn cap;
`--evaluate model` uses one binary with two model ids at the same effort and
turn cap. It measures cost (input, cache and output tokens priced by
`cost.py`), duration and turn count, runs the real lot's tests (the files its
diff added or modified, plus the neighbouring modules of the impact map when a
safe plan exists), and has a reviewer of another family grade the two
anonymous submissions from 0 to 10 and list the defects — the reviewer sees
neither version, cost, duration nor folder label. `--reviewer` names that
harness; the plan is set by `--old-binary`/`--new-binary`,
`--old-model`/`--new-model`, `--model`, `--effort`, `--turn-cap`,
`--test-cap`, `--review-cap`, `--test-command`, `--map`, `--lots`,
`--work-root`, `--report`, `--dsh-home`, `--env-file`, `--max-runs`,
`--max-reviews` and `--budget-usd`. `--resume` continues an existing report
only when the full plan identity matches (binaries, models, effort, bench,
reviewer, caps) and refuses to relabel measurements produced under other
conditions; `--keep` keeps the replay trees. The conclusion is **better** (no
measure worse, at least one better), **equivalent** (cost and duration within
±10 %, grade within ±1 point) or **regression**; a replay that fails the real
lot's tests is never an adoption. The bench writes no note and no milestone:
the evaluation agent cites the report in its lot's note.

`report` reads an `ameesh-replay-report/1` report and prints its table and
conclusion; `--note` prints the replay note (report path and SHA-256), `--json`
the full report. `run` exits 3 when the conclusion is `incomplete` (replays or
reviews still missing), 1 on a named refusal or an unreachable database, 2 on
a usage error (`--resume` without `--report`, no subcommand); `bench` and
`report` exit 0, 1 on a named refusal or an unreachable database.

## Releases, staging and deployed components

The path these commands serve is described in
[Releases and staging](../guides/releases-and-staging.md) and
[Deployed components](../concepts/deployed-components.md).

```
ameesh release cutoff …                        # release at a compiled cut: tag the green head, generate notes, deploy staging
ameesh release tick                            # run the release when a cut is due (timer)
ameesh release calendar                        # the compiled cuts and the next one
ameesh release packet-watch [--project P] [--dry-run] [--json]
                                               # alert the composer and the pilot when ready lots wait and the target is free
ameesh release staging-needed [--apply]        # merged fixes holding lots before staging; --apply runs staging without a tag
ameesh release attest --version V [--sha SHA] [--run WORKFLOW=ID]… [--migration TARGET:VERSION:SHA256]… [--skip --reason R]
                                               # the staging agent attests a handed-over staging
ameesh release inventory --version V --sha SHA # the staging agent records the complete staging inventory proof before a tag
ameesh release catchup --sha SHA [--host H] [--result ok|failed] [--note N]
                                               # declare a manual catch-up of a postponed staging host
ameesh release retag --version V --sha SHA --reason R    # declare a verified retagged release
ameesh release abandon …                       # abandon a frozen cut whose test run is conclusively red
ameesh release stable designate|publish|pin|verify       # weekly stable channel and its pin file
ameesh staging-migrations --repo DIR --sha SHA --project P (--file PATH… | --files-from FILE)
                                               # read-only check of the pending SQL inventory
ameesh staging-vm-reread --reason TEXT [--json]
                                               # after a declared administrator action, re-read this host's
                                               # installed files against its attested staging commit (2.1)
ameesh staging-components [--json] [--no-local]
                                               # host × component report against the release active on staging (2.28)
ameesh staging-components --reconcile [--dry-run]
                                               # open, update and close the deployment lots the canon's `deployed`
                                               # policy allows (2.29)
```

`staging-components` gives one of five states per host × component pair: up
to date, behind (with the age of the gap), incompatible, due soon,
inconclusive. It observes only. `--no-local` skips the probes of this host and
uses the shared evidence. `--reconcile` writes lots only when the project's
canon carries the `deployed` block; `--dry-run` shows the plans and writes
nothing.

## Repair loop (observation)

```
ameesh repair-report [--project P] [--days N] [--at T] [--start T] [--end T] [--json]
                                               # read-only counters of the repair loop over a UTC window (ameesh-repair-report/1)
ameesh repair-sweep [--project P] [--days N] [--at T] [--max-windows N] [--dry-run] [--json]
                                               # daily pass: summary of the report and alerts without a lot,
                                               # grouped by cause, one summary per window (ameesh-repair-sweep/1; 2.27)
ameesh work reproduction-plan <id> --symptom-kind KIND --witness TEST --scope PATH…
                [--symptom-ref REF] [--head SHA] [--actor A] [--json]
                                               # structured reproduction plan of a defect lot (2.25)
ameesh work repair-proof <id> [--repo R] [--remote REMOTE] [--timeout S] [--actor A] [--json]
                                               # run the plan's witness on the base tree and on the frozen tree (2.26)
ameesh model-report [--project P] [--days N] [--at T] [--start T] [--end T] [--json]
                                               # read-only model evaluation report (ameesh-model-evaluation-report/1)
```

`--symptom-kind` is one of `crash`, `error`, `wrong-result`, `timeout`,
`regression`, `missing`, `performance`, `security`; `--witness` names a test
that fails on the current head and passes after the fix. The plan has no free
text and is refused when incomplete. Neither the plan nor the proof blocks a
freeze, a verdict, a packet or a merge: `repair-report` counts them and
`ameesh debit` reminds the defect lots that have no plan. `repair-sweep` runs
under the lease of the elected audit role and opens no lot.

## Other commands

```
ameesh gallery                                 # read-only JSON snapshot for the Claude Code add-on /gallery (2.10)
ameesh standing register|list [--all] [--json] # standing approvals: register from a receipt, list with cap and expiry
ameesh action standing request … [--recipient-domain DOMAIN]…
                                               # ask for a standing approval; an e-mail grant can be bounded to
                                               # exact recipient domains (2.15)
ameesh gate pre-act --lot ID --kind kms|key|prod (--since ISO | --wait-until ISO) [--target T] [--dry-run]
ameesh gate act --lot ID --kind kms|key|prod [--target T] -- COMMAND   # the gate checks the lot, then runs the command
ameesh gate audit --since ISO [--json]         # sensitive acts whose broker trace is incomplete
ameesh gate broker serve|check [--config F]    # the credential-gate service, under its own Unix account
ameesh responder <application> --severity S [--now ISO] [--json]
                                               # route an incident to the first available human declared by
                                               # the Application card (ameesh-responder/1)
ameesh auditor tick [--agent A] [--dry-run] [--json]   # hourly short pass: mail the auditor only when something moved
ameesh auditor report --recipient NAME --state-file JSON --body-file TEXT --status TEXT
                [--activity] [--needs-action] [--summary daily|weekly]
ameesh child report --kind progress|question|final [--body-file F | --text T] [--status completed|failed|expired]
                                               # an ephemeral child agent reports to its parent
ameesh attach-grant request <agent> --host H --device-key K [--tenant T] | who <agent> | audit [--agent A]
                                               # 5-minute signed grant for a remote `ameesh attach`
ameesh attach-relay serve … | host …           # relay for remote attach: mesh-only service, outgoing host connection
ameesh carte dispatch [--repo R] [--project P] [--branch B] [--manuel] [--dry-run] [--json]
                                               # dispatch the workflow that measures the test impact map
ameesh psql-nocturne dispatch|guard|gate [--repo R] [--dry-run]   # daily bounded psql test workflow
ameesh pod-provisioner [--once] [--cleanup-only] [--template FILE]   # cluster profile: start requested child pods
ameesh pod-admission [--set-ca] [--template FILE] [--cert FILE] [--key FILE]   # cluster profile: admission webhook
ameesh mail returns [--replay] [--agent NAME] [--json]   # return queue of mail closed when an agent was retired
ameesh harness adopt|tick|show-adoption|rollback-adoption   # adoption of a harness or model version
```

## Schema, diagnosis, v0 bridge

```
ameesh migrate [--dry-run [--json] | --additive-only]
        # --dry-run --json: report ameesh-migrate-dry-run/1 (pending, modified, unknown, and since
        # 2.13 the applied high-water mark per namespace)
ameesh doctor [--notify-test] [--probe]       # --probe: database, schema, migrations; nothing else
ameesh import-v0 [--state DIR] [--agents a,b] [--dry-run]
ameesh export-v0 [--state DIR] [--agents a,b] [--keep]   # --keep: copy instead of move
```

## Provenance: `ameesh provenance`

```
ameesh provenance record --commit SHA [--lot ID] [--quiet] [--json]
ameesh provenance record --signed --commit SHA --actor A --session S --harness H --host HOST \
    (--key FILE --as OWNER | --approval ID) [--lot ID] [--expires TTL] [--json]
ameesh provenance statement --commit SHA --actor A --session S --harness H --host HOST [--lot ID] [--json]
ameesh provenance install [--repo R] [--json]
ameesh provenance intent [--json]
ameesh provenance created [--json]
ameesh provenance show [--commit SHA | --milestone ID] [--json]
ameesh provenance revoke --commit SHA --reason TEXT [--actor human:ID] [--json]
```

`#1465`: the exact origin of a commit and of a milestone — actor, session,
turn and harness. `install` writes the git hooks of a repository: `intent`
attests the commit that is about to be made (pre-commit), `created` records
the object once it is born (post-commit); `record` does the same for an
existing commit (`--lot` attaches it to a work item), and `show` reads the
receipt, or nothing when it is unknown. A provenance receipt proves where a
change came from; it is never human authority (see the bench authority model
below).

`#4485`: `record --signed` attests a commit created outside a managed turn
(no local PID) with an owner-key approval over a canonical statement;
`statement` prints that statement and its digest. `#6873`: the signer must be
the owner in person — a holder that is an agent, the attested actor itself, or
a copy of the key registered under an agent is refused. `revoke` retires a
commit receipt for good (dated, attributed, reasoned; the receipt line stays
for audit): the merge gate then reads the commit as an unknown author. It
requires a bound identity (lease or session) **and** the corrector authority —
a declared orchestrator, design agent or auditor — or the owner at a terminal
(`--actor human:ID`). A bound agent without that role is refused before any
write.

## Bench authority model (Ed25519)

These commands are the bench's original authority model. In v1, a human's
authority is a receipt from ameesh-approve; an Ed25519 key kept on an agents'
host never counts as human authority, and only proves an agent's provenance.

```
ameesh key generate --out DIR [--name NAME] [--i-am-the-owner]
ameesh key register <agent> --public-key FILE [--role owner|agent] [--note N]
ameesh key show <agent> [--json] | key list [--json] | key revoke <agent>
ameesh approve --key KEY --action A --hash H [--kind K] [--decision approved|rejected]
               [--expires 24h] [--as AGENT] [--meta JSON]
ameesh approvals [--action A] [--hash H] [--limit N] [--json]
ameesh verify --action A --hash H [--consume] [--by BY] [--json]
```

## `ameesh-approve`

```
ameesh-approve serve [--config F] [--rp-id R] [--origin O]… [--public-url U]
                     [--bind 127.0.0.1] [--port 8765] [--token-file F]
                     [--state-dir D] [--proposals-dir D] [--level standard|eleve]
                     [--profile strict|compatible] [--tls-cert F --tls-key F]
ameesh-approve enroll-link --approver human:ID [--ttl S] [config options]
ameesh-approve gen-token [--token-file F]
```

- `serve` runs the service on the loopback interface: HTTP behind an HTTPS
  reverse proxy, or local TLS (`--tls-cert`, `--tls-key`: PEM files, private
  `0600` files of the service's user) behind a TLS-passthrough gateway; the
  certificate is reloaded when it changes and on `SIGHUP`. `--profile`:
  `strict` (default: RP ID = host of the single `https` origin) or
  `compatible` (local trials, explicit). `--origin` is an exact allowed origin,
  for example `https://approve.example.org` (repeatable).
- `enroll-link` creates a single-use enrolment link, to open **on the phone**;
  the passkey created becomes a **proposal** for the canon, active after a
  reviewed pull request.
- `gen-token` creates the service token (256 bits, file `0600`, never
  overwritten); default `AMEESH_APPROVE_TOKEN_FILE` or
  `~/.config/ameesh-approve/service-token`.

Run it under the service's Unix user, never the agents'. It reads the database
(trust registry, actions) with ameesh's configuration (`AMEESH_DSN`,
`AMEESH_SCHEMA`…).
