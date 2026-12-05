# Decision deadlines: ordered N-step routes and closure on external evidence

#9833 / [manaty/ameesh#7131](https://github.com/manaty/ameesh/issues/7131).
Owner request relayed through the project adapter; implementation lot in
ameesh.

## Problem

The validation deadlines of #4256/#3246 escalate **one** step and require the
validator to answer inside ameesh under a mesh identity. TPK's validation
asks escalate in three steps (TPM → PO → owner, PO → ops lead → owner), and
their validators answer on GitHub with a `ready` label or an approval comment.
IMA therefore keeps these deadlines in its own state instead of migrating them
onto ameesh.

Two capabilities are missing: an ordered route of N steps, each with its own
deadline, and a closure driven by an external proof whose author need not be
enrolled as a mesh person.

## Decisions

### 1. The route is the ordered list, deadlines are per step

`project_planning.<project>.validations.domains.<domain>` stays the only
source of the route: an ordered list of human entries. Each entry may carry an
`after` duration (the elapsed time that step gets after the previous step's
deadline); without it, the step gets one business day in its own timezone,
computed from the previous deadline exactly as the first step is computed from
the request.

```json
{"domains":{"ready":[
  {"human":"human:tpm","timezone":"Asia/Manila"},
  {"human":"human:po","timezone":"Europe/Paris","after":"4h"},
  {"human":"human:owner","timezone":"Europe/Paris","after":"1d"}
]}}
```

- The first deadline is unchanged: `--by`, or one business day in the first
  validator's timezone.
- At a step's deadline, exactly one escalation moves the request to the next
  entry and sets its own deadline. An answer to any solicited step closes the
  request and cancels the following steps.
- When another solicited human's answer wins the row-lock race, the loser's
  answer is kept as one typed contradictory follow-up even if the loser's own
  deadline is still ahead: it was written while the request was pending, so it
  must not disappear as an "already answered" refusal. A conflicting
  re-answer by the winner themself before their deadline keeps the historical
  duplicate refusal.
- **A route of one step keeps today's behaviour**: when the configured entry
  is not the owner, expiry sends the request to the configured owner to name
  a substitute. A route of N ≥ 2 steps is exactly those N steps and stops
  after the last one; a project that wants the owner at the end lists them.
- An invalid route is refused when the request is filed: a non-human identity,
  a duplicate identity, an unreadable timezone, or an `after` that is not a
  positive duration (at most 30 days), and at most 10 steps. The refusal names
  no private identity in public output.
- The authority snapshot (`decision_validations.routing`) gains `step`,
  `total`, `solicited` and `solicited_since` (the identities actually
  solicited, in order, and the instant each step reached them). No migration:
  `routing` is already JSON and old rows are read as one-step routes, with
  `solicited_since` falling back to the decision's creation time. Escalation
  stays an atomic row-lock transition; the per-step `missed` and `requested`
  audit events have stable event keys, so a racing host or a retried pass
  cannot skip a step or solicit it twice.
- Public decision views expose only `validation.status = escalated`,
  `validation.step` and `validation.steps`; never the identities or the audit
  facts. Private history remains owner-only (#4256).

### 2. External evidence is a strict, read-only predicate

A decision may carry one external predicate. It is declared by the requester
at filing time (`--external <json>`) and is shown in the request text, so the
owner sees it before answering. The requester only chooses *which admitted
proof to watch*: the owner-controlled configuration, not the requester,
decides who may carry it. It is not a second authority channel: it can only
**close the decision it was attached to**, with the option the requester
mapped, and only on a domain whose route is configured.

```json
{"connector":"github","kind":"label","repo":"acme/web","issue":42,
 "label":"ready","option":"a"}

{"connector":"github","kind":"comment","repo":"acme/web","issue":42,
 "marker":"Approved","option":"a"}
```

- **Trust model.** The project's owner-controlled configuration opts in and
  names, per validation domain, the personal GitHub logins of the route's
  humans, the labels and comment markers it admits, and the logins it refuses
  as shared/agent accounts:

  ```json
  {"external_evidence":{
    "enabled":true, "repos":["acme/web"], "shared_logins":["shared-agent"],
    "domains":{"ready":{
      "labels":["ready","approved"], "markers":["Approved"],
      "identities":{"gh-tpm":"human:tpm","gh-owner":"human:owner"}}}
  }}
  ```

  A project that has not opted in, or whose domain has no configured route,
  refuses `--external`. `external_evidence: true` is refused: there is no
  anonymous mode. `shared_logins` is mandatory: the project names the account
  its agents or shared token use (an empty list says there is none). Such a
  login cannot be mapped to a human, and a mapping to a human outside the
  domain's route is refused. A label or comment marker not admitted by the
  domain is refused, so the requester cannot choose a free-form passphrase that
  an old comment already carries. Unknown keys, control characters, arbitrary
  URLs, code, regular expressions and redirects are refused. The predicate
  carries no credential at all: the connector reads GitHub through the host's
  existing shared read path (`ameesh github read`, #848/#860), with its token
  and its cache.
- **Bound to this request, this issue and this human's step.** The predicate
  must watch the work item's own `issue_ref` (`owner/name#number`,
  case-insensitive on the repository): a work item without one, or a predicate
  naming another repository or issue, is refused at filing. At read time the
  proof must also be **newer than the request**: the latest label event
  (`labeled`) or the comment must have been created at or after the decision's
  `created_ts`; an edited comment's `updated_at` must also be at or after it,
  and a missing or unreadable timestamp is not evidence. It must also be newer
  than **its author's own solicitation**: the routing snapshot records each
  route human's request time, and a validator who only reaches the route at
  escalation cannot prove the decision with a comment or label written before
  that step was reached — including when the late contradiction probe
  re-examines the decision. A pre-existing label that is still applied, an old
  approval comment on the issue, or a comment by a future step's validator
  written for another reason therefore cannot close the decision; only a fresh
  act by a configured human, after that human was solicited, can.
- **Evidence accepted.** `label` is true only when the label is present and
  the **actor of its latest label event** is a configured personal login of a
  human actually solicited for this decision; mere presence is not proof,
  because any shared token could add a label. `comment` is true when a
  comment by such a configured, solicited human carries a line equal to an
  admitted marker (case-insensitive, surrounding whitespace ignored); there is
  no requester-supplied `author`. Comment and event lists are paginated to
  their end: an approval after the first 500 comments is still found, and the
  full event history is read before the latest label actor is trusted. Both
  are read back from the GitHub API, never from text supplied by the
  requester.
- **Trace visibility.** The predicate (repository, issue, admitted label or
  marker, mapped option) is public project data: it is in the request the
  owner and the requester read. The closure records the evidence URL, the
  acting login and the configured route human in the decision answer, so
  `ameesh decide show` and the reply mail carry it. The private audit
  (`validation_events`) adds the connector, the predicate digest, the
  evaluator and the evaluation result, and remains owner-only. No secret
  enters the predicate or the trace.
- **Evaluation is a read, not a webhook.** The runner's existing validation
  sweep evaluates pending predicates through the shared cache. A false or
  unavailable read changes nothing; a true read closes the decision under the
  same row lock as a human answer. The first closure wins: a human answer, a
  second host, or a retried pass cannot close the decision twice. A daily
  `external_checked` audit event records evaluations without flooding the
  private history; `external_closed` records the winning proof exactly once.
- **Late or contradictory evidence is never a silent replacement.** A proof
  observed in the race after a human closed the decision is compared with the
  recorded option; if it agrees, it is journaled once and nothing else
  happens. After that race, the sweep watches without an end date the human
  closures whose recorded option differs from the predicate's mapped option,
  with one probe per day. A true proof there leaves the original answer
  immutable and opens one typed follow-up decision linked as `contradicts`,
  exactly like #4256's late response. A withdrawn decision is not probed. If
  that follow-up cannot be opened (closed lot, invalid routing), the pending
  contradiction is journaled and retried, never dropped.
- **Signature-required decisions are excluded.** A production or irreversible
  decision (`--needs-signature`) cannot be closed by external evidence; it
  still requires the owner's signed answer.

## Acceptance mapping

| Acceptance | Implementation |
| --- | --- |
| N steps, deadline per step, no skip or duplicate, journaled | `routing()` validates `after`; `sweep()` advances one step under `validation_lock`; `step`/`total`/`solicited` in the routing snapshot; per-step `missed`/`requested` event keys. |
| Configurable route, invalid route refused | `project_planning.validations.domains`; `routing()` raises `ValueError` at filing. |
| External predicate evaluated and journaled | `evaluate_external()` in the sweep; `external_checked` (false/unavailable), `external_closed`, `external_probe` and `external_followup_pending` events. |
| Closed once with the proof link, non-enrolled validator accepted | `close()` is conditional on `delivered_at IS NULL`; the evidence author is a configured personal GitHub login of a solicited human, with no mesh enrollment lookup; answer carries `channel=external`, the human and the evidence URL. |
| Late or contradictory evidence → new request | `late_external()` reuses the #4256 typed follow-up and `validation_decision_links`. |
| Targeted tests | route 1/2/3, expiry, late answer before sweep records the miss, predicate true/false/unavailable, unconfigured actor refused, shared login refused, approval comment after 500 comments, contradictory proof after 30 days, double closure, concurrent human answer, trace without secret. |

## Out of scope

The TPK adapter (`thepackengers/issue-manager-agent`) migrates on its side
once these two capabilities are delivered. No webhook, no arbitrary connector
code, no new secret store, no change to the signed-answer authority.
