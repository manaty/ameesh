-- SPDX-License-Identifier: AGPL-3.0-only
-- 0632's PUBLIC revoke does not remove grants inherited from the migration
-- owner's default privileges. Neither executors nor limited logins may run
-- SECURITY DEFINER functions under their current contracts.
DO $revoke$
DECLARE item record;
BEGIN
    FOR item IN
        SELECT p.oid::regprocedure AS fn, a.grantee
          FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
          CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
         WHERE n.nspname = current_schema()
           AND p.oid IN (
               to_regprocedure(format('%I.ameesh_roadmap_link_agent_authorized(text,text,text,bigint)', current_schema())),
               to_regprocedure(format('%I.ameesh_roadmap_link_lock_project(text,text)', current_schema())))
           AND a.grantee <> p.proowner AND a.privilege_type = 'EXECUTE'
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %1$s FROM %2$s', item.fn,
            CASE WHEN item.grantee = 0 THEN 'PUBLIC'
                 ELSE quote_ident(pg_get_userbyid(item.grantee)) END);
    END LOOP;
END
$revoke$;
