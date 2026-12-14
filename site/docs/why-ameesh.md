# ameesh and the harness: who does what

A **harness** is the program that runs one AI coding agent: Claude Code,
Codex or DeepSeek Harness. It gives a model a terminal, tools and a session,
and it does that job well. A harness is built around one agent, in one
session, in one terminal, with one vendor's models.

**ameesh** is the team layer around harnesses. It does not replace them and
it does not run a model itself: every turn of every agent is still executed
by the agent's own harness. ameesh adds what a team needs once there are
several agents, several machines, several vendors and several humans: who may
run where, who answers for each agent, how agents talk to each other, what
the work is, what it costs, and which actions need a human signature.

This page compares the two, dimension by dimension, and then says what ameesh
deliberately does not do and when you do not need it.

## Side by side

A *turn* is one run of the harness on the messages waiting for an agent. A
*lot* is a unit of work (a work item). The *canon* is the git repository that
declares the team. Each row links to the page that describes the mechanism.

| Dimension | With a harness alone | With ameesh |
|---|---|---|
| **Several agents talking to each other** | Each session is on its own. Passing work from one agent to another means a human copies text between terminals. | Every agent has a durable mailbox in a database. `ameesh mail send` reaches an agent whether it is running or not; the runner wakes it. See [Runner and leases](concepts/runner-and-leases.md). |
| **Sessions that survive the terminal** | The session lives as long as the terminal and the machine do. After a restart, a human reopens it. | One runner per host claims agents under exclusive leases, runs their turns and resumes the same session at the next message. A stopped or dead agent is restarted with `ameesh resume`; an interactive session can be handed to the runner with `ameesh adopt`. See [Sessions](concepts/sessions.md). |
| **Several vendors, cross-vendor review** | One vendor per harness. A second opinion from another vendor's model is a manual step. | Agents on Claude Code, Codex and DeepSeek Harness share the same mailbox, lots and threads. The canon can require that a change is reviewed by a model family other than the author's. See [Review classes](guides/review-classes.md). |
| **Who is accountable** | Whoever opened the terminal, implicitly. | Every agent card names a **responsible human**. An agent without one, or placed on a host whose policy refuses it, does not run. See [Members, agents, hosts, placements](concepts/members-agents-hosts.md). |
| **Irreversible or costly actions** | The harness asks for permission in the terminal; an unattended agent either has the permission or does not. | Effects on the outside world are recorded *actions*. Irreversible or costly ones wait at a gate until a human signs a receipt for that exact action with a passkey, on their own device. See [Actions and the gate](concepts/actions-and-gate.md) and [Receipts and ameesh-approve](concepts/receipts-and-approve.md). |
| **Cost** | The vendor's usage page, per account. | Usage is recorded per turn, per agent and per lot (`ameesh cost`). Budget caps pause pay-per-token agents, subscription plan gauges are read at the source, a billing account can carry a daily envelope, and an agent switches to another declared account when one is exhausted or blocked. See [Budgets and cost](concepts/budgets.md). |
| **Work tracking** | A prompt, and the conversation that follows. | Work is held in lots with a lifecycle (requested, in progress, to validate, validated, delivered), an assignee, estimates and milestones. A lot is frozen at a commit, reviewed, and merged only through a merge gate. See [Work lifecycle](concepts/work-lifecycle.md) and [Releases and staging](guides/releases-and-staging.md). |
| **Auditability** | The session transcript, on the machine where it ran. | Every message that goes through ameesh is appended, verbatim, to a Markdown thread per project or lot (`ameesh fil`), and transitions, turns, costs and decisions go to an event log (`ameesh events`). See [Readable threads](concepts/threads.md). |
| **Operations** | Out of scope: one terminal on one machine. | Hosts are declared, measured and held or drained on purpose (`ameesh hosts`, `ameesh host drain`); placements decide which agent may run where; releases are cut from merged work and deployed to a staging environment; a report compares what each host really runs with the active release (`ameesh staging-components`). See [Operate agents](guides/operate-agents.md) and [Deployed components](concepts/deployed-components.md). |

## What ameesh deliberately does not do

- **It is not a model and not a harness.** ameesh calls the harness binary of
  each agent (`claude`, `codex`, `dsh`) and reads its output. The quality of a
  turn is the harness's and the model's.
- **It is not a sandbox.** In the local profile, agents share ameesh's Unix
  user. The gate protects against mistakes and prompt injection **when an
  action goes through it**; it does not stop a malicious agent that shares
  that user. Installed Python modules run as trusted code in the ameesh
  process. The [Security model](security.md) states these limits in full.
- **It does not hold authority.** No text carries authority, whether it comes
  from an agent or claims to come from a human. An approval is a signature
  over the digest of one action; the signing key stays in the human's
  authenticator, out of the agents' reach.
- **It does not store secrets.** API keys and subscription tokens stay in the
  host's keychain or secret manager: never in the canon, never in the
  database. See [Concepts](concepts/index.md).
- **It does not see what happens outside it.** Threads contain the messages
  that go through ameesh. A conversation held directly in a harness terminal,
  or a message sent through another channel, is not recorded.
- **It does not replace git or your forge.** Branches, commits, reviews and
  pull requests stay where they are; ameesh reads the canon at its merged
  commit and writes to it only by proposal.

## When you do not need ameesh

A harness alone is the right tool when all of these are true:

- one developer works with one agent, in a session they watch;
- the agent does not need to hand work to another agent or another vendor;
- nothing the agent does is irreversible or costly without you seeing it
  first in the terminal;
- you do not need to account for cost per task or share a plan between
  agents.

ameesh starts to pay for its setup — a database, a canon, a runner per host —
when agents run unattended, when more than one human answers for them, or
when an action must be provably approved by a person.

## Next

- Run the bench scenario: [Getting started](getting-started.md).
- Read the model: [Concepts](concepts/index.md).
- See what changed recently: [What changed since 2.0](releases/since-2.0.md).
