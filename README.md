# agent-mesh

A multi-harness agent mesh (Claude Code, Codex, DeepSeek Harness): a durable
mailbox on Postgres, one runner per machine, agent leases, readable threads,
actions behind a gate, and human approvals proved by passkey receipts.

Spec: [`MESH-SPEC.md`](MESH-SPEC.md). v0 (local, files, still in production):
`agent-mail.v0.py`, `nexlink-agent.v0.sh` — **not touched by v1**.

## ameesh v1

What v1 does (design: [`docs/design/specification.md`](docs/design/specification.md)):

* **canon** — an OKF git repository declares humans, hosts, agents and
  placements; ameesh reads it only at the merged canonical commit and syncs it
  into the registry of each host. An agent without a resolved human
  `responsible`, or placed against its host's policy, is never claimed;
* **runner** — one per host, leases, three harnesses (Claude Code, Codex,
  DeepSeek Harness) resumed on the same session, events and `ameesh attach`;
* **readable threads** — every message that goes through ameesh is appended in
  clear to a Markdown thread per project or lot;
* **actions behind a gate** — an `irreversible` or `costly` action (e.g. merging
  a PR with `git-merge`) runs only with a valid receipt bound to its digest,
  single use, with expiry; an unknown outcome is reconciled, never retried
  blindly;
* **human approval** — `ameesh-approve`, a separate service under its own Unix
  user, shows the action recomputed from the database and has the human sign
  it with a passkey on their phone; passkeys are enrolled by a canon PR. The
  former Ed25519 owner-key ceremony is abandoned
  ([0012](docs/design/decisions/0012-autorite-par-ameesh-approve.md)).

```
ameesh canon check | show | sync                  # canon → registry of this host
agent-runner [--once]  |  ameesh attach <agent>   # the host's runner; interactive takeover
ameesh role status [ROLE] [--json]                # elected roles: holder, epoch, ranked candidates (L165)
ameesh role canary [--json]                       # no-op gesture fenced by the lease epoch (L165/EP7)
ameesh mail send <agent> "<text>"                 # agent-mail, unchanged for the hooks
ameesh fil list | show <project> [<lot>]          # readable threads
ameesh conversation tail <agent> [--go] [--json]  # own journal, bounded: the seq of a go (#10071)
ameesh action propose | execute | reconcile …     # the gate
ameesh action describe [--json] | ameesh mcp actions   # typed operations, as CLI listing or MCP tools (#9650)
ameesh portfolio list | get | apply | order …    # roadmap projects and shared portfolios (#6884)
ameesh action request | fetch-receipt <id>        # ask ameesh-approve, attach the receipt
ameesh decisions [--all] [--for human:ID]         # what waits for a human, all projects
ameesh decide ask --lot <id> --question … --option a=…   # an agent asks the owner (L124)
ameesh decide <id> <option|"text"> [--key F]      # the owner answers (humans only)
ameesh chat                                       # the owner's own chat agent (L123)
ameesh receipt verify | authenticator list        # receipts, trust registry
ameesh review-class <files…|--diff REF>           # review class of a change (canon policy)
ameesh-approve serve | enroll-link | gen-token    # the approval service (own user)
ameesh approve-check [--json]                     # service and verifiers share RP ID/origins
ameesh progress [--json|--html F] [--since 24h]  # lots, agents, milestones, budget (docs/PROGRESS.md)
ameesh alerts [--follow] --json                   # long turn, idle with mail, dead runner, big session, stale lot
ameesh notify [--once|--dry-run] | --test human:ID # push alerts to the responsible human (desktop, ntfy, Slack)
ameesh restart <agent> --brief FILE|-             # stop the turn, forget the session, brief first
ameesh interrupt <agent> <message…>               # direct interruption (authorised senders only)
ameesh set <agent> tier=fast session_policy=par-lot|taille|jamais
ameesh cost turns | gauges | balance --json       # usage per turn, plan gauges history, paid-per-token balance
ameesh budget [set --per-hour X --per-day Y [--agent A] | unset …]  # mesh-wide paid-per-token caps, in the database, hot-reloaded
```

Operating agents (L26: session per lot, enriched `list --json`, alerts,
restart, balances — schemas): [`docs/EXPLOITATION.md`](docs/EXPLOITATION.md).
Durable host handoffs and adapter recovery: [`docs/HOST-HANDOFFS.md`](docs/HOST-HANDOFFS.md).

Demo — the whole scenario of the end-to-end test (`tests/test_bout_en_bout.py`),
commented, on a temporary database that is dropped afterwards (fictitious
organisation, fake harnesses, fake `gh`, software passkey):

```bash
scripts/demo-v1.sh
```

Switching the real site from v0: [`docs/BASCULE.md`](docs/BASCULE.md).
The "Ask about ameesh" bubble of the public site (a serverless function that
answers from the documentation only, with a spend cap and no conversation
kept): [`chatbot/README.md`](chatbot/README.md).
Hosting profile « cluster » (one persistent agent per Kubernetes pod, image,
example manifests, read-only supervisor role):
[`docs/profils/cluster.md`](docs/profils/cluster.md).
Hosting one team's ameesh-approve (own host, RP ID = that host, strict
profile, optional local TLS behind a TLS-passthrough gateway, database role):
[`docs/profils/heberger-ameesh-approve.md`](docs/profils/heberger-ameesh-approve.md).

## State — v1 points 1 to 5 are built (bench)

| v1 (spec §5) | State |
|---|---|
| 1. agent-mail on Postgres (`agent_registry`, `agent_mailbox`, migrations, LISTEN/NOTIFY, CLI compatible v0) | **done** — [`docs/V1-MAILBOX-RUNNER.md`](docs/V1-MAILBOX-RUNNER.md) |
| 2. one runner per machine, 3 harness adapters with session resume, leases, wake on NOTIFY | **done** — same document |
| 3. owner authority by Ed25519 signature, content- and expiry-bound; two key roles (`owner` = authority, `agent` = provenance only); approvals with single use | **done** on the bench — [`docs/V1-AUTORITE-MESH.md`](docs/V1-AUTORITE-MESH.md); **superseded** for human authority by ameesh-approve receipts (decision 0012), Ed25519 keys remain for agent provenance and tests |
| 4. `work_items` state machine (intake → build → qa → delivered, + blocked/waiting_human; development stages merged → promoted), loop bound, event ledger | **done**; the board stays in git |
| 5. `mesh list` observability | **done** — `agent-mesh list` / `show`, on `agent_mesh_overview` |

Nothing is wired to the real agents yet: v1 runs on a **test bench** (fake
harnesses, a local Postgres container). `~/.local/bin/agent-mail` and the v0
scripts are untouched. The switch is described step by step, with rollback, in
[`docs/BASCULE.md`](docs/BASCULE.md) — to be executed with the owner.

## Quickstart (bench)

```bash
scripts/pg-up.sh                    # container ameesh-pg, postgres:17, 127.0.0.1:55432
# several agents on one host: AMEESH_PG_NAME=<agent>-pgtest AMEESH_PG_PORT=…
# AMEESH_PG_DISPOSABLE=1 declares a lot bench disposable: housekeeping may reap
# its <name>-data volume after 24 h without a container (conservation by
# default; the shared ameesh-pg volume is never declared disposable). The
# volume then carries ameesh.lifetime=test and ameesh.bench=disposable; a
# *-pg-data base volume is never reaped, even labelled (#4560).
# (its volume is then <name>-data; a volume already mounted is refused)
# #3833: the bench is created with docker-init (--init) and a shell-free
# healthcheck (`exec pg_isready`): without them, a healthcheck killed at its
# 3 s timeout leaves an orphaned pg_isready that exits 2, and the postmaster
# (PID 1) reaps it as a dead backend and restarts the bench. A container
# created before this guard must be recreated once (docker stop/rm, then
# scripts/pg-up.sh); the volume and its data are kept.
# #7962: a new bench is born with bounded json logs (64m x 3); an existing
# container created without log-opts is capped by the user timer
# ameesh-pg-journal without stopping Postgres. See docs/AMEESH-PG.md.
export PYTHONPATH=src
# Aucun secret n'est codé dans le dépôt : le mot de passe du banc vient de
# PGPASSWORD ou de ~/.pgpass (mode 600) ; sinon donnez le DSN complet.
# scripts/test.sh crée des bases jetables (agent_mesh_test_*, #1992) : il
# dérive du profil une entrée éphémère (0600, supprimée à la sortie) pour les
# bases du banc (#2170) ; une entrée 127.0.0.1:55432:*:agent_mesh couvre aussi
# le banc si vous préférez.
export AMEESH_DSN=postgresql://agent_mesh@127.0.0.1:55432/agent_mesh

python3 -m ameesh migrate       # versioned migrations, idempotent
python3 -m ameesh doctor --notify-test

# register an agent pinned to this host, then run the machine's runner
python3 -m ameesh.runner register deepseek7 deepseek --cwd ~/src/acme
python3 -m ameesh.runner --max-turns 1

# talk to it
python3 -m ameesh mail send deepseek7 "ton lot a bougé"
python3 -m ameesh list            # mesh list: host, lease, unread, budget, key

# human approval: canon, gate, ameesh-approve and a software passkey, end to end
scripts/demo-v1.sh

# work items
python3 -m ameesh.mesh_cli work add --title "un lot" --app nexlink --assignee deepseek7
                                          # refused unless deepseek7 is wakeable (L37, decision 0030)
python3 -m ameesh.mesh_cli work assign 1 deepseek8   # reassign, same guard
python3 -m ameesh.mesh_cli work delegate 1 deepseek8 --within 30m
                                          # no turn on the lot by then: back to the delegator (L40)
python3 -m ameesh.mesh_cli work list      # + column DÉLAI (phase and age, R19)
python3 -m ameesh.mesh_cli work show 1    # milestones and durations: demande → gel → revue → fusion
```

Personal reminders use `ameesh work add --type follow-up --title "Check the answer"
--app <project> --assignee <avatar>`. An assignee can hold several follow-ups;
they stay personal and require no estimate, branch or development review.
Close them with `ameesh work close <id> --done` or `--abandoned`.

Lots of a project group under a subject: `ameesh work subject add pricing-v2
--title "Pricing v2" [--app <project>]` (idempotent on the slug), then
`ameesh work add --subject pricing-v2 …` or `ameesh work subject attach <id>
pricing-v2` for an existing lot. `ameesh work list --subject pricing-v2` (also
`--json`, and a WorkPackage card id) lists its lots; `work subject list [--open]`,
`show <slug>` and `close <slug>` manage the subjects.
A subject can adopt an existing GitHub issue as its epic (`work subject add
<slug> --title … --github owner/repo#N`, refused if the mesh's GitHub identity
cannot read it) or create one later (`work subject project <slug> --repo
owner/repo`). Its body gets a section between `<!-- ameesh:subject=<id> -->`
markers listing the lots and their state, rewritten by the GitHub projection;
text outside the markers is never touched. Closing the issue on GitHub closes
the subject (read by the GitHub watch of the repository).

A follow-up waiting on someone: `ameesh work wait <id> --on "Sébastien"
[--wake-in 2d]` (state `blocked`, who and since kept in its journal);
`ameesh work wait <id> --clear`, or any note, reopens it (a note arming a
wake, or an automatic note of the mechanics, keeps it waiting). One read lists an agent's open
follow-ups by subject, with `waiting_on`, `since`, `next_wake`, `subject` and
`issue_ref`: `ameesh work list --assignee <agent> --type follow-up --by-subject
[--json]` (follow-ups without a subject come last, under "sans sujet").

Repo-local wrappers: `bin/ameesh`, `bin/agent-mail`, `bin/agent-runner`, `bin/ameesh-approve`
(they only set `PYTHONPATH=src`; nothing is installed into `~/.local/bin`).

## Commands

`agent-mail` keeps the v0 interface — and the v0 hook JSON, byte for byte:

```
agent-mail send <dest> <texte…|-> [--from NOM] [--lot ID [--assign]] [--kind request|reply|notify|event] [--urgent]
               [--ack] [--cc NOM[,NOM…]]       # dest = name or "all"; L125: batched mail
                                               # (90 s), --urgent without delay, --ack and --cc without waking
                                               # --lot: thread label; hands over a free lot (L94
                                               # history, or --assign #964), never one held by an agent (#1066)
                                               # corps `-`: lu sur l'entrée standard, avec un heredoc
                                               # `<<'EOF'` (délimiteur entre apostrophes : rien n'est
                                               # interprété, une commande citée ne s'exécute pas, #3504)
agent-mail list                                # nom, outil, dernier signe de vie
                                               # (seen/wrote, hors exécuteur), non lus,
                                               # dossier, hôte, bail
agent-mail inbox [NOM]                         # non lus, sans les marquer lus
agent-mail whoami                              # identité liée (nom + source : runner, explicit,
                                               # session), jamais le dossier
agent-mail bind <NOM> --session ID --harness claude|codex|deepseek [--pid N]
                                               # lie une session externe (L41, décision 0030)
agent-mail bind --import FICHIER               # importe les liaisons du pont local
agent-mail unbind --session ID --harness H
agent-mail bindings [--all] [--json]
agent-mail alias <NOM> <DOSSIER> [CHANTIER]
agent-mail status "<travail en cours>"
agent-mail hook <claude|codex|deepseek>        # JSON identique à la v0
agent-mail statusline                          # barre d'état Claude Code
agent-mail migrate                             # migrations versionnées
agent-mail doctor [--notify-test]              # pilote, schéma, migrations, LISTEN/NOTIFY
```

Le **courrier est regroupé** (L125) : un agent au repos n'est réveillé qu'au
bout de `AMEESH_MAIL_BATCH` secondes (défaut 90, `ameesh set <agent>
mail_batch=…`) après l'arrivée du premier message, en un seul tour pour tout
ce qui est arrivé ; un message `--urgent` ou d'un humain réveille tout de
suite ; un accusé de réception (`--ack`, ou reconnu), une copie (`--cc`) et
une diffusion à « all » sont lus au tour suivant, sans réveil. Les
**événements** (`--kind event`) réveillent l'agent comme un message, mais un
lot d'événements n'en réveille qu'un par `AMEESH_EVENT_COALESCE` secondes
(défaut 120) ; `--urgent` perce le regroupement. Un `--urgent` venu d'un
expéditeur habilité (l'owner, un événement de CI vérifié en base, ou
`AMEESH_INTERRUPT_SENDERS` ; demain une capacité du canon)
**interrompt le tour en cours** : le harnais est arrêté, la consigne repart en
attente et le message passe en tête. La **rotation de session** (résumé de
reprise puis session neuve, seuil de taille **par harnais** compilé du canon —
`AMEESH_SESSION_MAX_TOKENS` en repli commun — et
`AMEESH_SESSION_MAX_TURN_SECONDS`) et l'**adoption d'un dossier de travail
déplacé** (`AMEESH_WORKTREE_ROOTS`) sont décrites dans
[`docs/V1-MAILBOX-RUNNER.md`](docs/V1-MAILBOX-RUNNER.md). Depuis L26, la
session tourne aussi **au changement de lot** (politique `par-lot`, défaut
`AMEESH_SESSION_POLICY` ; `taille` pour un orchestrateur, `jamais`), voir
[`docs/EXPLOITATION.md`](docs/EXPLOITATION.md). Quand un canon est
configuré, l'exécuteur lance `canon sync` au démarrage puis toutes les
`AMEESH_CANON_SYNC_INTERVAL` secondes (défaut 300) ; un échec ne l'arrête
jamais.

If Postgres is unreachable, the CLI falls back to the v0 file mailbox
(`~/.local/state/agent-mail`) with a readable warning on stderr; hooks fall back
silently and never fail the agent.

Every message (Postgres or file fallback) is also appended to a **readable
thread** (R12): one Markdown file per thread under `AMEESH_THREADS` (default
`~/.local/state/ameesh/fils/<project>/<lot or _projet>.md`). The project is the
sender's `chantier`, else the recipient's, else `AMEESH_PROJECT`, else
`default`; the lot is `--lot`. Each body is copied verbatim into a fenced code
block whose fence is longer than any backtick run it contains, so no line of a
message can become a heading, HTML or anything else in the rendered thread.
A thread write failure is reported on stderr and
never loses the message. Unreadable bodies (empty, JSON only, control/binary
characters, base64/hex blobs over 200 characters, even folded into lines or
spaced out) are refused;
`--allow-structured` is for tests and tools only.

```
ameesh fil list                                 # threads (index + local files)
ameesh fil show <projet> [<lot>] [--last N] [--meta]
ameesh fil tail <projet> [<lot>] [--last N]     # follow; Ctrl-C to exit
```

`agent-mesh` (observability, authority, work items):

```
ameesh modules [--json]                        # registre des modules disponibles
ameesh modules --active [--json]               # politiques de projet appliquées
ameesh module --list                           # fournisseurs de commandes
ameesh module dev review-class --help          # outillage de développement (alias conservé : ameesh review-class)
agent-mesh list [--json] | show <agent>
agent-mesh key generate --out DIR --i-am-the-owner     # bench / agent provenance keys
agent-mesh key register <agent> --public-key FICHIER [--role owner|agent] | key show|list|revoke <agent>
agent-mesh approve --key FICHIER --action A --hash H [--kind K] [--expires 48h]
agent-mesh approvals [--action A] [--hash H] | verify --action A --hash H [--consume]
agent-mesh work add|list|show|move|note|assign …
agent-mesh import-v0 | export-v0                       # v0 → Postgres and back
agent-mesh migrate | doctor [--notify-test]
```

The Ed25519 keys and `approve`/`verify` are the bench's authority model. In
v1 a human's authority is a receipt signed on their phone through
ameesh-approve and checked by the gate (`ameesh action`, `ameesh receipt`);
there is no owner-key ceremony any more, and an Ed25519 key kept on an agents'
host never counts as human authority — it only proves an agent's provenance.

### Canon (v1, lot L2)

The OKF canon declares members (`Member`, humans), hosts (`Host` + policy),
agents (`Agent`) and placements (`Placement`) — spec §4. ameesh reads only the
frontmatter, and only from the **approved source**: the git objects of the
merged canonical branch (`AMEESH_CANON_REF`, else the root member's `ref` in
`federation.yaml` as `origin/<ref>`, else `origin/main`). Uncommitted edits and
unpushed local commits are reported, never used. A directory that is not a git
repository is read only with `AMEESH_CANON_UNTRUSTED=1` (tests, prototypes), and
every finding and sync line is then tagged `[NON APPROUVÉ]`.

```
ameesh canon check [--host H] [--json] [--canon DIR] [--ref REV] [--fetch]   # exit 1 on any error
ameesh canon show  [--json] …                                     # cards read, and from which commit
ameesh canon sync  [--host H] [--json] …                          # canon → registry of host H
ameesh agent name  --role R [--project P …] [--json]              # next free <org>-<repo>-<role>-<seq>
ameesh agent spawn [name] --by <creator> --ttl 2h [--role R] [--project P …] [--cwd DIR] [--prompt TEXT]
ameesh agent move  NOM --to HOST [--keep-session] [--actor A] [--json]   # manual move of a `releve: hote` agent (#3299)
ameesh canon agent name|spawn …                                   # same commands, canonical place (L243, #468)
```

| Setting | Meaning |
|---|---|
| `AMEESH_CANON` (config `canon`) | root of the OKF bundle; members of `federation.yaml` present locally (`workspace_path`) are followed |
| `AMEESH_CANON_REF` (config `canon_ref`) | canonical revision to read (e.g. `origin/main`) |
| `AMEESH_CANONS` (config `canons`) | several canons on one host (L42): paths separated by `:` (config: list of `{"path", "ref", "untrusted"}`); the first is the default canon, each sync only touches its own agents and its own authenticators (L44: per-canon registry, journal and trusted `ref`; a receipt only counts for objects of the canon that declares the passkey) — see `docs/EXPLOITATION.md` |
| `AMEESH_CANON_UNTRUSTED=1` | allow a non-git canon (never by default) |
| `AMEESH_REQUIRE_RESPONSIBLE` (config `require_responsible`) | R14 in `claimable`: an agent without a resolved human `responsible` is not claimable. **Default: on when a canon is configured, off otherwise** (bench compatibility). `0`/`1` force it. Expired ephemeral agents are never claimable, whatever this setting. |

`canon sync` writes only **declarative** columns (`harness`, `host`, `cwd`,
`model`, `budget_usd`, `responsible`, `team`, `provider`, `credential_mode`,
`capabilities`, `canon_ref` = `<member>:<path>@<commit>`), never state columns
(lease, session, status, spend, prompt). `responsible` is written only when it
resolves to a unique human `Member` and the agent has no blocking error;
otherwise it is cleared (not claimable). An error tied to an agent blocks that
agent, one tied to a host blocks the agents placed there, any other error
(federation, unreadable profile card) blocks every agent of the host. An agent
removed from the canon is set `stopped`; if it is in a turn, sync only marks
`status_text` (nothing is killed) and the next sync stops it once the turn is
over. Agents registered by hand (no `canon_ref`) and ephemeral agents are left
alone. `agent spawn` creates an ephemeral agent whose `responsible` is copied
from its creator at creation (R14), with capabilities ⊆ `{read, propose}` (and
⊆ the creator's), a mandatory expiry (max 7 days, never beyond an ephemeral
creator's). Without a name it takes `--role`/`--project` and generates one from
`extensions.ameesh.naming` (`org`, `projects`, `roles` in `federation.yaml`),
the same generator as `ameesh agent name`; the harness never appears in a name,
and a number already attributed to a card or a registry row is never reused.
Two repos never share a segment and one repo keeps the same segment in every
canon; an unreadable configured canon refuses generation (its reservations are
unknown) rather than propose a name that may be taken.
A fictitious example canon lives in [`examples/canon/`](examples/canon/).

**Canon state, fail closed (§4.1).** Every `canon sync` records the canon's
status for the host in `canon_state`: `ok`, `invalid` (read, but an error
blocks the whole host: federation, unreadable profile card, `Host` card) or
`unreadable` (root missing, broken repository, revision not found, non-git
directory refused), with a diagnostic and the last valid commit. An unreadable
canon writes **only** that row. Agents governed by the canon (`canon_ref` set,
and ephemeral agents whose creator lineage leads to one) are claimable only
while their host's state is `ok`; no state means not claimable. Leases,
sessions and turns already running are never touched; agents registered by
hand are unaffected. The SQL condition is `registry.canon_claim_predicate_sql()`
(used by `claimable()` and `claim()`, to be reused by `attach`). `canon check`
prints the status for the host and the recorded state; `mesh list --json`
exposes `canon_governed`, `canon_status`, `canon_diagnostic`,
`canon_checked_ts` and `canon_claim_ok`.

**Governed placement (C4, lot L3).** The project's responsible human decides
where an agent runs (`Placement`), within the policy of the host's responsible
(`Host`). For every canon agent of the host, `canon sync` writes whether its
placement on *that* host is admitted (declarative columns `placement_ok`,
`placement_diagnostic`, `placement_ref`, migration 0022): refused when the host
policy rejects its harness, provider, model or credential mode, when it has no
placement on this host, when the placement is ambiguous or the `Host` card is
missing. The claim condition requires `placement_ok` for agents governed by
the canon; a refused, missing or not-yet-evaluated verdict closes new claims,
never a running lease. A verdict only holds for the profile it judged: every
verdict is written with `placement_profile`, the SQL function
`ameesh_placement_profile(host, harness, provider, model, credential_mode)` of
the evaluated values, and the claim condition also requires it to equal the
row's current profile. Any change made outside `canon sync` (`ameesh run
register` with another harness or on another machine, `import-v0`, manual SQL)
closes new claims until the next sync, without any trigger. Ephemeral agents
inherit their canon creator's verdict only when their own profile is the one
evaluated for that creator. Agents registered by hand are unaffected. ameesh
never moves an agent by itself:

```
ameesh placement check [--agent A] [--json] …   # read-only: current placements (admitted or
                                                # refused, and why), admissible hosts and modes;
                                                # exit 1 if a placement is refused
```

`canon check` lists the host's placements (admitted or refused) and the
registry verdicts whose profile diverged since evaluation, `canon sync`
reports each agent's verdict, and `mesh list --json` exposes `placement_ok`,
`placement_diagnostic`, `placement_ref`, `placement_profile` (evaluated),
`placement_profile_current` and `placement_profile_ok`.

**Account holders (#9746, point 3 of manaty/ameesh#7022).** A `Host` card
may name the human holder of each plan account used on that host. This block
is the only proof accepted for an avatar's `full_harness: true` (the host's
own `accounts` configuration is writable by the agents' Unix user and never
counts); it lands through a reviewed PR on the canon that owns the `Host`
card, by that canon's own process:

```yaml
type: Host
title: <host of the avatar>
account_holders:            # {harness: {account: human:<id>}}
  claude:
    <account>: human:<id>   # the account name the avatar's sessions use
```

The holder must be a human `Member` of the same canon and must equal the
avatar card's `responsible`; it is never inferred from a name. A missing
block, another holder or an untrusted canon refuses the full harness
(`avatar-full-harness-unauthorized`); a malformed block declares no holder
at all (`host-account-holders-invalid`). Details: spec, "Owner's full
harness".

`agent-runner`:

```
agent-runner [--host H] [--runner-id ID] [--agents a,b] [--once [--wait S]]
             [--dry-run] [--max-turns N] [--lease-ttl S] [--poll S] [--migrate]
agent-runner register <nom> <claude|codex|deepseek> [--cwd DIR] [--prompt TEXTE]
             [--session ID] [--chantier C] [--model M] [--budget USD]
agent-runner stop <nom>
ameesh attach <agent> [--wait] [--ttl S] [--max 2h]  # bounded native session (L82)
```

`attach` is for native harness features such as login, settings and debugging.
The runner finishes its turn (`--wait`), puts the resident to sleep, then
hands over the lease. With `--wait`, a transient admission reason — a `lost`
host republishing its readings, a `returning` host, a stale canon sync — is
also waited for up to `--max`, printing what it waits for on stderr
(`waiting: ...`) without writing into the TUI. A definitive reason
(`draining`, a live release fence, a retired or expired-ephemeral agent, a
missing responsible, a refused placement...) refuses immediately and names the
`agent observe` admission reason; an unknown reason keeps the historical
generic refusal. Refusal at `--max` cites the reason and expected recovery.
A second attach is refused. Closing the native session
returns the lease; pending inputs wake the resident on the same session.
A harness that declares no interactive session is refused before the lease is
taken — DeepSeek/dsh is headless-only (`dsh --profile agent` requires a task),
so `ameesh attach` and `ameesh chat` are unavailable for it (#2706).
The interactive session ends after two hours by default; `--max 30m` or
`--max 4h` changes that limit. A notice precedes expiry (exit code 124), and
inputs waiting more than ten minutes produce an alert without being consumed.
`adopt` and an unleased `resume` refuse a session still open in another
process or modified in the last minute: close it and let its journal settle.
The existing audited `adopt --force` override remains available.

### Automatic packet train (#2446)

The #1467 train engine is assembled from the host configuration's `train`
key and started by the runner only on the designated host. Two explicit
modes exist: `shadow` (the plan the train would compose at each compiled
packet cutoff is published under `$AMEESH_STATE/trains/shadow/` and compared
with the composer's landed manifest; nothing is reserved, pushed or merged)
and `active` (compose, push `integration/train-*`, wait for the single packet
CI and promote on green). A `train-service` lease in `merge_locks` ensures one
host executes the service. Absent configuration means no service; a missing
or unknown piece refuses by name, never by a fallback. Configuration, the
named refusals, the proof and the rollback are described in
[`docs/operations/service-train.md`](docs/operations/service-train.md).

### Daily version watch (#3264 A)

`ameesh veille scan` watches the harness and model versions of the mesh. It
reads each host's installed version (`harness_versions`, probed by the runners
and by the command itself), the published versions (npm `dist-tags` and
`time`, or GitHub releases), the models served by the provider and the model
id actually billed in `turn_costs.model`. Stable and rc releases are watched;
alpha, beta and other pre-releases are ignored. A published version newer than
the newest installed one opens **one** evaluation lot per harness, priority 2,
or priority 1 when the changelog carries an explicit vendor recommendation
("version X or later"). A later publication updates that lot in place; a lot
whose evaluated version is already merged, promoted or closed is not reopened.

Everything comes from the host configuration, never from a client name:

```json
{"veille": {
  "app": "<project>",
  "estimate": "6h",
  "host": "<host that reconciles the lots>",
  "sources": [
    {"harness": "<descriptor id>", "npm": "<@org/package>",
     "changelog": "https://…", "provider": "<discovery source>"}
  ]}}
```

`npm` and `releases` (`owner/repo`) are alternatives; `provider` is optional
and must be a model-list source of `ameesh.discovery` (`anthropic`, `openai`,
`deepseek`). Without `host`, every host reconciles, serialized by a database
advisory lock per harness. Each host installs the daily
`deploy/systemd/ameesh-veille.timer`; `ameesh doctor` warns when a host
declares `veille.sources` without an active timer. The specification is
issue #3264 (spec PR manaty/ameesh#3265).

## Language choice

**Python 3 (stdlib) + `psycopg`, with the `psql` binary as a fallback.**
Justified in [`docs/V1-MAILBOX-RUNNER.md`](docs/V1-MAILBOX-RUNNER.md):
v0 is Python (same alias/identity/hook semantics, one runtime, no second
toolchain), the stdlib already covers JSON/subprocess/sockets/threads, and Node
has no stdlib Postgres client. Since L61, `psycopg[binary]` is a package
dependency (`pip install` brings it): the `psql` fallback opens one subprocess
and one TLS connection per query — ~1.5 s each against a remote database —
so it stays a fallback (psycopg missing or without libpq), and `ameesh doctor`
warns when it serves a remote database. Round trips and connection cost
against a remote database: [`docs/EXPLOITATION.md`](docs/EXPLOITATION.md),
section « Base distante ».

Install (or upgrade an existing install, which also pulls psycopg):

```bash
uv tool install "git+https://github.com/manaty/ameesh@main"   # or a pinned tag/commit
ameesh doctor          # driver, schema, and — for a remote database — latency
```

The older venv route still works:
`python3 -m venv ~/.local/share/ameesh/venv && ~/.local/share/ameesh/venv/bin/pip install -e <path to your ameesh clone>`.
Platform state and upgrades: [`site/docs/guides/install.md`](site/docs/guides/install.md).

## Tests

```bash
scripts/test.sh                      # starts the container, runs the suite twice
scripts/test.sh tests.test_runner    # one module
scripts/test.sh tests.test_runner tests.test_mail   # several modules
scripts/test.sh -p 'test_runner*.py'  # discovery by filename
scripts/test.sh -k 'test_stop'        # discovery filtered by test name
scripts/test.sh tests.test_bout_en_bout   # the v1 end-to-end test (spec §13)
scripts/test-parallele.sh -n 4       # N parallel parts per driver, one throwaway Postgres container each
```

CI splits the suite the same way (`scripts/test-parts.py`, by module, balanced
on the measured durations of `tests/parts/durees.json`): on a lot pull request,
`psycopg` runs the impacted modules and the contract list
(`tests/parts/toujours.txt`, L1211) in one to four parts, and `psql` the driver
modules of `tests/parts/pilote-psql.txt` among them, in one to three parts so
that each one stays under the job cap on the shared self-hosted hosts (#947);
the full suite (4 `psycopg` parts, 6 `psql` parts) runs on pushes to `main`,
`release/*` and `integration/*` (§12), and on any pull request whose source or
target is one of those branches (a release PR keeps the full suite under both
drivers, without the version/documentation fast lanes or the psql pilot list).
The `tests` job aggregates the parts.
Each part streams its results, one JSON line per test (`--flow`, schema
`ameesh-test-event/1`), published as the `flux-<driver>-<part>` artifact and in
the job summary (`scripts/ci-flow.py summary`). A `plan` job reads the measured
test → code map once per run (`scripts/test-plan.py`, L161f) and every part
runs from that plan: on `main`, the test modules impacted by the change
(changed code blocks, data files, directories, tables) run first, nothing is
skipped; on a lot branch, only the impacted modules and the contract run, and
any doubt (map missing or stale, an unsure selection, a changed block without a
test, test infrastructure, a file removed outside documentation) falls back to
the full suite. The workflow passes the source and target branches
(`--base-ref`, `--head-ref`) so the plan can tell a lot PR from a release one.

158 tests against the local container, run twice (`psql`, then `psycopg` with
`cryptography`): migrations and immutability, mailbox and LISTEN/NOTIFY round
trips, lease races on 2 and 4 concurrent connections, **two runner processes
competing for the same lease**, lease expiry takeover, fencing of a stale
runner, notification waking a runner in service mode, the three adapters (argv +
session resume, via fake harness binaries that never call the real CLIs), v0
hook-JSON equality, the file fallback, RFC 8032 vectors, **OpenSSL cross-check**
of the Ed25519 implementation, signed/unsigned/tampered/expired messages,
approval single use, `mesh list`, the work_items state machine and its loop
bound, v0 import/export, and the codex3 verdict probes: two key roles
(owner/agent), signed expiry and creation time bound to the row, nonce-based
single-use approvals, live-lease checks in renew/begin_turn/take_pending_prompt,
heartbeat stopping the harness on DB failure, durable `current_prompt`, and the
hook marking mail delivered only after a successful write, heartbeat waking at
the lease deadline, SIGTERM→SIGKILL escalation, prompt restored after a failed
or killed turn, the consumed-nonce ledger backfilled on upgrade (0007), and a
statement timeout (server and client) and a renewal call abandoned at the lease
deadline, process-group termination with SIGKILL on lease loss (even after the
parent dies), the merge of two prompts when a turn is restored, and a
lease-bound agent-mail identity that is never derived from the working
directory, and a renewal budget with no floor once the lease deadline has
passed.

## Layout

```
src/ameesh/
  cli.py          agent-mail (v0-compatible)
  runner.py       agent-runner: leases, turns, NOTIFY wake, CLI
  adapters.py     claude / codex / deepseek command lines and JSONL readers
  db.py           psycopg or psql; LISTEN/NOTIFY; JSON row marshalling
  registry.py     agent_registry: presence, leases, prompts, budget
  mail.py         agent_mailbox: send, unread, deliver, history
  fil.py          readable threads: Transport, file transport, index, ameesh fil
  migrations.py   NNNN_name.sql, checksummed, advisory-locked
  migrations/     0001_init.sql … 0009_threads.sql, 0011_receipts.sql, 0013_work_item_milestones.sql,
                  0014_cost.sql, 0022_placement.sql (numéros réservés : 0010, 0012, 0015–0021)
  review.py       politique de revue par classe de risque (canon) ; ameesh review-class
  mesh_cli.py     agent-mesh: mesh list, keys, approvals, work items, review-class, import/export v0
  authority.py    Ed25519 proofs bound to content and expiry; approvals
  signing.py      Ed25519 (pure RFC 8032 + optional cryptography/nacl), key files
  jcs.py          RFC 8785 canonical JSON (receipt challenges, action digests)
  p256.py         ECDSA P-256 / ES256, verification only (pure Python)
  cose.py         minimal CBOR, COSE_Key public keys (EC2 P-256, OKP Ed25519)
  receipts.py     ameesh-receipt/1 approval receipts, authenticators, standing grants
  receipts_cli.py ameesh receipt verify, ameesh authenticator list
  approve_client.py ameesh-approve service client (POST /requests, GET /receipts/<id>)
  work.py         work_items state machine, loop bound, event ledger
  canon.py        OKF canon: git-object reading, minimal YAML, profile, validation,
                  placement_violations (host policy)
  canon_sync.py   canon → registry (declarative columns), ephemeral agents
  placement.py    governed placement (C4): verdict per agent and host, admissible hosts
  canon_cli.py    ameesh canon check|show|sync, ameesh agent spawn
  backend.py      Postgres backend + v0 file fallback
  identity.py     v0 alias/name resolution (shared aliases.tsv)
tests/            unittest suite, fakebin/ fake harnesses and gh, webauthn_soft.py and
                  banc_v1.py (software passkey and canon PR: tests and demo only)
scripts/          pg-up.sh, pgpass-banc.py, test.sh, demo-v1.sh
```

## License

ameesh is released under **AGPL-3.0-only**. The full, unmodified GNU Affero
General Public License v3 text is in [`LICENSE`](LICENSE); it covers every file
of this repository, including the SQL migrations (they carry no per-file header,
because their sha256 is recorded in the database schema) and the test fixtures.
External contributions require a contribution agreement (CLA).
