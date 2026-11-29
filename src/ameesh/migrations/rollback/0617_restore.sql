-- SPDX-License-Identifier: AGPL-3.0-only
-- #8507: dropping this table loses the wake evidence; restore it from the
-- project targets and published cutoffs before enabling the new reader again.
DROP TABLE IF EXISTS release_progress;
