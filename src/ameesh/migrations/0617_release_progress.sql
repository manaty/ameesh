-- SPDX-License-Identifier: AGPL-3.0-only
-- #8507: the controller has no project clones.  The mesh records the target
-- and the target commit included in the most recently published cutoff.
-- NULL means unknown, not an empty or already published target.
CREATE TABLE release_progress (
    project text NOT NULL,
    role text,
    target text NOT NULL,
    target_head text,
    cutoff_head text,
    published_head text,
    landing_sha text,
    unpublished boolean,
    observed_at timestamptz,
    cutoff_at timestamptz,
    coverage_changed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project, target)
);
