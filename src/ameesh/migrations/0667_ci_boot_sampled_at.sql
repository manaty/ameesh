-- SPDX-License-Identifier: AGPL-3.0-only
-- #10613: the sample time a boot identity belongs to.  An older writer
-- advances sampled_at without touching boot_id; evidence then needs
-- boot_sampled_at = sampled_at.  Physical table, as in 0665.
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
    EXECUTE format('ALTER TABLE %I.ci_disk_state ADD COLUMN IF NOT EXISTS boot_sampled_at timestamptz', disk_schema);
END;
$migration$;
