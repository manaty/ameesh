-- SPDX-License-Identifier: AGPL-3.0-only
-- #9779: one durable CI transition at a time, across worker transactions.
-- An expired holder remains recorded until its VM has been reconciled. A
-- timeout alone cannot prove that a remote halt or resume has finished.
CREATE TABLE ci_vm_transition_lease (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    host text,
    epoch bigint NOT NULL DEFAULT 0 CHECK (epoch >= 0),
    expires_at timestamptz,
    CHECK ((host IS NULL) = (expires_at IS NULL))
);
INSERT INTO ci_vm_transition_lease(singleton) VALUES (true);
