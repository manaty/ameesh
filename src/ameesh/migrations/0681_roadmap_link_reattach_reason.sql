-- SPDX-License-Identifier: AGPL-3.0-only
-- #11801 : ré-attacher un lien ouvert à la révision courante de la fiche
-- Project avec un motif, et refuser la vérification d'une proposition d'une
-- révision périmée sans ce geste.
--
-- La révision d'attache est déjà portée par chaque événement
-- (`roadmap_project_link_events.revision`, 0626). Une fiche réécrite change
-- le contrat (outcome, acceptance_criterion, first_milestone, target) d'un lot
-- déjà rattaché : `portfolio get` et `ameesh work show` exposent
-- `attached_revision` et `scope_gap`, et la validation d'un jalon est refusée
-- tant que le lien n'est pas ré-attaché à la nouvelle révision avec un motif.
--
-- 1. `reason` (nullable) journalise le motif de la ré-attache. Une ré-attache
--    est un `attach` sur un lien déjà ouvert (proposition ou vérifié) dont la
--    révision d'attache diffère de la révision courante ; un `attach` sur un
--    lien déjà à la révision courante reste refusé. Une première pose,
--    un `detach` ou un `verify` ne portent jamais de motif.
-- 2. La garde d'insertion (0649) admet ce seul chemin et conserve toutes ses
--    autres vérifications : autorité, liaison L41, canon, jalon connu,
--    approbation déléguée, décision signée. Une ré-attache préserve le jalon
--    et la vérification du lien : un jalon omis garde le précédent, un jalon
--    différent est refusé ; un humain garde `verified`, une proposition d'agent
--    reste `proposed` et un agent ne ré-attache jamais un lien vérifié. Une
--    `verify` sur une proposition d'une autre révision est refusée : il faut
--    d'abord ré-attacher avec un motif, ce qui empêche d'effacer l'écart sans
--    geste explicite.
--
-- Additive : une colonne nullable et la fonction de garde remplacée (le
-- trigger 0637 l'appelle par son nom). Le code N-1 n'écrit jamais `reason` ;
-- ses écritures restent acceptées à l'identique. Aucune fonction
-- SECURITY DEFINER n'est créée.
ALTER TABLE roadmap_project_link_events
    ADD COLUMN reason text;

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
    -- #11801 : une ré-attache ne déplace ni n'efface le jalon du lien ; un
    -- jalon omis conserve celui de l'attache précédente.
    IF NEW.action = 'attach' AND prior IN ('attach', 'verify')
       AND NEW.milestone IS NOT NULL
       AND NEW.milestone IS DISTINCT FROM proposal.milestone THEN
        RAISE EXCEPTION 'project link reattachment keeps the milestone';
    END IF;
    -- #9802 : `detach` closes the attachment; `verify` keeps the milestone the
    -- proposal named. A forge cannot move a verified lot to another phase.
    IF NEW.action = 'verify'
       OR (NEW.action = 'attach' AND prior IN ('attach', 'verify')) THEN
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
    IF NEW.action = 'attach' AND prior IN ('attach', 'verify') THEN
        IF proposal.revision IS NOT DISTINCT FROM NEW.revision THEN
            RAISE EXCEPTION 'project link state changed';
        END IF;
        IF NEW.reason IS NULL OR btrim(NEW.reason) = '' THEN
            RAISE EXCEPTION 'project link reattachment requires a reason';
        END IF;
        IF NOT human AND prior_state = 'verified' THEN
            RAISE EXCEPTION 'agent cannot re-attach a verified link'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NEW.action = 'attach' AND NEW.reason IS NOT NULL THEN
        RAISE EXCEPTION 'a reason only accompanies a reattachment to a new revision';
    END IF;
    IF NEW.action IN ('detach', 'verify') AND NEW.reason IS NOT NULL THEN
        RAISE EXCEPTION 'a reason only accompanies a reattachment to a new revision';
    END IF;
    IF (NEW.action IN ('detach', 'verify') AND coalesce(prior, 'detach') = 'detach')
       OR (NEW.action = 'verify'
           AND (prior <> 'attach' OR prior_state IS DISTINCT FROM 'proposed')) THEN
        RAISE EXCEPTION 'project link state changed';
    END IF;
    IF NEW.action = 'verify'
       AND proposal.revision IS DISTINCT FROM NEW.revision THEN
        RAISE EXCEPTION 'project link revision changed; reattach with a reason before verifying';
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
