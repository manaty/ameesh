# Project readiness and dispatch plan

`ameesh work plan --project acme [--json]` reads the current project backlog.
It lists every open bug and evolution, its planned dates and each reason it is
waiting. Improvement-backlog items are not part of this plan: they stay in
their own queue, taken by priority, score and age (L119).
`ameesh work plan <id> --start … --estimate …` keeps its existing meaning;
project mode is read-only and cannot be combined with those edits.

The plan and automatic dispatch use the same readiness checks: a lot must be
unassigned in intake (or returned to the queue from build), have an accepted
spec, no unfinished prerequisite, no open `conflicts_with` peer, no pending
decision, no active pilot hold, no future planned start and no reservation for
an external executor or human/production capability. Intake lots whose footprint
overlaps an occupying lot also wait (#4173). A conflict decision alone
does not close the peer or remove the conflict link.

A dispatchable bug puts its project in the bug phase. Enhancements wait until
no bug is dispatchable. Bugs awaiting a human, review or deployment do not
block enhancements. During dispatch, the bug phase is evaluated for each agent
with its capabilities, review eligibility and working directory. If that agent
can take no ready bug, it may take an enhancement; the other agents retain
their own candidate lists. The assignment transaction repeats these checks,
including for a bug that appeared after selection. The read-only CLI shows
project readiness before these agent-specific checks.
Every dispatch rechecks the plan; a new bug preempts at
the next dispatch without interrupting assigned work. Priorities, planned
start/end/delivery dates, age and lot number order available lots; unfinished
dependencies precede their dependants in the waiting list. Dates are the same
stored planned dates that `work schedule` maintains. Reads recompute the plan
from current state, links, decisions, dates and acceptance evidence; no cached
plan requires invalidation.

Projects may supply a spec acceptance rule in the host configuration:

```json
{
  "project_planning": {
    "acme": {
      "spec_acceptance": {
        "mode": "marker",
        "field": "body",
        "value": "Spec: accepted"
      }
    }
  }
}
```

`marker` requires the literal value in the lot's `body` or `source`. A project
adapter can import its acceptance evidence there; dispatch never calls a
remote service or executes configuration. Invalid rules retain the lot with
an explanation. Existing projects without a rule preserve acceptance at intake;
this can also be declared explicitly as `{"mode": "intake"}`. A marker rule
applies to bugs and enhancements. Configure the same rule on each dispatcher
host of a project.

## Validation deadlines and authority (#4256)

Every new `ameesh decide ask` request has a deadline: one business day at the
same local time in the recipient's timezone, skipping Saturday and Sunday,
unless `--by` supplies an explicit instant. Its notification includes the
local deadline, timezone, lot's issue and every repeated `--issue URL`.
`--domain ready`, `--domain priority`, or an adapter-defined domain selects
an ordered authority route from the project's configuration, for example:

```json
{"project_planning":{"acme":{"validations":{
  "owner":"human:owner", "owner_timezone":"Europe/Paris",
  "domains":{"ready":[
    {"human":"human:validator","timezone":"Asia/Manila"},
    {"human":"human:product","timezone":"Europe/Paris","after":"4h"},
    {"human":"human:owner","timezone":"Europe/Paris","after":"1d"}
  ]}
}}}}
```

The adapter supplies these identities from its authority directory; ameesh
contains no customer-specific role or person. The first entry is solicited.
A domain without an explicit route keeps the ordinary decision recipient
resolved from the requester/lot; configuring the escalation owner does not
redirect that request. Its timezone defaults to `validations.timezone` (UTC
when omitted); a recipient matching `validations.owner` uses
`owner_timezone`. Explicit domain entries may provide their own timezone.
Each step has its own deadline: the previous deadline plus the entry's
`after` duration, or one business day in that entry's timezone when `after`
is omitted. The first entry cannot carry `after`; its deadline comes from
`--by` or the one-business-day default. A route holds at most 10 steps, with
no duplicate identity and no unreadable timezone; an invalid route refuses
the request before anything is written.
At expiry, the runner escalates exactly one step to the next entry. It never
skips an entry, even when the next deadline has already passed: the next
sweep advances one more step. A route of one step keeps the historical
behaviour: the configured owner names a substitute, or is reminded to do so
when they already are the validator. A route of two or more steps is exactly
those steps and stops after the last one. A response before expiry cancels
the following steps. A validator can still answer after escalation; the first
authorized response remains the winner. When another solicited human wins the
row-lock race, the loser's answer is kept as one typed contradictory follow-up
even if the loser's own deadline is still ahead; a conflicting re-answer by
the winner themself before their deadline remains a duplicate refusal. A
contradictory late response opens a new decision linked as `contradicts`,
without replacing the recorded winner.

The factual record includes the request time, each step's deadline, default
application, escalation, responder and late responses. Each escalation also
records a request under the next validator's identity, with the solicitation
time and deadline, so the owner can query that person's history. It is kept
outside public work notes and threads. Public decision views expose only
`validation.status` (`escalated`, `needs_substitute`), `validation.step` and
`validation.steps`, never the private audit or authority snapshot. History by
person requires a non-agent human session and possession of a registered, live
owner key:

```sh
ameesh decide validation-history --person human:validator --as owner --key /path/to/owner.key
```

The private history operations are absent from the mediated executor API.
Existing requests are unchanged; new requests require migration 0515 before
executors are restarted. Bare times supplied to `--by` retain the CLI's local
host-time interpretation; the resulting instant is announced in the
recipient's configured timezone. A route without a timezone uses UTC.

### External evidence (#9833)

A request may be closed by a strict, read-only GitHub predicate instead of a
mesh answer. The project's owner-controlled configuration opts in and names,
per validation domain, the personal GitHub logins of the route humans, the
labels and comment markers it admits, and the logins it refuses as
shared/agent accounts:

```json
{"validations":{"external_evidence":{
  "enabled":true, "repos":["acme/web"], "shared_logins":["shared-agent"],
  "domains":{"ready":{
    "labels":["ready","approved"], "markers":["Approved"],
    "identities":{"gh-tpm":"human:tpm","gh-owner":"human:owner"}}}}}}
```

A domain without a configured route, a login listed as shared, a mapping to a
human outside the route, and a label or comment marker the domain does not
admit are refused. `external_evidence: true` (an anonymous mode) is refused.
`shared_logins` is mandatory: the project names its agent/shared-token
account, or declares an empty list. The request then carries one predicate:

```json
{"connector":"github","kind":"label","repo":"acme/web","issue":42,
 "label":"ready","option":"a"}
```

The predicate must watch the work item's own `issue_ref` (repository
case-insensitive); another repository or issue, or a missing `issue_ref`, is
refused at filing. `kind: "label"` is true only when the label is present and
the actor of its latest label event is a configured personal login of a human
actually solicited for this decision; `kind: "comment"` matches a whole line
of a comment by such a human. The proof must postdate the request: the label
event or comment `created_at` (and an edited comment's `updated_at`) at or
after the decision's `created_ts`; a missing or unreadable timestamp is not
evidence. It must also postdate the instant that human was **solicited**: the
routing snapshot keeps each step's request time, so a validator who only
reaches the route at escalation cannot prove the decision with something
written earlier, at the late probe as well. An old label still applied, an old
approval comment, or a future step's comment written for another reason
therefore cannot close a new decision. There is no requester-supplied `author`.
The optional `option` names the request option the proof closes; without it
the closure is free text. Unknown fields, control characters, arbitrary URLs,
code and regular expressions are refused, and the predicate has no field for a
credential: the connector reads through `ameesh github read` and the host's
shared cache. Signature-required requests always refuse external evidence.

The runner sweep evaluates pending predicates. A true proof closes the
request once, under the same row lock as an answer, with the evidence URL, the
acting login and the configured route human in the answer; the validator need
not be enrolled in the mesh. The predicate and its proof URL are
project-visible; the private audit keeps the predicate digest, evaluator and
result, and never a secret or a comment body. A false or unavailable read
changes nothing. A proof observed in the race after a human closure is
journaled if it agrees; after that race, closures whose recorded option
differs from the predicate's mapped option are watched without an end date,
with one probe per day, and a true proof leaves the original answer immutable
while one typed follow-up decision is opened and linked as `contradicts`. A
withdrawn decision is not probed. If the follow-up cannot be opened, the
pending contradiction is journaled and retried.
