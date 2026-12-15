-- SPDX-License-Identifier: AGPL-3.0-only
-- #10606: optional evidence and provisional continuity across a worker gap.
-- NULL retains the current conservative behaviour for older writers.
ALTER TABLE vm_adapter_observations
    ADD COLUMN IF NOT EXISTS boot_evidence_repo text,
    ADD COLUMN IF NOT EXISTS boot_evidence_id text,
    ADD COLUMN IF NOT EXISTS boot_evidence_sampled_at timestamptz,
    ADD COLUMN IF NOT EXISTS boot_evidence_on_since timestamptz,
    ADD COLUMN IF NOT EXISTS gap_previous_on_since timestamptz,
    ADD COLUMN IF NOT EXISTS gap_ended_at timestamptz,
    ADD COLUMN IF NOT EXISTS gap_boot_id text,
    ADD COLUMN IF NOT EXISTS gap_repo text,
    ADD COLUMN IF NOT EXISTS gap_reset_on_since timestamptz;
