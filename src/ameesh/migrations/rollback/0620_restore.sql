-- SPDX-License-Identifier: AGPL-3.0-only
-- #9585: dropping these columns makes the drain fall back to the exact shell
-- digest and the pending marker lose its reason; a drain then defers during a
-- staggered deployment of the guest shell, never starts under an old one.
ALTER TABLE IF EXISTS guest_drain_requests DROP COLUMN IF EXISTS reason;
ALTER TABLE IF EXISTS host_resources DROP COLUMN IF EXISTS guest_shell_protocol;
