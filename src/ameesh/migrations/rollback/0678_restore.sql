-- SPDX-License-Identifier: AGPL-3.0-only
-- #11734: dropping the table forgets which lot serves which plan element;
-- the lots' journals keep every link and unlink as notes, and the code of
-- the previous release never reads the table.
DROP TABLE IF EXISTS work_plan_elements;
