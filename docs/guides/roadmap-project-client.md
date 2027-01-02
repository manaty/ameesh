# Follow a roadmap project from a client

1. Add a Project card to the team's canon. Give it a stable local ID and choose a responsible human who resolves to a Member in that canon. Submit the card through the canon's usual review. This example assumes a federation named `acme` with Member `alice`. Each human client uses a local account declared on their own Member card. For example, Alice’s card can declare `local_accounts: ["alice@field-office"]` when she uses the Unix account `alice` on the configured host `field-office`.

   ```yaml
   ---
   type: Project
   id: collect
   title: Offline field collection
   beneficiaries: [Field operators]
   outcome: Operators can complete a collection while disconnected
   acceptance_criterion: The recorded field trial confirms that all samples survive reconnection
   responsible: human:alice
   first_milestone: Field kickoff
   target: 2027-Q1
   ---
   ```

   `first_milestone` and `target` are optional one-line planning notes (at most 200 characters) shown by `portfolio list` and `portfolio get`; they do not commit a date. The card may also declare `delegates` for humans or agents that act for Alice, as described in the [Project card reference](../ROADMAP-PROJECT-CARDS.md).

2. Validate and synchronize the accepted revision using the configured canon and its trusted branch.

   ```sh
   ameesh canon check --canon acme
   ameesh canon sync --canon acme
   ameesh portfolio get acme/collect
   ```

3. Read the project's revision and write version, then submit the engagement from the responsible human's terminal. The contract reference includes an executable request that copies these values from the detail. Persist the request ID and request body in the client before sending. After an uncertain network outcome, replay that exact request. On a concurrent edit, reread the project before presenting a new decision. [Operation reference and engagement example](../api/portfolio-v1.md)

4. Create a field-trial milestone and use `designate` to select the next and delivery milestones. Accept an initial target. Record distribution per platform, then record the observed trial result with its date and proof. The portfolio continues to show the project's accepted state until the responsible human submits a delivery decision.

   A lot can name the phase it contributes to in its attachment decision. The phase is stored on the link, inherited by `verify`, and cleared by `detach`; `portfolio get` returns it on each path and on the lot's `milestones`, and `portfolio gantt` counts each phase's `lots`, `started`, `closed` and lot `states`.

   ```json
   {"schema":"ameesh-project-decision/1","operation":"attach","decision_id":"attach-123",
    "revision":"<definition.revision>","expected_version":0,
    "data":{"target_kind":"lot","target_id":123,"relation":"contribution","milestone":"field-trial"}}
   ```

   Each path and link exposes `attached_revision`, the card revision recorded when it was attached, and `scope_gap`, the contract fields (`outcome`, `acceptance_criterion`, `first_milestone`, `target`) that differ from the current card revision. When a card is rewritten with a changed contract, the affected lot stays visible and its gap is listed; `observe` and `deliver` are refused until the link is explicitly re-attached to the current revision with a reason. A card rewrite that leaves those contract fields unchanged produces no gap and does not block validation. Re-attach with the same target and relation, a new decision ID and a top-level `reason`; replaying the same decision returns the same receipt, while changing the reason is a conflict. Re-attachment preserves the link's milestone (omit `milestone` to keep it, or repeat the same ID; a different one is refused) and its verification authority: a human re-attachment keeps a verified link verified, an agent re-attachment stays a proposal, and an agent cannot re-attach a verified link.

   ```json
   {"schema":"ameesh-project-decision/1","operation":"attach","decision_id":"reattach-124",
    "revision":"<definition.revision>","expected_version":1,
    "reason":"Accept the revised acceptance criterion",
    "data":{"target_kind":"lot","target_id":123,"relation":"contribution"}}
   ```

   A Project card may name a bound agent in `delegates.dates`. That agent records `milestone`, `accept-target` or `revise-forecast` with a top-level `approval` instead of an owner signature, and may `designate` the next or delivery milestone to a milestone it created itself (never to null, #9896):

   ```json
   {"schema":"ameesh-project-decision/1","operation":"accept-target","decision_id":"accept-124",
    "revision":"<definition.revision>","expected_version":1,"source":{"kind":"decision","ref":"plan-2027"},
    "data":{"milestone":"field-trial","date":{"precision":"day","value":"2027-01-02"}},
    "approval":{"human":"human:alice","at":"2026-12-04T18:30:00Z","ref":"contoso:approval:7"}}
   ```

   The approval names the responsible human (Alice), the approval instant and the client's external reference. `ameesh portfolio apply` resolves the agent's active L41 session binding from the process ancestry; the event records `binding_id` and `delegated: true`. The client keeps the external approval; ameesh checks its shape and that the card delegates that date to the agent, not the external approval itself. The SQL guard additionally requires the writer to be that agent's enrolled limited login on its registered host, with a binding on that host. A delegated `designate` names only a milestone the same agent created; the responsible human keeps the other designations and any clearing.

   A Project card may also name a bound agent in `delegates.links`. That agent attaches and detaches proposals as before, and verifies a proposed attachment with the same top-level `approval` instead of a signed decision (#9898). Use `work.link_version` as `expected_version`; `human` is the responsible human or a human link delegate, and the event records `delegated: true` with the approval. The Project card is the authority; ameesh checks the shape, not the external confirmation. The human signed path is unchanged, and `ameesh portfolio scope` prints a clause only for that signed path:

   ```json
   {"schema":"ameesh-project-decision/1","operation":"verify","decision_id":"verify-125",
    "revision":"<definition.revision>","expected_version":2,
    "data":{"relation":"contribution","target_kind":"lot","target_id":123},
    "approval":{"human":"human:alice","at":"2026-12-04T18:30:00Z",
                "ref":"https://github.com/acme/collect/issues/12#issuecomment-1"}}
   ```

5. Build a portfolio screen from an explicit selection, open its detail by stable ID, and follow each lot back to affected projects.

   ```sh
   ameesh portfolio list --id acme/collect --id acme/ledger
   ameesh portfolio get acme/collect
   ameesh portfolio affected 123
   ```

6. Once the deployment has applied the named portfolio role contract, give the portfolio its own readers, editors and shared order. In this example, the accepted canon declares local accounts for Alice, Bruno and the reader. Alice runs the first three commands from her terminal. The reader runs the last command from theirs. Each editor reads the current version before proposing a move. Send a stable decision ID with the expected version. The JSON receipt identifies the actor. A repeated request yields the same receipt. Exit status 3 tells the client that another decision advanced the order and the editor needs to reread it.

   ```sh
   ameesh portfolio create release-board --id acme/collect --id acme/ledger \
     --editor human:alice --editor human:bruno --reader human:reader --actor human:alice
   ameesh portfolio order release-board --actor human:alice > board.json
   ameesh portfolio move-before release-board acme/ledger acme/collect \
     --if-version "$(jq -r .portfolio.version board.json)" --decision-id ledger-first --actor human:alice
   ameesh portfolio order release-board --actor human:reader
   ```

The executable acceptance scenarios exercise offline collection, route automation, accounting cutovers, decision recovery, client selection and shared portfolio ordering against a local Git canon and PostgreSQL. From a checkout with the project's test database configured, run `python -m pytest -q tests/test_9656_project_acceptance.py`.
