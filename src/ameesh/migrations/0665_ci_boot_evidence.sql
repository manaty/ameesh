-- SPDX-License-Identifier: AGPL-3.0-only
-- #10606: optional kernel evidence. The dev cutover may already have moved
-- ci_disk_state out of the core schema; alter the physical table in either case.
DO $migration$
DECLARE
    core_schema text := current_schema();
    disk_schema text;
BEGIN
    SELECT schema_name INTO disk_schema FROM module_schemas WHERE module = 'dev';
    IF disk_schema IS NULL OR NOT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = disk_schema AND c.relname = 'ci_disk_state'
          AND c.relkind IN ('r', 'p')) THEN
        disk_schema := core_schema;
    END IF;
    EXECUTE format('ALTER TABLE %I.ci_disk_state ADD COLUMN IF NOT EXISTS boot_id text, ADD COLUMN IF NOT EXISTS boot_time bigint', disk_schema);
END;
$migration$;
