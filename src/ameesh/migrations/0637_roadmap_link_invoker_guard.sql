-- SPDX-License-Identifier: AGPL-3.0-only
-- #9768 : propositions de liens des agents limités sans SECURITY DEFINER
-- exécutable.
--
-- ameesh: trigger compatible with previous code
--
-- La garde de 0632 appelait deux helpers SECURITY DEFINER pour lire le
-- registre privé et verrouiller la ligne du projet. Une connexion limitée ne
-- peut pas exécuter de telle fonction (audit _contrat-bureau.sql), et
-- l'exécutant non plus (audit role-executor.sql). La garde devient donc
-- invoker : elle lit limited_logins, session_bindings et agent_registry, que
-- le rejeu _bureau-droits.sql accorde déjà à la connexion limitée, plus
-- roadmap_projects et le journal des liens, que ce rejeu accorde aussi. Elle
-- vérifie elle-même l'identité inscrite, l'hôte, la délégation et la liaison
-- L41 active, puis force la proposition.
--
-- La sérialisation des versions ne dépend plus d'un verrou de ligne : un
-- verrou consultatif de transaction, de clé identique à celle de
-- `lock_project` (ameesh/roadmap_project_lock.py) et de
-- `roadmap_projects.sync_accepted`, ordonne les écritures de liens et la
-- synchronisation du canon. La connexion limitée n'a que SELECT sur
-- roadmap_projects : c'est le seul verrou qu'elle peut prendre sans recevoir
-- un droit d'écriture.
--
-- Le propriétaire du stockage garde le chemin humain historique. Tant que la
-- migration de #9762 n'est pas appliquée, il peut encore écrire sans
-- authority_version ; dès que sa fonction marqueur existe, la garde refuse
-- aussi ce cas, même si #9762 a remplacé l'ancienne fonction de garde avant
-- cette migration.
--
-- Les deux helpers de 0632 restent en place pour le code N-1 du propriétaire ;
-- le lot #9767 leur retire les droits EXECUTE non propriétaires. Plus aucune
-- garde ni appel Python ne les utilise.
--
-- #9747 (0635) a ajouté `verify` par décision signée dans l'ancienne fonction
-- de garde. Cette garde remplace la précédente : elle reprend ce chemin à
-- l'identique pour le propriétaire du stockage (aucune fonction SECURITY
-- DEFINER, la décision signée est l'autorité) afin que le remplacement du
-- trigger ne le perde pas. Le chemin N-1 sans marqueur ne vérifie jamais et
-- ne porte jamais de décision signée.

CREATE OR REPLACE FUNCTION ameesh_roadmap_link_invoker_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    s               text := TG_TABLE_SCHEMA;
    revision        text;
    definition      jsonb;
    current_version bigint;
    prior           text;
    prior_state     text;
    trusted         boolean;
    human           boolean;
    principal       text;
    enrolled_agent  text;
    enrolled_host   text;
    registered      boolean;
    v_aliases       text[];
    bound           boolean;
    proposal        record;
    content         text;
    scope           text;
    signer          text;
BEGIN
    -- Only the storage owner may use the legacy human path.
    trusted := current_user::regrole = (SELECT relowner FROM pg_class WHERE oid = TG_RELID);
    IF NEW.authority_version IS NULL THEN
        -- #9762 : sa fonction marqueur dit que le contrat est en vigueur,
        -- même si sa réécriture de la garde a été appliquée avant celle-ci.
        -- Le chemin N-1 ne vérifie jamais et ne porte jamais de décision
        -- signée (comme 0635) : ni l'un ni l'autre ne s'y invitent.
        IF trusted AND NEW.action <> 'verify' AND NEW.signed_decision IS NULL
           AND to_regprocedure(format(
                '%I.ameesh_roadmap_link_authority_required()', s)) IS NULL THEN
            RETURN NEW;
        END IF;
        -- `verify` sans marqueur est refusé comme toute version non 1, avec le
        -- même message que 0635 ; les autres écritures sans marqueur disent
        -- que le contrat de #9762 est en vigueur.
        IF NEW.action = 'verify' OR NEW.signed_decision IS NOT NULL THEN
            RAISE EXCEPTION 'unsupported link authority version';
        END IF;
        RAISE EXCEPTION 'project link authority version is required'
            USING ERRCODE = 'not_null_violation';
    END IF;
    IF NEW.authority_version IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'unsupported link authority version';
    END IF;
    NEW.created_at := clock_timestamp();
    NEW.signed_by := NULL;
    human := starts_with(NEW.actor, 'human:');
    principal := CASE WHEN human THEN NEW.actor ELSE 'agent:' || NEW.actor END;

    -- Same transaction-scoped key as lock_project and sync_accepted: the
    -- version series and the canonical revision are read and written under
    -- one order, without an UPDATE privilege on roadmap_projects.
    PERFORM pg_advisory_xact_lock(
        hashtextextended('ameesh:roadmap-project:' || NEW.project_id, 0));

    EXECUTE format('SELECT revision, definition FROM %I.roadmap_projects'
                   ' WHERE id = $1 AND active', s)
        INTO revision, definition USING NEW.project_id;
    EXECUTE format('SELECT coalesce(max(version), 0) FROM %I.roadmap_project_link_events'
                   ' WHERE project_id = $1', s)
        INTO current_version USING NEW.project_id;
    IF revision IS NULL OR revision IS DISTINCT FROM NEW.revision
       OR NEW.version <> current_version + 1 THEN
        RAISE EXCEPTION 'project link revision or version changed';
    END IF;
    IF human AND NEW.actor IS DISTINCT FROM definition->>'responsible'
       AND NOT (coalesce(definition->'delegates'->'links', '[]'::jsonb)
                @> jsonb_build_array(principal)) THEN
        RAISE EXCEPTION 'project link actor is not delegated' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.action <> 'verify' AND NEW.signed_decision IS NOT NULL THEN
        RAISE EXCEPTION 'a signed decision only verifies a proposed link';
    END IF;
    IF NEW.action = 'verify' AND NOT trusted THEN
        RAISE EXCEPTION 'project link verification is applied by the storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT human THEN
        -- The login is enrolled for one agent on one host. session_user, not
        -- current_user, so SET ROLE cannot borrow another enrollment.
        EXECUTE format('SELECT l.agent, l.host FROM %I.limited_logins l'
                       ' WHERE l.rolname = session_user', s)
            INTO enrolled_agent, enrolled_host;
        EXECUTE format('SELECT true, a.aliases FROM %I.agent_registry a'
                       ' WHERE a.name = $1 AND a.host = $2 AND a.retired_at IS NULL', s)
            INTO registered, v_aliases USING enrolled_agent, enrolled_host;
        IF enrolled_agent IS NULL OR registered IS NOT TRUE
           OR NEW.actor IS DISTINCT FROM enrolled_agent THEN
            RAISE EXCEPTION 'project link requires an authorized bound agent'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.session_bindings b'
                       ' WHERE b.id = $1 AND b.agent = $2 AND b.host = $3'
                       ' AND b.revoked_at IS NULL)', s)
            INTO bound USING NEW.binding_id, enrolled_agent, enrolled_host;
        IF NOT bound OR NEW.action NOT IN ('attach', 'detach') THEN
            RAISE EXCEPTION 'project link requires an authorized bound agent'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        -- A delegate may be written with the agent's former spelling: the
        -- registry aliases resolve to the same identity.
        IF NOT EXISTS (
            SELECT 1
              FROM jsonb_array_elements_text(
                       coalesce(definition->'delegates'->'links', '[]'::jsonb)) d(name)
             WHERE starts_with(d.name, 'agent:')
               AND (substr(d.name, 7) = enrolled_agent
                    OR substr(d.name, 7) = ANY (coalesce(v_aliases, '{}'::text[])))) THEN
            RAISE EXCEPTION 'project link requires an authorized bound agent'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NOT trusted THEN
        RAISE EXCEPTION 'human project link requires trusted storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.verification := CASE WHEN human THEN 'verified' ELSE 'proposed' END;
    EXECUTE format($q$SELECT version, revision, action, verification, actor
        FROM %I.roadmap_project_link_events
        WHERE project_id = $1 AND relation = $2 AND lot_id IS NOT DISTINCT FROM $3
          AND package_id IS NOT DISTINCT FROM $4 AND package_canon IS NOT DISTINCT FROM $5
        ORDER BY version DESC LIMIT 1$q$, s)
        INTO proposal
        USING NEW.project_id, NEW.relation, NEW.lot_id, NEW.package_id, NEW.package_canon;
    prior := proposal.action;
    prior_state := proposal.verification;
    IF NOT human AND NEW.action = 'detach' AND prior_state = 'verified' THEN
        RAISE EXCEPTION 'agent cannot detach a verified link'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.action = 'attach' AND prior IN ('attach', 'verify'))
       OR (NEW.action IN ('detach', 'verify') AND coalesce(prior, 'detach') = 'detach')
       OR (NEW.action = 'verify'
           AND (prior <> 'attach' OR prior_state IS DISTINCT FROM 'proposed')) THEN
        RAISE EXCEPTION 'project link state changed';
    END IF;
    IF NEW.action = 'verify' THEN
        -- Same content and clause as 0635: the signed decision covers the
        -- exact proposal, not a project or a target in general.
        content := concat_ws('|', 'ameesh-roadmap-verify/1', NEW.project_id, proposal.version::text,
                             proposal.revision, NEW.relation,
                             CASE WHEN NEW.lot_id IS NULL THEN 'package' ELSE 'lot' END,
                             coalesce(NEW.lot_id::text, NEW.package_id), coalesce(NEW.package_canon, ''),
                             proposal.actor);
        scope := 'roadmap-verify:' || NEW.project_id || '#' || proposal.version::text || '@'
                 || encode(sha256(convert_to(content, 'UTF8')), 'hex');
        EXECUTE format('SELECT %I.ameesh_roadmap_signed_decision($1,$2,$3)', s)
            INTO signer USING s, NEW.signed_decision, scope;
        IF signer IS NULL THEN
            RAISE EXCEPTION 'project link verification requires a signed owner decision for %', scope
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        NEW.signed_by := signer;
        NEW.verification := 'verified';
    END IF;
    RETURN NEW;
END $$;

-- The trigger keeps its name so #9762's tests and an operator's diagnosis
-- still find it; it calls the invoker guard, not the former definer helper.
DROP TRIGGER IF EXISTS roadmap_project_link_insert_guard ON roadmap_project_link_events;
CREATE TRIGGER roadmap_project_link_insert_guard BEFORE INSERT ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_invoker_guard();

-- The limited-login contract audits one guard per written table
-- (_contrat-bureau.sql). This one rechecks the row after the insert guard:
-- the actor is the enrolled agent and the event stays a proposal. It runs
-- after `roadmap_project_link_insert_guard` (zz sorts last).
CREATE OR REPLACE FUNCTION ameesh_roadmap_link_limited_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    marker oid := to_regrole('ameesh_login_limite');
    enrolled_agent text;
BEGIN
    IF marker IS NULL OR NOT EXISTS (
            SELECT FROM pg_auth_members
             WHERE roleid = marker
               AND member = to_regrole(quote_ident(session_user))) THEN
        RETURN NEW;
    END IF;
    EXECUTE format('SELECT l.agent FROM %I.limited_logins l WHERE l.rolname = session_user',
                   TG_TABLE_SCHEMA)
        INTO enrolled_agent;
    IF enrolled_agent IS NULL THEN
        RAISE EXCEPTION 'limited login % is not enrolled', session_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.actor IS DISTINCT FROM enrolled_agent
       OR NEW.verification IS DISTINCT FROM 'proposed' THEN
        RAISE EXCEPTION 'limited login %: link proposals for % only',
            session_user, enrolled_agent
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS zz_ameesh_limited_login ON roadmap_project_link_events;
CREATE TRIGGER zz_ameesh_limited_login BEFORE INSERT ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_limited_guard();
