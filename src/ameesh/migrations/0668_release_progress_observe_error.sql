-- SPDX-License-Identifier: AGPL-3.0-only
-- #10646: last target observation failure and the observation instant it
-- belongs to, kept on the coverage row so the unreadable alert names the Git
-- error without erasing the previous target head. Additive nullable columns;
-- NULL means the last observation read Git. Matching observe_error_at with
-- observed_at keeps an error left by an N-1 writer's successful observation
-- from being attributed to the current coverage.
ALTER TABLE release_progress
    ADD COLUMN IF NOT EXISTS observe_error text,
    ADD COLUMN IF NOT EXISTS observe_error_at timestamptz;
