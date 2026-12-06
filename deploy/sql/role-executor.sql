-- SPDX-License-Identifier: AGPL-3.0-only
-- L56: executor data access, without schema or database administration.
-- Apply as the migration owner, with the mesh schema first in search_path:
--   PGOPTIONS='-c search_path=<schema>' psql '<owner DSN>' -X \
--     -v ON_ERROR_STOP=1 [-v role=ameesh_executor] -f deploy/sql/role-executor.sql
-- NOLOGIN group role; each host uses a separate LOGIN member.
-- Reapply after migrations. This transaction fails closed on effective
-- privileges, including PUBLIC and parent roles; it never repairs their ACLs.
-- #9897: the same contract is replayed automatically after each migration by
-- `python -m ameesh.droits_roles` (deploy/sql/rejeu-executor.sql, staging.sh
-- and poste.sh migrer), under that same owner and without CREATEROLE: the
-- role must already exist in replay mode. The administrator wrapper
-- role-executor.sh / poste.sh reapply_executor_role still applies it too.
-- The owner must separately revoke PUBLIC TEMP on this database before use.
\set ON_ERROR_STOP on
\if :{?role}
\else
  \set role ameesh_executor
\endif
BEGIN;
SELECT current_schema() AS schema \gset
SELECT set_config('ameesh.role', :'role', true), set_config('ameesh.schema', :'schema', true) \g /dev/null

DO $owner$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_namespace
                    WHERE nspname = current_setting('ameesh.schema')
                      AND pg_has_role(current_user, nspowner, 'USAGE')) THEN
        RAISE EXCEPTION 'Apply role-executor.sql as the migration owner with schema ownership rights';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_setting('ameesh.schema')
                      AND c.relname = 'agent_registry' AND c.relowner = current_user::regrole) THEN
        RAISE EXCEPTION 'Apply role-executor.sql as the migration owner (agent_registry owner)';
    END IF;
END
$owner$;

-- L56: the group's creation is the administrator's gesture. In replay mode
-- (#9897, rejeu-executor.sql under droits_roles) the role must exist and is
-- never created nor altered; the audit below still checks it is NOLOGIN.
SELECT format('CREATE ROLE %I NOLOGIN', :'role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role')
   AND coalesce(current_setting('ameesh.rejeu_executor', true), '') <> '1' \gexec
DO $replay$
BEGIN
    IF coalesce(current_setting('ameesh.rejeu_executor', true), '') = '1'
       AND NOT EXISTS (SELECT 1 FROM pg_roles
                        WHERE rolname = current_setting('ameesh.role')) THEN
        RAISE EXCEPTION 'rejeu du contrat : rôle % absent (création : role-executor.sql, administrateur)',
                        current_setting('ameesh.role');
    END IF;
END
$replay$;
SELECT format('GRANT USAGE ON SCHEMA %I TO %I', :'schema', :'role') \gexec
SELECT format('REVOKE CREATE ON SCHEMA %I FROM %I', :'schema', :'role') \gexec
-- #9801 (B #50935): relation by relation, only those of the migration owner
-- (or of a role it belongs to): `ON ALL TABLES` fails as a whole on a table of
-- a dedicated owner (human_effort*), which the executor must not get anyway.
SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO %I',
              :'schema', c.relname, :'role')
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = :'schema' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND pg_has_role(current_user, c.relowner, 'USAGE')
 ORDER BY c.oid \gexec
SELECT format('GRANT USAGE, SELECT, UPDATE ON SEQUENCE %I.%I TO %I',
              :'schema', c.relname, :'role')
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = :'schema' AND c.relkind = 'S'
   AND pg_has_role(current_user, c.relowner, 'USAGE')
 ORDER BY c.oid \gexec
-- #4975: keep INSERT for migration recording, but protect the parent of
-- the cascading compatibility marker against deletion and modification.
SELECT format('REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON %I.schema_migrations FROM %I', :'schema', :'role')
 WHERE to_regclass(format('%I.schema_migrations', :'schema')) IS NOT NULL \gexec
-- #4975: executors may read compatibility metadata, never change it.
SELECT format('REVOKE INSERT, UPDATE, DELETE ON %I.schema_non_additive_migrations FROM %I', :'schema', :'role')
 WHERE to_regclass(format('%I.schema_non_additive_migrations', :'schema')) IS NOT NULL \gexec
-- #4806 : le GRANT global `ON ALL FUNCTIONS IN SCHEMA` échouait sur les
-- fonctions d'extension qui ne nous appartiennent pas (`pg_stat_statements_reset`
-- appartient à postgres, pas au migrationowner) : « permission denied for
-- function », et toute la phase rôle annulée. Le droit d'exécution se borne aux
-- fonctions applicatives du migrationowner, hors objets d'extension et hors
-- SECURITY DEFINER.
SELECT format('GRANT EXECUTE ON ROUTINE %I.%I(%s) TO %I',
              n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), :'role')
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = :'schema'
   AND p.proowner = current_user::regrole
   AND NOT p.prosecdef
   AND p.proname <> 'ameesh_human_effort_switch'
   AND NOT EXISTS (SELECT 1 FROM pg_depend d
                    WHERE d.classid = 'pg_proc'::regclass
                      AND d.objid = p.oid
                      AND d.deptype = 'e')
 ORDER BY p.oid
\gexec
-- L244 (#420): ameesh_module_agent is SECURITY DEFINER (it takes the shared
-- lock on the registry for the isolated module roles) and belongs to the
-- isolated module writers only. #9897: no SECURITY DEFINER function belongs to
-- the executor contract, and the audit below refuses any executable one.
-- Revoke by kind, not by a list of names: 0632's two helpers and 0640's CI
-- fence reached the executor through the owner's function default privileges,
-- and a later migration would reopen the same hole. The bounded GRANT above
-- never grants a definer function, so an explicit grant added later must come
-- after this revocation. Only functions this owner may act on are revoked; a
-- definer function of a dedicated owner stays a contract failure, never
-- silently ignored.
--
-- This does not make a definer function invisible to PUBLIC: PostgreSQL grants
-- EXECUTE to PUBLIC on every new function, so a migration creating one MUST
-- revoke that grant (0632 and 0640 do). Without it the function is executable
-- by everyone, the audit below refuses it, and the replay stops the deployment
-- before any host installs the new code. That is fail closed for the
-- deployment, not a repair: the audit does not revoke the PUBLIC grant, so the
-- function remains executable until the migration that created it is fixed.
SELECT format('REVOKE EXECUTE ON ROUTINE %I.%I(%s) FROM %I',
              n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), :'role')
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = :'schema'
   AND p.prosecdef
   AND pg_has_role(current_user, p.proowner, 'USAGE')
 ORDER BY p.oid \gexec
-- Module policy writes belong exclusively to isolated canon synchronization.
SELECT format('REVOKE INSERT, UPDATE, DELETE ON %I.project_modules FROM %I',
              :'schema', :'role') WHERE to_regclass(format('%I.project_modules', :'schema')) IS NOT NULL \gexec
-- Only the independently enrolled release controller may write these fences.
SELECT format('REVOKE INSERT, UPDATE, DELETE ON %I.%I FROM %I', :'schema', name, :'role')
  FROM unnest(ARRAY['host_release_operations','host_release_fences','host_release_fence_receipts']) name
 WHERE to_regclass(format('%I.%I', :'schema', name)) IS NOT NULL \gexec
-- #1448: the post-merge catch-up activation bound (migration 0438) is
-- read-only for the executors; only its owner (the pilot's decision) may
-- move it, never a turn.
SELECT format('REVOKE INSERT, UPDATE, DELETE ON %I.review_catch_up FROM %I',
              :'schema', :'role')
 WHERE to_regclass(format('%I.review_catch_up', :'schema')) IS NOT NULL \gexec
-- #4995: signed replacement events are append-only evidence. A delegated
-- answer may run under the executor role, so it keeps SELECT and INSERT (the
-- decision cycle appends one event), never UPDATE nor DELETE; the append-only
-- triggers of migration 0527 refuse an accidental rewrite grant as well.
SELECT format('REVOKE UPDATE, DELETE ON %I.decision_supersessions FROM %I',
              :'schema', :'role')
 WHERE to_regclass(format('%I.decision_supersessions', :'schema')) IS NOT NULL \gexec
-- #9801: per-person human effort is private. The executor has no right on
-- these tables (the bureau's role-human-effort.sql gives them to a dedicated
-- owner; only SECURITY DEFINER functions, granted to the runtime role, touch
-- them). Once that owner holds them, the GRANT above grants nothing on them.
SELECT format('REVOKE ALL ON %I.%I FROM %I', :'schema', name, :'role')
  FROM unnest(ARRAY['human_effort','human_effort_aggregates','human_effort_state',
                    'human_effort_settings','human_effort_people',
                    'human_effort_responsibles']) name
 WHERE to_regclass(format('%I.%I', :'schema', name)) IS NOT NULL
   AND pg_has_role(current_user, (SELECT relowner FROM pg_class
                                   WHERE oid = to_regclass(format('%I.%I', :'schema', name))),
                   'USAGE') \gexec
-- #326 r4: the key journal's order is the server's; no setval on its ids
SELECT format('REVOKE UPDATE ON SEQUENCE %I.key_events_id_seq FROM %I', :'schema', :'role')
 WHERE to_regclass(format('%I.key_events_id_seq', :'schema')) IS NOT NULL \gexec
-- Future migration objects must be created by this same owner.
SELECT format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE '
              'ON TABLES TO %I', :'schema', :'role') \gexec
SELECT format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT USAGE, SELECT, UPDATE '
              'ON SEQUENCES TO %I', :'schema', :'role') \gexec
-- #9897: no default EXECUTE on functions. Such a default also covers a future
-- SECURITY DEFINER function created by a migration, which the executor could
-- then call before the next replay; the bounded GRANT above already gives
-- EXECUTE to every non-definer function of this owner when the replay runs
-- (and rejeu-executor.sql runs it automatically after each migration). This
-- REVOKE also clears the default left by an older version of this script.
-- It does not touch PUBLIC's hardcoded EXECUTE: a definer function that keeps
-- it is refused by the audit, as explained above.
SELECT format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE EXECUTE ON FUNCTIONS FROM %I',
              :'schema', :'role') \gexec

DO $audit$
DECLARE
    r text := current_setting('ameesh.role');
    s text := current_setting('ameesh.schema');
    violations text[] := '{}';
    parent record;
    item record;
    privilege text;
    missing text[];
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r AND rolcanlogin) THEN
        violations := array_append(violations, 'executor group must be NOLOGIN');
    END IF;
    -- MEMBER also catches NOINHERIT paths: SET ROLE must not evade the audit.
    FOR parent IN SELECT * FROM pg_roles WHERE pg_has_role(r, oid, 'MEMBER') LOOP
        -- Predefined roles carry capabilities without administrative attributes.
        IF parent.rolname IN ('ameesh_it_proof', 'ameesh_canon_sync', 'pg_read_server_files', 'pg_write_server_files',
                             'pg_execute_server_program', 'pg_signal_backend',
                             'pg_checkpoint', 'pg_maintain', 'pg_create_subscription',
                             'pg_read_all_data', 'pg_write_all_data') THEN
            violations := violations || format('privileged predefined role %s', parent.rolname);
        END IF;
        IF parent.rolsuper OR parent.rolcreatedb OR parent.rolcreaterole
           OR parent.rolbypassrls OR parent.rolreplication THEN
            violations := violations || format('administrative attributes on role %s', parent.rolname);
        END IF;
        FOR item IN SELECT oid, nspname, nspowner FROM pg_namespace
                     WHERE nspname !~ '^pg_temp_' AND nspname !~ '^pg_toast_temp_' LOOP
            IF has_schema_privilege(parent.oid, item.oid, 'CREATE')
               OR pg_has_role(parent.oid, item.nspowner, 'MEMBER') THEN
                violations := violations || format('CREATE or ownership on schema %s through %s',
                                                   item.nspname, parent.rolname);
            END IF;
        END LOOP;
        FOR item IN SELECT oid, datname FROM pg_database WHERE datallowconn LOOP
            IF has_database_privilege(parent.oid, item.oid, 'CREATE') THEN
                violations := violations || format('CREATE on database %s through %s',
                                                   item.datname, parent.rolname);
            END IF;
        END LOOP;
        IF has_database_privilege(parent.oid, current_database(), 'TEMP') THEN
            violations := violations || format('TEMP on database %s through %s (including PUBLIC)',
                                               current_database(), parent.rolname);
        END IF;
        FOR item IN SELECT c.oid, c.relname FROM pg_class c
                     JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname = s AND c.relkind IN ('r', 'p', 'v', 'm', 'f') LOOP
            FOREACH privilege IN ARRAY ARRAY['TRIGGER', 'TRUNCATE', 'REFERENCES', 'MAINTAIN'] LOOP
                IF has_table_privilege(parent.oid, item.oid, privilege) THEN
                    violations := violations || format('%s on table %s through %s',
                                                       privilege, item.relname, parent.rolname);
                END IF;
            END LOOP;
        END LOOP;
        -- B2 (R Codex cx2 sur #1448) : un parent qui porte INSERT/UPDATE/
        -- DELETE sur une table en lecture seule reste effectif par SET ROLE,
        -- même si le membre est accordé WITH INHERIT FALSE ;
        -- has_table_privilege(r, …) ne le voit pas. B1 : un droit de colonne
        -- (pg_attribute.attacl) est aussi un droit d'écriture effectif, que
        -- le contrôle de table ignore. Les deux se vérifient sur chaque rôle
        -- que r peut devenir, pas seulement sur r.
        IF parent.rolname <> r THEN
            FOR item IN SELECT c.oid, c.relname FROM pg_class c
                         JOIN pg_namespace n ON n.oid = c.relnamespace
                         WHERE n.nspname = s AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                           AND c.relname IN ('project_modules', 'host_release_operations',
                                             'host_release_fences',
                                             'host_release_fence_receipts',
                                             'review_catch_up','schema_non_additive_migrations','schema_migrations') LOOP
                FOREACH privilege IN ARRAY ARRAY['INSERT', 'UPDATE', 'DELETE'] LOOP
                    IF NOT (item.relname='schema_migrations' AND privilege='INSERT')
                       AND has_table_privilege(parent.oid, item.oid, privilege) THEN
                        violations := violations || format('forbidden %s on %s through %s',
                                                           privilege, item.relname,
                                                           parent.rolname);
                    END IF;
                END LOOP;
                FOREACH privilege IN ARRAY ARRAY['INSERT', 'UPDATE'] LOOP
                    IF NOT (item.relname='schema_migrations' AND privilege='INSERT')
                       AND has_any_column_privilege(parent.oid, item.oid, privilege) THEN
                        violations := violations || format(
                            'forbidden %s on a column of %s through %s',
                            privilege, item.relname, parent.rolname);
                    END IF;
                END LOOP;
            END LOOP;
            -- #9801: no parent lends any data right on the private effort tables.
            FOR item IN SELECT c.oid, c.relname FROM pg_class c
                         JOIN pg_namespace n ON n.oid = c.relnamespace
                         WHERE n.nspname = s AND c.relname IN ('human_effort',
                               'human_effort_aggregates','human_effort_state',
                               'human_effort_settings','human_effort_people',
                               'human_effort_responsibles') LOOP
                FOREACH privilege IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'] LOOP
                    IF has_table_privilege(parent.oid, item.oid, privilege)
                       OR (privilege <> 'DELETE'
                           AND has_any_column_privilege(parent.oid, item.oid, privilege)) THEN
                        violations := violations || format('forbidden %s on %s through %s',
                                                           privilege, item.relname,
                                                           parent.rolname);
                    END IF;
                END LOOP;
            END LOOP;
            -- #4995: an inherited parent must not lend a right to rewrite or
            -- erase the signed replacement log (INSERT stays the append path).
            FOR item IN SELECT c.oid, c.relname FROM pg_class c
                         JOIN pg_namespace n ON n.oid = c.relnamespace
                         WHERE n.nspname = s AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                           AND c.relname = 'decision_supersessions' LOOP
                FOREACH privilege IN ARRAY ARRAY['UPDATE', 'DELETE'] LOOP
                    IF has_table_privilege(parent.oid, item.oid, privilege) THEN
                        violations := violations || format('forbidden %s on %s through %s',
                                                           privilege, item.relname,
                                                           parent.rolname);
                    END IF;
                END LOOP;
                IF has_any_column_privilege(parent.oid, item.oid, 'UPDATE') THEN
                    violations := violations || format(
                        'forbidden UPDATE on a column of %s through %s',
                        item.relname, parent.rolname);
                END IF;
            END LOOP;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = s AND pg_has_role(parent.oid, c.relowner, 'MEMBER'))
           OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                       WHERE n.nspname = s AND pg_has_role(parent.oid, p.proowner, 'MEMBER')) THEN
            violations := violations || format('mesh object ownership through %s', parent.rolname);
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                WHERE n.nspname = s AND p.prosecdef AND has_function_privilege(r, p.oid, 'EXECUTE')) THEN
        violations := array_append(violations, 'executable SECURITY DEFINER function in mesh schema');
    END IF;
    -- Both global and schema defaults apply to future objects. Check every
    -- creator able to create in the mesh, including PUBLIC and SET ROLE paths.
    FOR item IN SELECT d.defaclrole, acl.privilege_type FROM pg_default_acl d
                CROSS JOIN LATERAL aclexplode(d.defaclacl) acl
                WHERE d.defaclobjtype = 'r'
                  AND d.defaclnamespace IN (0, (SELECT oid FROM pg_namespace WHERE nspname = s))
                  AND has_schema_privilege(d.defaclrole, s, 'CREATE')
                  AND acl.privilege_type IN ('TRIGGER', 'TRUNCATE', 'REFERENCES', 'MAINTAIN')
                  AND (acl.grantee = 0 OR EXISTS (SELECT 1 FROM pg_roles
                       WHERE oid = acl.grantee AND pg_has_role(r, oid, 'MEMBER'))) LOOP
        violations := violations || format('unsafe default %s for creator %s',
                                           item.privilege_type, pg_get_userbyid(item.defaclrole));
    END LOOP;
    -- Comma-separated privilege strings mean ANY, so test every data right
    -- separately for every relation; GRANT can warn and leave objects missing.
    FOR item IN SELECT c.oid, c.relname, c.relkind FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = s AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') LOOP
        IF item.relkind = 'S' THEN
            FOREACH privilege IN ARRAY ARRAY['USAGE', 'SELECT', 'UPDATE'] LOOP
                IF item.relname = 'key_events_id_seq' AND privilege = 'UPDATE' THEN
                    IF has_sequence_privilege(r, item.oid, privilege) THEN
                        violations := violations || format('UPDATE (setval) on sequence %s', item.relname);
                    END IF;
                ELSIF NOT has_sequence_privilege(r, item.oid, privilege) THEN
                    violations := violations || format('missing %s on sequence %s', privilege, item.relname);
                END IF;
            END LOOP;
        ELSIF item.relname = 'decision_supersessions' THEN
            -- #4995: append-only for an executor: read and append, never
            -- rewrite nor erase.
            FOREACH privilege IN ARRAY ARRAY['SELECT', 'INSERT'] LOOP
                IF NOT has_table_privilege(r, item.oid, privilege) THEN
                    violations := violations || format('missing %s on %s', privilege, item.relname);
                END IF;
            END LOOP;
            FOREACH privilege IN ARRAY ARRAY['UPDATE', 'DELETE'] LOOP
                IF has_table_privilege(r, item.oid, privilege) THEN
                    violations := violations || format('forbidden %s on %s', privilege, item.relname);
                END IF;
            END LOOP;
            IF has_any_column_privilege(r, item.oid, 'UPDATE') THEN
                violations := violations || format('forbidden UPDATE on a column of %s', item.relname);
            END IF;
        ELSIF item.relname IN ('human_effort','human_effort_aggregates','human_effort_state',
                               'human_effort_settings','human_effort_people',
                               'human_effort_responsibles') THEN
            -- #9801: private, no right at all (table or column).
            FOREACH privilege IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'] LOOP
                IF has_table_privilege(r, item.oid, privilege)
                   OR (privilege <> 'DELETE'
                       AND has_any_column_privilege(r, item.oid, privilege)) THEN
                    violations := violations || format('forbidden %s on %s', privilege, item.relname);
                END IF;
            END LOOP;
        ELSIF item.relname IN ('project_modules','host_release_operations','host_release_fences','host_release_fence_receipts','review_catch_up','schema_non_additive_migrations','schema_migrations') THEN
            IF NOT has_table_privilege(r, item.oid, 'SELECT') THEN
                violations := violations || format('missing SELECT on %s', item.relname);
            END IF;
            FOREACH privilege IN ARRAY ARRAY['INSERT', 'UPDATE', 'DELETE'] LOOP
                IF NOT (item.relname='schema_migrations' AND privilege='INSERT')
                   AND has_table_privilege(r, item.oid, privilege) THEN
                    violations := violations || format('forbidden %s on %s', privilege, item.relname);
                END IF;
            END LOOP;
            -- B1 : un droit de colonne laissé au rôle nommé (le REVOKE de
            -- table le nettoie normalement, mais l'audit reste fail-closed).
            FOREACH privilege IN ARRAY ARRAY['INSERT', 'UPDATE'] LOOP
                IF NOT (item.relname='schema_migrations' AND privilege='INSERT')
                   AND has_any_column_privilege(r, item.oid, privilege) THEN
                    violations := violations || format('forbidden %s on a column of %s',
                                                       privilege, item.relname);
                END IF;
            END LOOP;
        ELSE
            FOREACH privilege IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'] LOOP
                IF NOT has_table_privilege(r, item.oid, privilege) THEN
                    violations := violations || format('missing %s on table %s', privilege, item.relname);
                END IF;
            END LOOP;
        END IF;
    END LOOP;
    IF cardinality(violations) > 0 THEN
        RAISE EXCEPTION 'ROLE CONTRACT FAILED for %: %', r, array_to_string(violations, '; ');
    END IF;
    -- Not a violation: the event stream's cluster identity (0396). Executable
    -- by PUBLIC unless the server revoked them; then every resume is a reset.
    SELECT array_agg(f ORDER BY f) INTO missing FROM unnest(ARRAY[
        'pg_control_system()', 'pg_control_checkpoint()', 'pg_current_wal_lsn()',
        'pg_walfile_name(pg_lsn)']) f
     WHERE NOT has_function_privilege(r, f::regprocedure, 'EXECUTE');
    IF missing IS NOT NULL THEN
        RAISE WARNING 'role % may not execute %: event stream resumes will all reset; '
                      'as a superuser: GRANT EXECUTE ON FUNCTION % TO %',
                      r, array_to_string(missing, ', '), array_to_string(missing, ', '),
                      quote_ident(r);
    END IF;
END
$audit$;
COMMIT;
