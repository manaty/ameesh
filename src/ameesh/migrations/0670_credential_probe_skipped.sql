-- SPDX-License-Identifier: AGPL-3.0-only
-- #10831: the sentinel does not probe every harness on every host (an absent
-- binary, a harness outside `credential_sentinel.probes` or a retired profile
-- leaves its row untouched). `probe_skipped` marks a row whose harness/profil
-- is not probed on that host, so `credential_probe_stale` never reads the old
-- date of a probe that no longer runs; a verdict or a heartbeat clears it.
ALTER TABLE credential_health
    ADD COLUMN IF NOT EXISTS probe_skipped boolean NOT NULL DEFAULT false;
