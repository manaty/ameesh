# ameesh design

* [History: merged PRs](https://github.com/manaty/ameesh/pulls?q=is%3Apr+is%3Amerged+sort%3Aupdated-desc) - What changed and why, one description per PR; the details are in `git log`. No hand-kept log (L160a).
* [ameesh v1 specification](specification.md) - Scope, architecture, canon, actions, receipts, lot plan.
* [Harness descriptors](descripteurs-de-harnais.md) - ACP manifest + `ameesh` keys, generic ACP adapter, end of the closed list (L16, R22).
* [Context counters contract](ctx-01-compteurs-contexte.md) - Versioned `ameesh-context/1` contract: counters, profiles per model/harness/mode/role, native compaction, decision table, legacy reading, five reproductions, revalidation at 1.89.0 (CTX-01, plan e18).
* [Context measurement (CTX-02)](ctx-02-mesures-contexte.md) - Observation-only instrumentation: policy sources and window reserves, Codex turn totals, harness version/partial/sub-agent fields in the corpus, declared performance budget and a real read-only corpus run (#9852, plan e19).
* [Cutover to ameesh v1 (draft)](bascule-v1.md) - Reversible plan: bootstrap canon, ameesh-approve, turn-based orchestrators.
* [Requirements (R1–R23)](exigences.md) - The original requirements, generalized, and those added on 2026-10-03.
* [Open questions](questions-ouvertes.md) - What awaits an owner decision or a study.
* [Owner decisions](decisions/) - One decision per file, reported by mesh-design.
* [Studies](etudes/) - Messaging, work catalog, human authority, business domains, harness standards.
* [ameesh-approve: three hosting options](ameesh-approve-hebergement-equipes.md) - One WebAuthn identity per team, three hosting modes, switchover without re-enrollment.
* [Durable host handoffs](../HOST-HANDOFFS.md) - Planner, lot-boundary fence, journal, simulated adapter contract and recovery (L232a).
* [Native Process workflow registry](process-workflow-registry.md) - Revision/stage registry, idempotent transactional receipts and the verifier seam (tranche B of #1915).
* [Statistical estimation engine](estimation-engine.md) - Pure engine for effort, delay and cost at p50/p80, grouped by project/type/size/profile with an explainable fallback ladder and the `ameesh-estimate/1` contract (increment 1 of #7034); similar lots by text, rework cost of superseded/split lots and abandonment rate by profile (#9772).
* [`ameesh work estimate`](estimation-command.md) - Read-only command for one lot's effort, delay and cost at p50/p80, with the data adapter (observations from delivered lots), `--assignee`, `--explain` and `--json` (increment 4 of #7034, #9773).
* [Automatic estimate and human divergence](estimation-auto.md) - The module estimates every lot at creation and at each assignment for the real assignee; the human estimate stays in force, both are kept, and `work show` / `work plan` display the module beside a human estimate outside p50–p80 or below half the p50; a fallback selected at the widest level (type alone) is in force automatically (decision #250095; increment 6 of #7034, #9775).
* [Explorations](explorations/index.md) - Ideas off the roadmap: problems, intuitions and open questions, with no delivery commitment.
* [Pilot: the resident agent](../PILOT-RESIDENT-AGENT.md) - Measurement plan of L76: memory, cost over a day, cache on spaced turns, bounded liveness probe, rollback (T3, #285).
* [Decision deadlines: N-step routes and external evidence](9833-echeances-decision-route-externe.md) - Ordered per-step escalation, and closure from a strict read-only GitHub label/comment predicate, with no enrolled validator (#7131, #9833).
