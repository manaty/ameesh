-- SPDX-License-Identifier: AGPL-3.0-only
-- #9660: without this column the host-canon pass reads no transition instant
-- and raises no `host_canon_invalid` (fails quiet, `host_gate_closed` stays).
DROP TRIGGER IF EXISTS canon_state_track_status_since ON canon_state;
DROP FUNCTION IF EXISTS canon_state_track_status_since();
ALTER TABLE IF EXISTS canon_state DROP COLUMN IF EXISTS status_since;
