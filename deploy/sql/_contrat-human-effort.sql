-- SPDX-License-Identifier: AGPL-3.0-only
-- #9801 audit seul OU inclus dans la transaction de role-human-effort.sql.
-- Superutilisateur, search_path du mesh, ON_ERROR_STOP ; aucune réparation ici.
--   PGOPTIONS='-c search_path=<schema mesh>' psql <DSN admin> -X \
--     -v ON_ERROR_STOP=1 [-v backup=<rôle de sauvegarde>] \
--     -f deploy/sql/_contrat-human-effort.sql
-- À relancer après chaque migration : le propriétaire des migrations possède le
-- schéma et peut y supprimer un objet ; l'audit le voit.
\set ON_ERROR_STOP on
\if :{?owner}
\else
  \set owner ameesh_human_effort
\endif
\if :{?readers}
\else
  \set readers ameesh_human_effort_readers
\endif
\if :{?runtime}
\else
  \set runtime ''
\endif
\if :{?backup}
\else
  \set backup ''
\endif
SET lock_timeout = '10s';
SET statement_timeout = '30s';
SELECT set_config('ameesh.he_owner', :'owner', false),
       set_config('ameesh.he_readers', :'readers', false),
       set_config('ameesh.he_runtime', :'runtime', false),
       set_config('ameesh.he_backup', :'backup', false) \g /dev/null
DO $audit$
DECLARE
    o text := current_setting('ameesh.he_owner');
    g text := current_setting('ameesh.he_readers');
    r text := nullif(current_setting('ameesh.he_runtime'), '');
    b text := nullif(current_setting('ameesh.he_backup'), '');
    s text := current_schema();
    tables text[] := ARRAY['human_effort', 'human_effort_aggregates', 'human_effort_state',
                           'human_effort_settings', 'human_effort_people',
                           'human_effort_responsibles'];
    -- fonction → appelants admis (en plus du propriétaire)
    runtime_fns text[] := ARRAY['ameesh_human_effort_enabled()',
                                'ameesh_human_effort_resume(integer)',
                                'ameesh_human_effort_replace(date,jsonb)',
                                'ameesh_human_effort_purge()',
                                'ameesh_human_effort_aggregates()'];
    reader_fn text := 'ameesh_human_effort_profile(text,text)';
    switch_fn text := 'ameesh_human_effort_switch()';
    privileges text[] := ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE',
                               'REFERENCES', 'TRIGGER'];
    errors text[] := '{}';
    t text;
    f text;
    rel oid;
    fn oid;
    p text;
    item record;
    allowed boolean;
    enrolled text[] := '{}';
BEGIN
    IF s IS NULL OR s IN ('pg_catalog', 'information_schema') THEN
        RAISE EXCEPTION 'human_effort contract: no mesh schema in search_path';
    END IF;
    IF current_setting('server_version_num')::int < 160000 THEN
        RAISE EXCEPTION 'human_effort contract: PostgreSQL 16 or later required (system_user)';
    END IF;
    IF current_setting('server_version_num')::int >= 170000 THEN
        privileges := privileges || 'MAINTAIN'::text;
    END IF;
    IF r IS NULL THEN
        SELECT c.relowner::regrole::text INTO r FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = s AND c.relname = 'agent_registry';
    END IF;
    r := trim(both '"' from r);
    IF to_regclass(format('%I.human_effort_people', s)) IS NOT NULL THEN
        EXECUTE format('SELECT coalesce(array_agg(login::text), ''{}'') FROM %I.human_effort_people', s)
           INTO enrolled;
    END IF;
    IF r IS NULL OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
        RAISE EXCEPTION 'human_effort contract: runtime role unknown';
    END IF;
    IF o IN (g, r) OR g = r OR b IN (o, g, r) THEN
        RAISE EXCEPTION 'human_effort contract: owner, readers, runtime and backup must differ';
    END IF;

    -- Le propriétaire : NOLOGIN, sans attribut, sans membre (personne ne peut
    -- devenir lui) ; le rôle applicatif n'est ni superutilisateur ni membre.
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = o AND NOT rolcanlogin
                     AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb
                     AND NOT rolreplication AND NOT rolbypassrls) THEN
        errors := errors || format('owner %s missing, LOGIN or privileged', o);
    END IF;
    IF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles x ON x.oid = m.roleid
                WHERE x.rolname = o) THEN
        errors := errors || format('owner %s has members', o);
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = g AND NOT rolcanlogin
                     AND NOT rolsuper AND NOT rolcreaterole AND NOT rolbypassrls) THEN
        errors := errors || format('readers %s missing, LOGIN or privileged', g);
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = r AND (rolsuper OR rolbypassrls)) THEN
        errors := errors || format('runtime %s is superuser or bypasses RLS', r);
    END IF;
    IF current_setting('server_version_num')::int < 160000
       AND EXISTS (SELECT FROM pg_roles WHERE rolname = r AND rolcreaterole) THEN
        errors := errors || format('runtime %s has CREATEROLE before PostgreSQL 16', r);
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = o) AND pg_has_role(r, o, 'MEMBER') THEN
        errors := errors || format('runtime %s can become owner %s', r, o);
    END IF;

    -- Tables : au propriétaire, et à personne d'autre (hors superutilisateurs
    -- et, en lecture seule, le rôle de sauvegarde déclaré).
    FOREACH t IN ARRAY tables LOOP
        rel := to_regclass(format('%I.%I', s, t));
        IF rel IS NULL THEN
            errors := errors || format('table %s missing', t);
            CONTINUE;
        END IF;
        IF (SELECT relowner::regrole::text FROM pg_class WHERE oid = rel)
           IS DISTINCT FROM quote_ident(o) THEN
            errors := errors || format('table %s not owned by %s', t, o);
        END IF;
        FOR item IN SELECT rolname, oid FROM pg_roles
                     WHERE NOT rolsuper AND rolname <> o AND rolname !~ '^pg_' LOOP
            FOREACH p IN ARRAY privileges LOOP
                allowed := coalesce(item.rolname = b, false) AND p = 'SELECT';
                IF NOT allowed AND (has_table_privilege(item.oid, rel, p)
                   OR (p IN ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES')
                       AND has_any_column_privilege(item.oid, rel, p))) THEN
                    errors := errors || format('%s on %s through %s', p, t, item.rolname);
                END IF;
            END LOOP;
        END LOOP;
        FOREACH p IN ARRAY privileges LOOP
            IF has_table_privilege('public', rel, p)
               OR (p IN ('SELECT', 'INSERT', 'UPDATE', 'REFERENCES')
                   AND has_any_column_privilege('public', rel, p)) THEN
                errors := errors || format('%s on %s through PUBLIC', p, t);
            END IF;
        END LOOP;
    END LOOP;
    IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgname = 'human_effort_switch'
                     AND tgrelid = to_regclass(format('%I.human_effort', s))
                     AND tgenabled = 'O'
                     AND tgfoid = to_regprocedure(format('%I.%s', s, switch_fn))) THEN
        errors := errors || 'collection switch trigger missing or disabled'::text;
    END IF;

    -- Fonctions : au propriétaire, search_path fixé, chacune exécutable par
    -- son seul appelant (le rôle applicatif ou le groupe des humains enrôlés).
    FOREACH f IN ARRAY runtime_fns || ARRAY[reader_fn, switch_fn] LOOP
        fn := to_regprocedure(format('%I.%s', s, f));
        IF fn IS NULL THEN
            errors := errors || format('function %s missing', f);
            CONTINUE;
        END IF;
        IF (SELECT proowner::regrole::text FROM pg_proc WHERE oid = fn)
           IS DISTINCT FROM quote_ident(o) THEN
            errors := errors || format('function %s not owned by %s', f, o);
        END IF;
        IF (SELECT proconfig FROM pg_proc WHERE oid = fn)
           IS DISTINCT FROM ARRAY['search_path=pg_catalog, pg_temp'] THEN
            errors := errors || format('function %s search_path not pinned', f);
        END IF;
        IF (SELECT prosecdef FROM pg_proc WHERE oid = fn) IS DISTINCT FROM (f <> switch_fn) THEN
            errors := errors || format('function %s SECURITY DEFINER flag changed', f);
        END IF;
        IF has_function_privilege('public', fn, 'EXECUTE') THEN
            errors := errors || format('PUBLIC executes %s', f);
        END IF;
        FOR item IN SELECT rolname, oid FROM pg_roles
                     WHERE NOT rolsuper AND rolname <> o AND rolname !~ '^pg_' LOOP
            IF has_function_privilege(item.oid, fn, 'EXECUTE') THEN
                allowed := CASE WHEN f = ANY (runtime_fns) THEN pg_has_role(item.oid, r, 'MEMBER')
                                WHEN f = reader_fn THEN item.rolname = g OR item.rolname = ANY (enrolled)
                                ELSE false END;
                IF NOT allowed THEN
                    errors := errors || format('EXECUTE %s through %s', f, item.rolname);
                END IF;
            END IF;
        END LOOP;
    END LOOP;
    -- La lecture exige la preuve SCRAM du login de session (system_user).
    IF to_regprocedure(format('%I.%s', s, reader_fn)) IS NOT NULL
       AND (SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure(format('%I.%s', s, reader_fn)))
           NOT LIKE '%if system_user is distinct from ''scram-sha-256:'' || session_user::text then%' THEN
        errors := errors || format('function %s does not require a SCRAM proof of session_user', reader_fn);
    END IF;
    IF to_regprocedure(format('%I.%s', s, runtime_fns[1])) IS NOT NULL
       AND NOT has_function_privilege(r, to_regprocedure(format('%I.%s', s, runtime_fns[1])), 'EXECUTE') THEN
        errors := errors || format('runtime %s cannot run the collection', r);
    END IF;

    -- Identités humaines : chaque membre du groupe est une connexion enrôlée,
    -- et inversement ; personne d'autre ne peut devenir cette connexion, et
    -- elle-même ne peut devenir ni le rôle applicatif ni le propriétaire.
    IF to_regclass(format('%I.human_effort_people', s)) IS NOT NULL THEN
        FOR item IN EXECUTE format(
            'SELECT p.login::text AS login, x.oid, x.rolcanlogin, x.rolsuper, x.rolcreaterole,'
            '       x.rolbypassrls, x.rolreplication'
            '  FROM %I.human_effort_people p LEFT JOIN pg_roles x ON x.rolname = p.login', s) LOOP
            IF item.oid IS NULL THEN
                errors := errors || format('enrolled login %s missing', item.login);
                CONTINUE;
            END IF;
            IF NOT item.rolcanlogin OR item.rolsuper OR item.rolcreaterole
               OR item.rolbypassrls OR item.rolreplication THEN
                errors := errors || format('enrolled login %s is not a plain LOGIN', item.login);
            END IF;
            IF (SELECT rolpassword FROM pg_authid WHERE oid = item.oid) IS NULL
               OR (SELECT rolpassword FROM pg_authid WHERE oid = item.oid) NOT LIKE 'SCRAM-SHA-256$%' THEN
                errors := errors || format('enrolled login %s has no SCRAM-SHA-256 verifier', item.login);
            END IF;
            IF item.login IN (o, g, r) OR item.login = b THEN
                errors := errors || format('enrolled login %s is a service role', item.login);
            END IF;
            IF NOT pg_has_role(item.oid, g, 'USAGE') THEN
                errors := errors || format('enrolled login %s not in %s', item.login, g);
            END IF;
            IF EXISTS (SELECT FROM pg_auth_members m WHERE m.roleid = item.oid) THEN
                errors := errors || format('someone can become enrolled login %s', item.login);
            END IF;
            IF EXISTS (SELECT FROM pg_auth_members m JOIN pg_roles x ON x.oid = m.roleid
                        WHERE m.member = item.oid AND x.rolname <> g) THEN
                errors := errors || format('enrolled login %s belongs to another role', item.login);
            END IF;
        END LOOP;
        FOR item IN EXECUTE format(
            'SELECT x.rolname::text AS login FROM pg_auth_members m'
            '  JOIN pg_roles grp ON grp.oid = m.roleid AND grp.rolname = $1'
            '  JOIN pg_roles x ON x.oid = m.member'
            ' WHERE NOT EXISTS (SELECT FROM %I.human_effort_people p WHERE p.login = x.rolname)', s)
            USING g LOOP
            errors := errors || format('member %s of %s is not enrolled', item.login, g);
        END LOOP;
    END IF;

    -- pg_hba (fichier sur disque) : une règle qui admettrait un login enrôlé
    -- sans SCRAM n'ouvre pas le profil (la fonction exige la preuve), mais
    -- l'humain y serait refusé. Signalé, sans refus.
    IF cardinality(enrolled) > 0 THEN
        FOR item IN SELECT h.line_number, h.type, h.user_name, h.auth_method, h.error
                      FROM pg_hba_file_rules h
                     WHERE h.error IS NOT NULL
                        OR (h.database IS DISTINCT FROM ARRAY['replication']
                            AND h.auth_method NOT IN ('scram-sha-256', 'reject')
                            AND (h.user_name && (ARRAY['all', '+' || g] || enrolled
                                                 || array(SELECT '+' || e FROM unnest(enrolled) e))
                                 OR EXISTS (SELECT FROM unnest(h.user_name) u
                                             WHERE u LIKE '/%'))) LOOP
            RAISE WARNING 'human_effort: pg_hba line % (% %, %) %', item.line_number, item.type,
                array_to_string(item.user_name, ','), item.auth_method,
                coalesce('unreadable: ' || item.error,
                         'may admit an enrolled login without SCRAM: its profile reads are refused there');
        END LOOP;
    END IF;

    IF cardinality(errors) > 0 THEN
        RAISE EXCEPTION 'human_effort contract refused: %', array_to_string(errors, '; ');
    END IF;
END
$audit$;
