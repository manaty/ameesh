-- SPDX-License-Identifier: AGPL-3.0-only
-- #11711: dropping the table forgets every applied mandate; the previous
-- code never reads it (delegation falls back to the canon alone), and the
-- receipts' nonces stay consumed (no mandate receipt can be replayed).
DROP TABLE IF EXISTS avatar_mandates;
