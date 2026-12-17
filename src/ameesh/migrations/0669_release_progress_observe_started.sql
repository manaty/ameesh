-- SPDX-License-Identifier: AGPL-3.0-only
-- #10722: the instant where the current observation started, kept on the
-- coverage row while the observer fetches and compares Git. With the same
-- instant as `observed_at`, a recent marker means "observation in flight"
-- rather than an unreadable coverage; the observer, a cutoff and a failed or
-- successful observation clear it. Additive nullable column.
ALTER TABLE release_progress
    ADD COLUMN IF NOT EXISTS observe_started_at timestamptz;
