-- SPDX-License-Identifier: AGPL-3.0-only
-- #9898 (manaty/ameesh#7205, suite #9802/#9747) : un agent lié vérifie une
-- proposition de lien avec une approbation du PM, sans décision signée.
--
-- 1. `roadmap_project_link_events.approval` journalise la référence
--    d'approbation `{human, at, ref}` d'une vérification déléguée et
--    `delegated` dit que l'événement vient de ce chemin (jamais d'une
--    signature). Les deux colonnes sont additives : les lignes antérieures
--    gardent `approval = NULL` et `delegated = false`.
-- 2. La garde d'insertion admet `verify` pour un agent déclaré dans
--    `delegates.links`, avec sa liaison L41 active, son login limité inscrit,
--    son hôte enregistré et une approbation exacte. `approval.human` nomme le
--    responsable de la carte ou un humain de `delegates.links`, la carte
--    restant l'autorité déléguée. Aucun agent ne peut utiliser
--    `signed_decision` ; le chemin humain signé est inchangé.
-- 3. La garde de connexion limitée (0637) admet désormais l'événement
--    `verified` de ce seul chemin délégué, et continue de refuser tout le
--    reste.
--
-- Additive : deux colonnes nulles et deux gardes remplacées. Le code N-1
-- n'écrit jamais `verify` ni d'approbation ; ses écritures (et la N-1
-- propriétaire sans `authority_version`, déjà fermée par 0634) restent
-- inchangées. Aucune fonction SECURITY DEFINER n'est créée.

ALTER TABLE roadmap_project_link_events
    ADD COLUMN approval jsonb,
    ADD COLUMN delegated boolean NOT NULL DEFAULT false;

-- ameesh: constraint not tightened
-- Les trois CHECK ne portent que sur les colonnes neuves `approval` et
-- `delegated` : sur les lignes antérieures `approval` est nul et `delegated`
-- vaut faux, et le code N-1 ne nomme jamais ces colonnes, donc ni ces lignes
-- ni ses écritures ne les enfreignent.
-- Forme minimale au niveau table ; la garde vérifie les clés exactes, les
-- types, l'instant ISO 8601 et la longueur de la référence. Un CHECK ne peut
-- pas compter les clés (sous-requête interdite), d'où ce partage.
ALTER TABLE roadmap_project_link_events
    ADD CONSTRAINT roadmap_project_link_approval_object
        CHECK (approval IS NULL OR jsonb_typeof(approval) = 'object'),
    ADD CONSTRAINT roadmap_project_link_approval_members
        CHECK (approval IS NULL
               OR (approval ? 'human' AND approval ? 'at' AND approval ? 'ref')),
    ADD CONSTRAINT roadmap_project_link_delegated_approval
        CHECK (NOT delegated OR approval IS NOT NULL);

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
    approval        jsonb;
    delegated       boolean;
    enrolled_agent  text;
    enrolled_host   text;
    registered      boolean;
    v_aliases       text[];
    bound           boolean;
    proposal        record;
    known_milestone boolean;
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
        -- signée ni d'approbation (comme 0635) : rien de tel ne s'y invite.
        IF trusted AND NEW.action <> 'verify' AND NEW.signed_decision IS NULL
           AND NEW.approval IS NULL AND NOT coalesce(NEW.delegated, false)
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
    approval := NEW.approval;
    delegated := coalesce(NEW.delegated, false);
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
    IF NEW.action <> 'verify' AND (approval IS NOT NULL OR delegated) THEN
        RAISE EXCEPTION 'an approval reference only verifies a proposed link'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.action = 'verify' THEN
        IF approval IS NOT NULL AND NEW.signed_decision IS NOT NULL THEN
            RAISE EXCEPTION 'exactly one of an approval reference or a signed decision verifies a proposed link'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF approval IS NULL AND NEW.signed_decision IS NULL THEN
            IF human THEN
                RAISE EXCEPTION 'exactly one of an approval reference or a signed decision verifies a proposed link'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            -- Unchanged #9768 message for an agent that neither signs nor
            -- carries an approval: applying a verification is the storage
            -- owner's gesture.
            RAISE EXCEPTION 'project link verification is applied by the storage owner'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    IF human AND (approval IS NOT NULL OR delegated) THEN
        RAISE EXCEPTION 'a human link verification is signed, not delegated'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT human AND NEW.signed_decision IS NOT NULL THEN
        -- #9747 : la décision signée est le geste du propriétaire du stockage ;
        -- un agent ne l'utilise jamais (#9898).
        RAISE EXCEPTION 'project link verification with a signed decision is applied by the storage owner'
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
        IF NOT bound OR NEW.action NOT IN ('attach', 'detach', 'verify') THEN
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
        -- #9898 : la vérification déléguée porte exactement une approbation
        -- {human, at, ref}, dont l'humain est le responsable de la carte ou un
        -- humain de `delegates.links`. La carte est l'autorité ; la garde ne
        -- vérifie pas la confirmation externe.
        IF NEW.action = 'verify' THEN
            IF delegated IS NOT TRUE
               OR jsonb_typeof(approval) IS DISTINCT FROM 'object'
               OR (SELECT count(*) FROM jsonb_object_keys(approval)) <> 3
               OR jsonb_typeof(approval->'human') IS DISTINCT FROM 'string'
               OR NOT starts_with(approval->>'human', 'human:')
               OR NOT (approval->>'human' = definition->>'responsible'
                       OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(
                                    coalesce(definition->'delegates'->'links', '[]'::jsonb)) d(name)
                                  WHERE d.name = approval->>'human'))
               OR jsonb_typeof(approval->'at') IS DISTINCT FROM 'string'
               OR (approval->>'at') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$'
               OR jsonb_typeof(approval->'ref') IS DISTINCT FROM 'string'
               OR nullif(trim(approval->>'ref'), '') IS NULL
               OR length(approval->>'ref') > 500 THEN
                RAISE EXCEPTION 'delegated link verification requires a link delegate, a binding and an approval reference'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
        END IF;
    ELSIF NOT trusted THEN
        RAISE EXCEPTION 'human project link requires trusted storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.verification := CASE WHEN human OR NEW.action = 'verify'
                             THEN 'verified' ELSE 'proposed' END;
    NEW.delegated := (NEW.action = 'verify' AND NOT human);
    EXECUTE format($q$SELECT version, revision, action, verification, actor, milestone
        FROM %I.roadmap_project_link_events
        WHERE project_id = $1 AND relation = $2 AND lot_id IS NOT DISTINCT FROM $3
          AND package_id IS NOT DISTINCT FROM $4 AND package_canon IS NOT DISTINCT FROM $5
        ORDER BY version DESC LIMIT 1$q$, s)
        INTO proposal
        USING NEW.project_id, NEW.relation, NEW.lot_id, NEW.package_id, NEW.package_canon;
    prior := proposal.action;
    prior_state := proposal.verification;
    -- #9802 : `detach` closes the attachment; `verify` keeps the milestone the
    -- proposal named. A forge cannot move a verified lot to another phase.
    IF NEW.action = 'verify' THEN
        NEW.milestone := proposal.milestone;
    ELSIF NEW.action = 'detach' THEN
        NEW.milestone := NULL;
    END IF;
    IF NEW.action = 'attach' AND NEW.milestone IS NOT NULL
       AND has_table_privilege(current_user, format('%I.roadmap_project_events', s), 'SELECT') THEN
        EXECUTE format($q$SELECT EXISTS (SELECT 1 FROM %I.roadmap_project_events
            WHERE project_id = $1 AND decision->>'operation' = 'milestone'
              AND decision->'data'->>'id' = $2)$q$, s)
            INTO known_milestone USING NEW.project_id, NEW.milestone;
        IF NOT known_milestone THEN
            RAISE EXCEPTION 'unknown project milestone %', NEW.milestone;
        END IF;
    END IF;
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
    IF NEW.action = 'verify' AND human THEN
        -- Same content and clause as 0635: the signed decision covers the
        -- exact proposal, not a project or a target in general.
        content := concat_ws('|', 'ameesh-roadmap-verify/1', NEW.project_id, proposal.version::text,
                             proposal.revision, NEW.relation,
                             CASE WHEN NEW.lot_id IS NULL THEN 'package' ELSE 'lot' END,
                             coalesce(NEW.lot_id::text, NEW.package_id), coalesce(NEW.package_canon, ''),
                             proposal.actor);
        -- #9802 : a phase is part of the proposal. Proposals written before
        -- the milestone column keep their original clause byte for byte.
        IF proposal.milestone IS NOT NULL THEN
            content := content || '|' || proposal.milestone;
        END IF;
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

-- 0637's trigger calls this function by name; replacing the function updates
-- it in place. The limited-login guard now admits the delegated verification
-- of #9898 and keeps every other limited write on the proposal path.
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
       OR NEW.signed_decision IS NOT NULL
       OR (NEW.verification IS DISTINCT FROM 'proposed'
           AND NOT (NEW.action = 'verify' AND NEW.delegated
                    AND NEW.approval IS NOT NULL)) THEN
        RAISE EXCEPTION 'limited login %: link proposals for % only, or a delegated verification',
            session_user, enrolled_agent
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;
