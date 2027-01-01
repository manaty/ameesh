-- SPDX-License-Identifier: AGPL-3.0-only
-- #11660: dropping the column only loses the key holders of past readings;
-- budget_drift then names no host holder, as before.
ALTER TABLE IF EXISTS host_resources DROP COLUMN IF EXISTS key_consumers;
