-- SPDX-License-Identifier: AGPL-3.0-only
-- #8553: dropping these tables forgets live guest leases and pending drains;
-- stop offload clients of the new version first, a drain then no longer waits
-- for guest jobs. Losing guest_shell only makes the lender proof unreadable
-- (NULL), never a proven zero.
DROP TABLE IF EXISTS guest_drain_requests;
DROP TABLE IF EXISTS guest_admissions;
ALTER TABLE IF EXISTS host_resources DROP COLUMN IF EXISTS guest_shell;
