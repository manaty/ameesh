-- SPDX-License-Identifier: AGPL-3.0-only
-- #8553: dropping these tables forgets live guest leases and pending drains;
-- stop offload clients of the new version first, a drain then no longer waits
-- for guest jobs.
DROP TABLE IF EXISTS guest_drain_requests;
DROP TABLE IF EXISTS guest_admissions;
