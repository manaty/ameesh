-- SPDX-License-Identifier: AGPL-3.0-only
-- rejeu-exempte: superuser only: creates the NOLOGIN owner and readers roles and the human LOGIN roles, transfers the human_effort tables and functions to the owner and revokes every other right. The migration owner can neither create roles nor give its own tables away; the administrator (bureau) applies it with _contrat-human-effort.sql (#9801).
-- #9801 (manaty/ameesh#7098) : frontière en base de l'effort humain (0641, 0644).
-- Installation BUREAU uniquement, superutilisateur PostgreSQL :
--   PGOPTIONS='-c search_path=<schema mesh>' psql <DSN admin> -X \
--     -v ON_ERROR_STOP=1 -f deploy/sql/role-human-effort.sql
-- Transactionnel, idempotent ; finit par l'audit _contrat-human-effort.sql
-- (un refus annule tout, interrupteur compris).
--
-- Ce que fait l'installation :
-- * rôle propriétaire NOLOGIN `owner` (défaut ameesh_human_effort), sans
--   membre : il reçoit les six tables human_effort* et les sept fonctions ;
--   tout autre droit sur elles est retiré (rôle applicatif, exécutants,
--   PUBLIC, sauvegarde : la réinscription de la sauvegarde le lui rend) ;
-- * le rôle applicatif `runtime` (défaut : propriétaire de agent_registry)
--   exécute seulement la collecte, la purge et l'agrégat anonyme ;
-- * le groupe NOLOGIN `readers` (défaut ameesh_human_effort_readers)
--   exécute seulement ameesh_human_effort_profile.
--
-- Gestes optionnels, dans la même transaction (variables psql) :
-- * enrôler un humain : -v login=<rôle> -v person=human:<id> -v verifier=<SCRAM>
--   Le rôle de connexion est créé LOGIN, membre du seul groupe `readers`, sans
--   autre droit. `verifier` est le vérificateur SCRAM-SHA-256 produit par
--   l'humain lui-même (`ameesh effort enroll`) : le bureau ne voit jamais le
--   secret, un agent ne peut donc pas endosser cette identité. Un texte en
--   clair est refusé. Ré-enrôler la même personne change son vérificateur.
-- * retirer un humain : -v unenroll=<rôle>
-- * responsable d'un projet (recopié de sa fiche Application du canon) :
--   -v project=<projet> -v responsible=human:<id> ; responsible vide le retire.
-- * interrupteur de la collecte nominative : -v collection=on|off.
--
-- Après chaque migration qui touche ces objets : relancer ce script (ou au
-- moins l'audit) ; le propriétaire des migrations possède le schéma et peut
-- y supprimer un objet, il ne peut pas en lire le contenu.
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
\if :{?login}
\else
  \set login ''
\endif
\if :{?person}
\else
  \set person ''
\endif
\if :{?verifier}
\else
  \set verifier ''
\endif
\if :{?unenroll}
\else
  \set unenroll ''
\endif
\if :{?project}
\else
  \set project ''
\endif
\if :{?responsible}
\else
  \set responsible ''
\endif
\if :{?collection}
\else
  \set collection ''
\endif
BEGIN;
SET LOCAL lock_timeout = '30s';
SET LOCAL statement_timeout = '90s';
SELECT set_config('ameesh.he_owner', :'owner', true),
       set_config('ameesh.he_readers', :'readers', true),
       set_config('ameesh.he_runtime', :'runtime', true),
       set_config('ameesh.he_login', :'login', true),
       set_config('ameesh.he_person', :'person', true),
       set_config('ameesh.he_verifier', :'verifier', true),
       set_config('ameesh.he_unenroll', :'unenroll', true),
       set_config('ameesh.he_project', :'project', true),
       set_config('ameesh.he_responsible', :'responsible', true),
       set_config('ameesh.he_collection', :'collection', true) \g /dev/null
DO $install$
DECLARE
    o text := current_setting('ameesh.he_owner');
    g text := current_setting('ameesh.he_readers');
    r text := nullif(current_setting('ameesh.he_runtime'), '');
    login text := nullif(current_setting('ameesh.he_login'), '');
    person text := nullif(current_setting('ameesh.he_person'), '');
    verifier text := nullif(current_setting('ameesh.he_verifier'), '');
    unenroll text := nullif(current_setting('ameesh.he_unenroll'), '');
    project text := nullif(btrim(current_setting('ameesh.he_project')), '');
    responsible text := nullif(btrim(current_setting('ameesh.he_responsible')), '');
    collection text := nullif(current_setting('ameesh.he_collection'), '');
    s text := current_schema();
    cutoff text := '((now() AT TIME ZONE ''UTC'')::date - interval ''12 months'')::date';
    name_re text := '^[a-z][a-z0-9_]{0,62}$';
    t text;
    f text;
    rel regclass;
    fn regprocedure;
    who record;
    previous text;
BEGIN
    IF NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) THEN
        RAISE EXCEPTION 'role-human-effort.sql: apply as a PostgreSQL superuser';
    END IF;
    IF current_setting('server_version_num')::int < 160000 THEN
        RAISE EXCEPTION 'role-human-effort.sql: PostgreSQL 16 or later required (system_user proves the SCRAM login)';
    END IF;
    IF s IS NULL OR s IN ('pg_catalog', 'information_schema')
       OR to_regclass(format('%I.human_effort_people', s)) IS NULL THEN
        RAISE EXCEPTION 'role-human-effort.sql: mesh schema with migration 0644 required';
    END IF;
    IF r IS NULL THEN
        SELECT c.relowner::regrole::text INTO r FROM pg_class c
         WHERE c.oid = format('%I.agent_registry', s)::regclass;
    END IF;
    r := trim(both '"' from r);
    IF o !~ name_re OR g !~ name_re OR o = g OR r IN (o, g)
       OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
        RAISE EXCEPTION 'role-human-effort.sql: invalid owner/readers/runtime';
    END IF;

    -- 1. Rôles de service.
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = o) THEN
        EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', o);
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = g) THEN
        EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', g);
    END IF;
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I, %I', s, o, g);

    -- 2. Fonctions (recréées à l'identique à chaque passage), SECURITY DEFINER,
    -- search_path = pg_catalog, pg_temp : chaque table est qualifiée par le
    -- schéma du mesh, aucun objet que l'appelant crée dans ce schéma ne peut
    -- en masquer un ni capter un appel (surcharge, opérateur).
    -- La garde de 0641, qualifiée : appelée depuis une fonction ci-dessous, elle
    -- hérite de son search_path (pg_catalog, pg_temp).
    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_switch() returns trigger
language plpgsql set search_path = pg_catalog, pg_temp as $fn$
begin
    if not coalesce((select collection_enabled from %1$I.human_effort_settings
                      where singleton), false) then
        raise exception 'human_effort: collecte nominative éteinte (#9777, allumage par #9801)'
            using errcode = 'insufficient_privilege';
    end if;
    return new;
end
$fn$$ddl$, s);

    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_enabled() returns boolean
language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select coalesce((select collection_enabled from %1$I.human_effort_settings
                      where singleton), false)
$fn$$ddl$, s);

    -- Point de départ d'une collecte : `p_days` jours, sinon la veille du
    -- dernier jour collecté, jamais avant la conservation.
    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_resume(p_days integer)
returns table(since_day date, cutoff date)
language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select greatest(coalesce((now() AT TIME ZONE 'UTC')::date - p_days,
                             (select collected_through - 1 from %1$I.human_effort_state),
                             %2$s), %2$s),
           %2$s
$fn$$ddl$, s, cutoff);

    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_replace(p_since date, p_rows jsonb)
returns integer
language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    written integer;
begin
    if p_since is null or jsonb_typeof(p_rows) is distinct from 'array' then
        raise exception 'human_effort: replace(since_day, rows[])';
    end if;
    perform pg_advisory_xact_lock(hashtext('ameesh-human-effort'));
    delete from %1$I.human_effort where day >= p_since;
    insert into %1$I.human_effort (person, work_item_id, day, project, team,
                                   lot_type, minutes, traces, bounded)
    select r.person, r.lot, r.day, coalesce(r.project, ''), coalesce(r.team, ''),
           coalesce(r.lot_type, ''), round(r.minutes::numeric, 1), r.traces,
           coalesce(r.bounded, false)
      from jsonb_to_recordset(p_rows) as r(
           person text, lot bigint, day date, project text, team text,
           lot_type text, minutes float8, traces int, bounded boolean)
     where r.day >= p_since and r.day >= %2$s;
    get diagnostics written = row_count;
    -- Le curseur n'avance que si la fenêtre part au plus tard de son point de
    -- reprise : une fenêtre courte ne saute jamais des jours non collectés.
    insert into %1$I.human_effort_state (singleton, collected_through)
    select true, (now() AT TIME ZONE 'UTC')::date
     where p_since <= greatest(coalesce(
           (select collected_through - 1 from %1$I.human_effort_state), %2$s), %2$s)
    on conflict (singleton) do update
       set collected_through = excluded.collected_through;
    return written;
end
$fn$$ddl$, s, cutoff);

    -- Verse dans l'agrégat (sans le nom ni le lot) puis efface, en une
    -- instruction, le détail plus vieux que la conservation.
    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_purge()
returns table(deleted bigint, cutoff date)
language plpgsql security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    n bigint;
begin
    perform pg_advisory_xact_lock(hashtext('ameesh-human-effort'));
    with gone as (
        delete from %1$I.human_effort where day < %2$s
        returning team, lot_type, date_trunc('month', day)::date as month, minutes
    ), added as (
        insert into %1$I.human_effort_aggregates as a (team, lot_type, month, minutes, entries)
        select g.team, g.lot_type, g.month, sum(g.minutes), count(*)
          from gone g group by g.team, g.lot_type, g.month
        on conflict (team, lot_type, month) do update
           set minutes = a.minutes + excluded.minutes,
               entries = a.entries + excluded.entries
        returning 1
    )
    select count(*) into n from gone;
    return query select n, %2$s;
end
$fn$$ddl$, s, cutoff);

    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_aggregates()
returns table(team text, lot_type text, month date, minutes numeric, entries bigint)
language sql stable security definer set search_path = pg_catalog, pg_temp as $fn$
    select a.team, a.lot_type, a.month, a.minutes, a.entries
      from %1$I.human_effort_aggregates a
     order by a.month, a.team, a.lot_type
$fn$$ddl$, s);

    -- Le profil d'UNE personne. Qui lit : `session_user` enrôlé dans
    -- `human_effort_people` (jamais un argument ; `current_user` est ici le
    -- propriétaire). La personne lit tout son profil ou un projet ; un autre
    -- humain seulement le projet dont il est le responsable. Tout refus est
    -- levé avant de lire le détail et ne dit pas si la personne a des données.
    -- `session_user` ne suffit pas : une règle pg_hba `trust`, `peer` ou
    -- `ident` (ou un superutilisateur par SET SESSION AUTHORIZATION) donne ce
    -- login sans son secret. `system_user` (PostgreSQL 16) dit comment la
    -- session s'est authentifiée : seule une preuve SCRAM-SHA-256 de CE login
    -- est admise, quel que soit le chemin (règle pg_hba, relais).
    execute format($ddl$
create or replace function %1$I.ameesh_human_effort_profile(p_person text, p_project text)
returns jsonb
language plpgsql stable security definer set search_path = pg_catalog, pg_temp as $fn$
declare
    viewer text;
    target text;
    proj text := nullif(btrim(coalesce(p_project, '')), '');
    rows jsonb;
begin
    if system_user is distinct from 'scram-sha-256:' || session_user::text then
        raise exception 'human_effort: this session did not prove the login''s secret (SCRAM-SHA-256 required)'
            using errcode = 'insufficient_privilege';
    end if;
    select p.person into viewer from %1$I.human_effort_people p
     where p.login = session_user;
    if viewer is null then
        raise exception 'human_effort: this login is not an enrolled human'
            using errcode = 'insufficient_privilege';
    end if;
    target := coalesce(nullif(btrim(coalesce(p_person, '')), ''), viewer);
    if target !~ '^human:[^?[:space:]]+$' then
        raise exception 'human_effort: person must be human:<id>'
            using errcode = 'insufficient_privilege';
    end if;
    if target <> viewer and (proj is null or not exists (
            select 1 from %1$I.human_effort_responsibles r
             where r.project = proj and r.person = viewer)) then
        raise exception 'human_effort: only the person, or the responsible of the project for that project'
            using errcode = 'insufficient_privilege';
    end if;
    select coalesce(jsonb_agg(jsonb_build_object(
               'lot', e.work_item_id, 'day', e.day::text, 'project', e.project,
               'team', e.team, 'lot_type', e.lot_type, 'minutes', e.minutes,
               'traces', e.traces, 'bounded', e.bounded)
             order by e.day, e.work_item_id), '[]'::jsonb)
      into rows
      from %1$I.human_effort e
     where e.person = target and (proj is null or e.project = proj)
       and e.day >= %2$s;
    return jsonb_build_object('person', target, 'project', proj, 'viewer', viewer,
                              'cutoff', (%2$s)::text, 'rows', rows);
end
$fn$$ddl$, s, cutoff);

    -- 3. Propriété : tables et fonctions au rôle propriétaire. ALTER OWNER
    -- reporte au nouveau propriétaire les droits de l'ancien ; CREATE sur le
    -- schéma n'est prêté que le temps du transfert.
    EXECUTE format('GRANT CREATE ON SCHEMA %I TO %I', s, o);
    FOREACH t IN ARRAY ARRAY['human_effort', 'human_effort_aggregates', 'human_effort_state',
                             'human_effort_settings', 'human_effort_people',
                             'human_effort_responsibles'] LOOP
        rel := format('%I.%I', s, t)::regclass;
        EXECUTE format('ALTER TABLE %s OWNER TO %I', rel, o);
        -- Tout autre droit, de table et de colonne, est retiré.
        FOR who IN SELECT DISTINCT a.grantee FROM pg_class c, aclexplode(c.relacl) a
                    WHERE c.oid = rel AND a.grantee <> c.relowner LOOP
            EXECUTE format('REVOKE ALL ON %s FROM %s', rel,
                           CASE WHEN who.grantee = 0 THEN 'PUBLIC'
                                ELSE quote_ident(pg_get_userbyid(who.grantee)) END);
        END LOOP;
        FOR who IN SELECT DISTINCT x.attname, a.grantee FROM pg_attribute x, aclexplode(x.attacl) a
                    WHERE x.attrelid = rel AND x.attnum > 0 AND NOT x.attisdropped LOOP
            EXECUTE format('REVOKE ALL (%I) ON %s FROM %s', who.attname, rel,
                           CASE WHEN who.grantee = 0 THEN 'PUBLIC'
                                ELSE quote_ident(pg_get_userbyid(who.grantee)) END);
        END LOOP;
    END LOOP;
    FOREACH f IN ARRAY ARRAY['ameesh_human_effort_switch()', 'ameesh_human_effort_enabled()',
                             'ameesh_human_effort_resume(integer)',
                             'ameesh_human_effort_replace(date,jsonb)',
                             'ameesh_human_effort_purge()', 'ameesh_human_effort_aggregates()',
                             'ameesh_human_effort_profile(text,text)'] LOOP
        fn := format('%I.%s', s, f)::regprocedure;
        EXECUTE format('ALTER FUNCTION %s OWNER TO %I', fn, o);
        EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', fn);
        FOR who IN SELECT DISTINCT a.grantee FROM pg_proc p, aclexplode(p.proacl) a
                    WHERE p.oid = fn AND a.grantee NOT IN (0, p.proowner) LOOP
            EXECUTE format('REVOKE ALL ON FUNCTION %s FROM %I', fn, pg_get_userbyid(who.grantee));
        END LOOP;
        IF f = 'ameesh_human_effort_profile(text,text)' THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', fn, g);
        ELSIF f <> 'ameesh_human_effort_switch()' THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', fn, r);
        END IF;
    END LOOP;
    EXECUTE format('REVOKE CREATE ON SCHEMA %I FROM %I', s, o);

    -- 4. Retirer un humain.
    IF unenroll IS NOT NULL THEN
        -- Seulement un login enrôlé : une faute de frappe (le rôle applicatif,
        -- un autre compte) ne désactive jamais un rôle étranger.
        EXECUTE format('DELETE FROM %I.human_effort_people WHERE login = $1 RETURNING login', s)
           INTO previous USING unenroll;
        IF previous IS NULL OR unenroll IN (o, g, r) THEN
            RAISE EXCEPTION 'unenroll: % is not an enrolled human login', unenroll;
        END IF;
        previous := NULL;
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = unenroll) THEN
            EXECUTE format('REVOKE %I FROM %I', g, unenroll);
            EXECUTE format('ALTER ROLE %I NOLOGIN PASSWORD NULL', unenroll);
        END IF;
    END IF;

    -- 5. Enrôler un humain (vérificateur SCRAM seulement, jamais le secret).
    IF login IS NOT NULL OR person IS NOT NULL OR verifier IS NOT NULL THEN
        IF login IS NULL OR login !~ name_re OR login IN (o, g, r)
           OR person IS NULL OR person !~ '^human:[^?[:space:]]+$'
           OR verifier IS NULL
           OR verifier !~ '^SCRAM-SHA-256\$[0-9]{4,7}:[A-Za-z0-9+/]+=*\$[A-Za-z0-9+/]+=*:[A-Za-z0-9+/]+=*$' THEN
            RAISE EXCEPTION 'enrollment needs login (a-z0-9_), person human:<id> and a SCRAM-SHA-256 verifier (never a password)';
        END IF;
        EXECUTE format('SELECT login::text FROM %I.human_effort_people WHERE person = $1', s)
           INTO previous USING person;
        IF previous IS NOT NULL AND previous <> login THEN
            RAISE EXCEPTION 'person % is already enrolled as login %', person, previous;
        END IF;
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = login) THEN
            -- Jamais l'adoption d'un rôle existant étranger : seulement le même.
            IF previous IS NULL THEN
                RAISE EXCEPTION 'role % already exists and is not enrolled for %', login, person;
            END IF;
        ELSE
            EXECUTE format('CREATE ROLE %I LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', login);
        END IF;
        EXECUTE format('ALTER ROLE %I LOGIN PASSWORD %L', login, verifier);
        EXECUTE format('ALTER ROLE %I SET search_path = %I, pg_temp', login, s);
        EXECUTE format('GRANT %I TO %I WITH INHERIT TRUE, SET FALSE', g, login);
        EXECUTE format('INSERT INTO %I.human_effort_people (login, person) VALUES ($1, $2)'
                       ' ON CONFLICT (login) DO UPDATE SET person = excluded.person,'
                       ' enrolled_at = now()', s) USING login, person;
    END IF;

    -- 6. Responsable d'un projet.
    IF project IS NOT NULL THEN
        IF responsible IS NULL THEN
            EXECUTE format('DELETE FROM %I.human_effort_responsibles WHERE project = $1', s)
              USING project;
        ELSIF responsible !~ '^human:[^?[:space:]]+$' THEN
            RAISE EXCEPTION 'responsible must be human:<id>';
        ELSE
            EXECUTE format('INSERT INTO %I.human_effort_responsibles (project, person)'
                           ' VALUES ($1, $2) ON CONFLICT (project) DO UPDATE'
                           ' SET person = excluded.person, recorded_at = now()', s)
              USING project, responsible;
        END IF;
    ELSIF responsible IS NOT NULL THEN
        RAISE EXCEPTION 'responsible needs project';
    END IF;

    -- 7. Interrupteur de la collecte nominative.
    IF collection IS NOT NULL THEN
        IF collection NOT IN ('on', 'off') THEN
            RAISE EXCEPTION 'collection must be on or off';
        END IF;
        EXECUTE format('INSERT INTO %I.human_effort_settings (singleton, collection_enabled)'
                       ' VALUES (true, $1) ON CONFLICT (singleton) DO UPDATE'
                       ' SET collection_enabled = excluded.collection_enabled,'
                       ' changed_at = now()', s) USING collection = 'on';
    END IF;
END
$install$;
\ir _contrat-human-effort.sql
COMMIT;
