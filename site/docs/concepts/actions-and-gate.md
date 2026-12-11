# Actions and the gate

An **action** is an effect on the outside world: merging a pull request,
sending something, spending money. In ameesh, such an effect is not a command
an agent runs directly; it is a **recorded action** that goes through a
**gate**.

## The model

Each action has a stable id (`act_` + 26 characters), a project, an optional
work item, who proposed it, a **connector** and an **operation**, a **target**
(the account or object affected), canonical JSON **arguments**, an optional
**amount** and currency, and a **class**:

| Class | Receipt required by default |
|---|---|
| `read` | no |
| `reversible` | no |
| `irreversible` | **yes** |
| `costly` | **yes** |

`--class` can raise a connector's class, never lower it.

The **digest** of an action is what a human signs:

```
SHA-256("ameesh-action/1\0" || JCS({action_id, project, connector, operation,
                                     target, args, amount, currency, policy_version}))
```

(JCS is RFC 8785 canonical JSON.) Every state transition writes an event and an
entry in the project's [readable thread](threads.md).

## The protocol

```
proposed ──receipt──► approved ──written before the call──► launched ──► confirmed
    │                                                           │    └──► failed
    └──► cancelled                                              └──► unknown ──reconcile──► confirmed | failed | human decision
```

1. **`proposed` → `approved`** only with a valid receipt whose digest is the
   action's digest, or a bounded standing approval that covers it.
2. **`approved` → `launched`** is written and committed **before** the external
   call. In the same transaction the receipt's nonce is consumed (single use),
   or the amount is reserved on the standing grant.
3. The call passes the **idempotency key = `action_id`** to the connector.
4. A certain result gives `confirmed` or `failed`. No result (cut, timeout)
   gives **`unknown`**.
5. **`unknown` is never retried automatically.** If the connector guarantees
   deduplication, a new attempt of the same action is allowed (new receipt,
   same `action_id`). Otherwise `ameesh action reconcile` asks the connector
   what happened; if it cannot tell, the action waits for a human. Only a
   signed human decision that **assumes the duplicate** creates a new action
   (`replaces` = the old one).

## Connectors in v1

| Connector | What it does | Deduplication |
|---|---|---|
| `shell-noop` | writes a file, idempotent by key (tests and demonstration) | guaranteed |
| `git-merge` | merges a GitHub pull request with `gh`; reconciles from the pull request's state | none |

## Typed operations and the MCP front door

Since v1.83 a module can type the operations of its action connectors. Next to
`ACTION_CONNECTORS`, it declares one `ACTION_SCHEMAS` entry per connector and
operation. Each entry has a JSON Schema for the args, a target pattern
(`mailbox:{to}`, or a declarative join of several args), the class the module
recommends and a one-line description. The canon's `action_classes` stays
authoritative: an operation is *admitted* for a project only when the canon
gives it a class, and the canon class wins over the module's. A schema that uses
a JSON Schema keyword outside the supported subset refuses the module at
discovery, so validation is never silently weaker than what the module wrote.

`ameesh action describe [<connector> [<operation>]] [--project P] [--json]`
lists the admitted operations of a project: canon and module class, the MCP tool
name, the description, the target pattern and the args schema. An untyped
operation is listed as such (explicit `--target`, free-form `--args`), and a
`costly` one says that an amount and a currency are required.

`ameesh mcp actions [--project P]` is a stdio MCP server with one tool per
admitted operation, named `<connector>__<operation>` (`example-mail` + `send` →
`example_mail__send`; a name that would not be reversible or would exceed 64
characters becomes a hashed one). An agent card declares it as
`mcp:ameesh-actions`; it is built in, so no `.mcp.json` entry is needed, and
the tools are allowed by exact name. A tool call never goes around the gate. It
does what `action propose`, `action approve --standing` and `action execute` do,
in that order:

1. validate the input; an invalid call is refused before anything is recorded;
2. derive the target from the args (typed) or take it from the call (untyped);
3. propose the action as the calling agent;
4. look for a covering standing approval; without one the tool returns
   `needs_ok` with the action id, the exact `accord_go` line (`go <action_id>`)
   and the action stays `proposed` until a human signs a receipt;
5. execute it: `confirmed`, `failed` or `unknown`, as with `action execute`.

A `costly` tool requires `amount` (minor units) and `currency`; for a typed
operation the module's args move under `args`, so its schema stays exactly as
declared.

An uncovered proposal also carries its `accord_go` from `action propose`,
`action show` and, for a gated operation, the grant line from
`action describe` (`go <connector> <operation> mandat`). The line contains only
references admitted by the closed go grammar; the human still writes it in
their own journal, and `ameesh conversation tail <agent> --go` finds the `seq`
of a go already written.

## Commands

```bash
ameesh action propose --connector git-merge --operation merge --project acme-web \
    --target acme/acme-web#7 --args '{"method": "squash"}' --approver human:alice
ameesh action execute <id>          # refused with [receipt_required] until approved
ameesh action request <id> --approver human:alice   # ask ameesh-approve; link written to the thread
ameesh action fetch-receipt <id>    # fetch, verify and attach the signed receipt
ameesh action execute <id>          # runs once; replaying the receipt fails
ameesh action reconcile <id>        # after an unknown outcome
ameesh action show|list|cancel|retry|replace|recover …
ameesh decisions [--for human:ID]   # what waits for a human: approvals, unknown outcomes
```

Exit codes used by the demo: `execute` returns **1** when refused (no receipt,
already consumed) and **4** when the outcome is unknown; `fetch-receipt`
returns **5** while the receipt is not signed yet.

!!! warning "What the gate protects against"
    The gate protects against **mistakes and prompt injection**: an agent that
    is told to merge cannot do it through ameesh without a human's receipt. It
    does **not** protect against a malicious agent that shares the Unix user of
    ameesh: such an agent can read business credentials, modify ameesh or its
    database. See the [Security model](../security.md).
