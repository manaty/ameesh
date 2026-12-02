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
   ---
   ```

2. Validate and synchronize the accepted revision using the configured canon and its trusted branch.

   ```sh
   ameesh canon check --canon acme
   ameesh canon sync --canon acme
   ameesh portfolio get acme/collect
   ```

3. Read the project's revision and write version, then submit the engagement from the responsible human's terminal. The contract reference includes an executable request that copies these values from the detail. Persist the request ID and request body in the client before sending. After an uncertain network outcome, replay that exact request. On a concurrent edit, reread the project before presenting a new decision. [Operation reference and engagement example](../api/portfolio-v1.md)

4. Create a field-trial milestone and use `designate` to select the next and delivery milestones. Accept an initial target. Record distribution per platform, then record the observed trial result with its date and proof. The portfolio continues to show the project's accepted state until the responsible human submits a delivery decision.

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
