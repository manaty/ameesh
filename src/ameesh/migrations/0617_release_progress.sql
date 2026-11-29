-- SPDX-License-Identifier: AGPL-3.0-only
-- #8507: the controller has no project clones.  The mesh records the target
-- and the target commit included in the most recently published cutoff.
-- NULL means unknown, not an empty or already published target.
CREATE TABLE release_progress (
    project text PRIMARY KEY,
    role text,
    target text,
    target_head text,
    published_head text,
    landing_sha text,
    cutoff_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
