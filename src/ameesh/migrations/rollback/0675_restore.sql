-- SPDX-License-Identifier: AGPL-3.0-only
-- #11667: dropping the table forgets which fetched answers were processed;
-- the device answer fetch of the previous code does not exist, and the
-- receipts' nonces stay consumed (no answer can be applied twice).
DROP TABLE IF EXISTS decision_device_answers;
