-- SPDX-License-Identifier: AGPL-3.0-only
-- #10646: last target observation failure, kept on the coverage row so the
-- unreadable alert names the Git error without erasing the previous target
-- head. Additive nullable column; NULL means the last observation read Git.
ALTER TABLE release_progress
    ADD COLUMN IF NOT EXISTS observe_error text;
