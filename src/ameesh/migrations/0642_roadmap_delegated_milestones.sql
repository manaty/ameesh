-- SPDX-License-Identifier: AGPL-3.0-only
-- #9802 (manaty/ameesh#7003, suite #9736) : décisions de projet déléguées à un
-- agent lié, notes de planning et appartenance lot ↔ jalon.
--
-- 1. `roadmap_project_events.binding_id` journalise la liaison L41 d'une
--    décision déléguée. Une connexion non propriétaire (exécutant) peut
--    enregistrer `milestone`, `accept-target` ou `revise-forecast` pour un
--    agent déclaré dans `delegates.dates`, avec une référence d'approbation
--    (humain responsable, instant, réf externe) et une liaison active. Le
--    journal porte `delegated: true` ; la garde recalcule la délégation, la
--    liaison et la forme de l'événement, jamais une signature.
-- 2. `roadmap_project_link_events.milestone` nomme le jalon que le lien
--    contribue au projet. `verify` conserve le jalon de la proposition et la
--    clause signée le couvre.
--
-- Additive : deux colonnes nulles, deux gardes remplacées et la garde de lien
-- qui gagne le suffixe du jalon. Le code N-1 ignore les deux colonnes ; ses
-- écritures restent acceptées à l'identique (le chemin propriétaire ne passe
-- pas par ces contrôles).
ALTER TABLE roadmap_project_events
    ADD COLUMN binding_id bigint CHECK (binding_id > 0);
ALTER TABLE roadmap_project_link_events
    ADD COLUMN milestone text CHECK (milestone IS NULL OR (length(milestone) BETWEEN 1 AND 200));

CREATE OR REPLACE FUNCTION ameesh_roadmap_event_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    operation text;
    payload jsonb;
    project_revision text;
    definition jsonb;
    current_version bigint;
    known_milestone boolean;
    trusted boolean;
    actor text;
    agent_name text;
    human boolean;
    approval jsonb;
    delegated boolean;
    bound boolean;
    allowed boolean;
    enrolled_agent text;
    enrolled_host text;
    registered boolean;
    latest_milestone jsonb;
    latest_milestone_version bigint;
    observation jsonb;
    period jsonb;
    period_precision text;
    expected jsonb;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'project decision history is append-only';
    END IF;
    NEW.at := clock_timestamp();
    trusted := current_user::regrole = (SELECT relowner FROM pg_class WHERE oid=TG_RELID);
    IF trusted THEN
        RETURN NEW;
    END IF;

    operation := NEW.decision->>'operation';
    payload := NEW.decision->'data';
    actor := NEW.decision->>'actor';
    human := starts_with(coalesce(actor, ''), 'human:');
    agent_name := CASE WHEN starts_with(coalesce(actor, ''), 'agent:')
                       THEN substr(actor, 7) ELSE actor END;
    approval := NEW.decision->'approval';
    delegated := coalesce(NEW.decision->'delegated' = 'true'::jsonb, false);

    EXECUTE format('SELECT revision, definition FROM %I.roadmap_projects WHERE id=$1 AND active FOR UPDATE',
                   TG_TABLE_SCHEMA) INTO project_revision, definition USING NEW.project_id;
    EXECUTE format('SELECT coalesce(max(version),0) FROM %I.roadmap_project_events WHERE project_id=$1',
                   TG_TABLE_SCHEMA) INTO current_version USING NEW.project_id;
    IF project_revision IS NULL OR project_revision IS DISTINCT FROM NEW.decision->>'revision'
       OR NEW.version <> current_version+1
       OR NEW.decision->'expected_version' IS DISTINCT FROM to_jsonb(current_version)
       OR jsonb_typeof(payload) IS DISTINCT FROM 'object'
       OR jsonb_typeof(NEW.decision->'actor') IS DISTINCT FROM 'string'
       OR nullif(trim(actor), '') IS NULL
       OR jsonb_typeof(NEW.decision->'source'->'ref') IS DISTINCT FROM 'string'
       OR coalesce(NEW.decision->'source'->>'kind', '') NOT IN ('document','issue','decision','evidence') THEN
        RAISE EXCEPTION 'invalid project observation provenance or revision';
    END IF;

    IF operation IN ('propose-target', 'observe', 'distribute') THEN
        IF human OR NEW.before_value <> '{}'::jsonb THEN
            RAISE EXCEPTION 'accepted project decisions require the storage owner';
        END IF;
        IF NEW.binding_id IS NOT NULL OR approval IS NOT NULL OR delegated
           OR NEW.decision ? 'signed_decision' OR NEW.decision ? 'signed_by' THEN
            RAISE EXCEPTION 'a delegated decision only records its delegated operations';
        END IF;
        IF operation IN ('observe', 'propose-target') THEN
            EXECUTE format($q$SELECT EXISTS (
                SELECT FROM %I.roadmap_project_events WHERE project_id=$1
                AND decision->>'operation'='milestone' AND decision->'data'->>'id'=$2)$q$,
                TG_TABLE_SCHEMA) INTO known_milestone USING NEW.project_id, payload->>'milestone';
            IF NOT known_milestone OR jsonb_typeof(payload->'milestone') IS DISTINCT FROM 'string' THEN
                RAISE EXCEPTION 'unknown project milestone';
            END IF;
        END IF;
        IF operation = 'propose-target' THEN
            IF NEW.after_value <> '{}'::jsonb OR NOT payload ? 'date' THEN
                RAISE EXCEPTION 'a proposal cannot change project state';
            END IF;
        ELSE
            IF jsonb_typeof(payload->'date') IS DISTINCT FROM 'string'
               OR (payload->>'date') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
               OR (payload->>'date')::date IS NULL
               OR jsonb_typeof(payload->'proof'->'ref') IS DISTINCT FROM 'string'
               OR coalesce(payload->'proof'->>'kind','') NOT IN ('document','issue','decision','evidence') THEN
                RAISE EXCEPTION 'observation requires a dated proof';
            END IF;
            IF operation='observe' AND NEW.after_value <>
                jsonb_build_object('observation', payload - 'milestone') THEN
                RAISE EXCEPTION 'observation cannot change a commitment';
            END IF;
            IF operation='distribute' AND (
                jsonb_typeof(payload->'product') IS DISTINCT FROM 'string'
                OR jsonb_typeof(payload->'platform') IS DISTINCT FROM 'string'
                OR jsonb_typeof(payload->'version') IS DISTINCT FROM 'string'
                OR NEW.after_value <> jsonb_build_object('product_version', payload)) THEN
                RAISE EXCEPTION 'distribution cannot change a commitment';
            END IF;
        END IF;
        RETURN NEW;
    END IF;

    IF operation NOT IN ('milestone', 'accept-target', 'revise-forecast') THEN
        RAISE EXCEPTION 'accepted project decisions require the storage owner';
    END IF;
    IF NOT delegated OR human OR NEW.binding_id IS NULL OR NEW.binding_id <= 0
       OR jsonb_typeof(approval) IS DISTINCT FROM 'object'
       OR jsonb_typeof(approval->'human') IS DISTINCT FROM 'string'
       OR approval->>'human' IS DISTINCT FROM definition->>'responsible'
       OR jsonb_typeof(approval->'at') IS DISTINCT FROM 'string'
       OR (approval->>'at') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$'
       OR jsonb_typeof(approval->'ref') IS DISTINCT FROM 'string'
       OR nullif(trim(approval->>'ref'), '') IS NULL
       OR (SELECT count(*) FROM jsonb_object_keys(approval)) <> 3
       OR NEW.decision ? 'signed_decision' OR NEW.decision ? 'signed_by' THEN
        RAISE EXCEPTION 'delegated project decision requires a date delegate, a binding and an approval reference'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    EXECUTE format($q$
        SELECT EXISTS (
            SELECT 1 FROM %I.agent_registry a
             WHERE a.name = $1 AND a.retired_at IS NULL
               AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(
                       coalesce($2->'delegates'->'dates', '[]'::jsonb)) d(name)
                    WHERE starts_with(d.name, 'agent:')
                      AND (substr(d.name, 7) = a.name
                           OR substr(d.name, 7) = ANY (coalesce(a.aliases, '{}'::text[]))))
        )$q$, TG_TABLE_SCHEMA) INTO allowed USING agent_name, definition;
    IF NOT allowed THEN
        RAISE EXCEPTION 'delegated project decision requires an authorized agent delegate'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- The writer is the enrolled login of that agent on its host, never a
    -- connection that merely names it (#9802, review B1). session_user, not
    -- current_user, so SET ROLE cannot borrow another enrollment.
    EXECUTE format('SELECT l.agent, l.host FROM %I.limited_logins l'
                   ' WHERE l.rolname = session_user', TG_TABLE_SCHEMA)
        INTO enrolled_agent, enrolled_host;
    EXECUTE format('SELECT true FROM %I.agent_registry a'
                   ' WHERE a.name = $1 AND a.host = $2 AND a.retired_at IS NULL',
                   TG_TABLE_SCHEMA) INTO registered USING enrolled_agent, enrolled_host;
    IF enrolled_agent IS NULL OR registered IS NOT TRUE
       OR agent_name IS DISTINCT FROM enrolled_agent THEN
        RAISE EXCEPTION 'delegated project decision requires an authorized bound agent'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.session_bindings b'
                   ' WHERE b.id = $1 AND b.agent = $2 AND b.host = $3'
                   ' AND b.revoked_at IS NULL)',
                   TG_TABLE_SCHEMA) INTO bound USING NEW.binding_id, agent_name, enrolled_host;
    IF NOT bound THEN
        RAISE EXCEPTION 'delegated project decision requires an active L41 binding'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF operation = 'milestone' THEN
        IF payload - 'id' - 'title' - 'kind' - 'scope' <> '{}'::jsonb
           OR jsonb_typeof(payload->'id') IS DISTINCT FROM 'string'
           OR jsonb_typeof(payload->'title') IS DISTINCT FROM 'string'
           OR jsonb_typeof(payload->'kind') IS DISTINCT FROM 'string'
           OR nullif(trim(payload->>'id'), '') IS NULL
           OR nullif(trim(payload->>'title'), '') IS NULL
           OR nullif(trim(payload->>'kind'), '') IS NULL
           OR (payload ? 'scope' AND jsonb_typeof(payload->'scope') IS DISTINCT FROM 'string')
           OR NEW.before_value IS DISTINCT FROM '{"milestone": null}'::jsonb
           OR NEW.after_value - 'milestone' <> '{}'::jsonb
           OR (NEW.after_value->'milestone')
              - 'id' - 'title' - 'kind' - 'scope' - 'initial_target' - 'forecast' - 'actual'
              <> '{}'::jsonb
           OR jsonb_typeof(NEW.after_value->'milestone') IS DISTINCT FROM 'object'
           OR NEW.after_value->'milestone'->>'id' IS DISTINCT FROM payload->>'id'
           OR NEW.after_value->'milestone'->>'title' IS DISTINCT FROM payload->>'title'
           OR NEW.after_value->'milestone'->>'kind' IS DISTINCT FROM payload->>'kind'
           OR NEW.after_value->'milestone'->'scope'
              IS DISTINCT FROM coalesce(payload->'scope', 'null'::jsonb)
           OR NEW.after_value->'milestone'->'initial_target' IS DISTINCT FROM 'null'::jsonb
           OR NEW.after_value->'milestone'->'forecast' IS DISTINCT FROM 'null'::jsonb
           OR NEW.after_value->'milestone'->'actual' IS DISTINCT FROM 'null'::jsonb THEN
            RAISE EXCEPTION 'invalid delegated milestone';
        END IF;
        EXECUTE format($q$SELECT EXISTS (SELECT 1 FROM %I.roadmap_project_events
            WHERE project_id = $1 AND decision->>'operation' = 'milestone'
              AND decision->'data'->>'id' = $2)$q$, TG_TABLE_SCHEMA)
            INTO known_milestone USING NEW.project_id, payload->>'id';
        IF known_milestone THEN
            RAISE EXCEPTION 'milestone ID is already defined';
        END IF;
        RETURN NEW;
    END IF;
    IF payload - 'milestone' - 'date' - 'proposal' <> '{}'::jsonb
       OR jsonb_typeof(payload->'milestone') IS DISTINCT FROM 'string'
       OR nullif(trim(payload->>'milestone'), '') IS NULL
       OR (payload ? 'date') = (payload ? 'proposal')
       OR NEW.before_value - 'milestone' <> '{}'::jsonb
       OR NEW.after_value - 'milestone' <> '{}'::jsonb
       OR jsonb_typeof(NEW.before_value->'milestone') IS DISTINCT FROM 'object'
       OR jsonb_typeof(NEW.after_value->'milestone') IS DISTINCT FROM 'object'
       OR NEW.before_value->'milestone'->>'id' IS DISTINCT FROM payload->>'milestone'
       OR NEW.after_value->'milestone'->>'id' IS DISTINCT FROM payload->>'milestone' THEN
        RAISE EXCEPTION 'invalid delegated date decision';
    END IF;
    -- The base is the milestone's actual latest folded state, not a caller's
    -- claim; the date change may not carry any other state (#9802, review B2).
    EXECUTE format($q$SELECT after_value->'milestone', version FROM %I.roadmap_project_events
        WHERE project_id = $1 AND after_value ? 'milestone'
          AND after_value->'milestone'->>'id' = $2
        ORDER BY version DESC LIMIT 1$q$, TG_TABLE_SCHEMA)
        INTO latest_milestone, latest_milestone_version USING NEW.project_id, payload->>'milestone';
    -- `_View` also folds each observation into the milestone's `actual`; an
    -- observation newer than the latest milestone-bearing event is part of the
    -- base a legitimate delegated date sends.
    EXECUTE format($q$SELECT after_value->'observation' FROM %I.roadmap_project_events
        WHERE project_id = $1 AND after_value ? 'observation'
          AND decision->'data'->>'milestone' = $2
          AND version > coalesce($3, 0)
        ORDER BY version DESC LIMIT 1$q$, TG_TABLE_SCHEMA)
        INTO observation USING NEW.project_id, payload->>'milestone', latest_milestone_version;
    IF observation IS NOT NULL THEN
        latest_milestone := jsonb_set(latest_milestone, '{actual}', observation, true);
    END IF;
    IF latest_milestone IS NULL
       OR NEW.before_value IS DISTINCT FROM jsonb_build_object('milestone', latest_milestone) THEN
        RAISE EXCEPTION 'delegated date decision does not match the current milestone';
    END IF;
    -- The date decision changes a date and nothing else: the milestone keeps
    -- exactly its keys (values are pinned by the expected-state comparison).
    IF (SELECT count(*) FROM jsonb_object_keys(NEW.after_value->'milestone'))
       IS DISTINCT FROM (SELECT count(*) FROM jsonb_object_keys(latest_milestone))
       OR EXISTS (SELECT FROM jsonb_object_keys(NEW.after_value->'milestone') k
                  WHERE NOT latest_milestone ? k) THEN
        RAISE EXCEPTION 'invalid delegated date decision';
    END IF;
    IF operation = 'revise-forecast' AND nullif(trim(NEW.decision->>'reason'), '') IS NULL THEN
        RAISE EXCEPTION 'a forecast revision requires a reason';
    END IF;
    IF payload ? 'date' THEN
        period := payload->'date';
    ELSE
        EXECUTE format($q$
            SELECT e.decision->'data'->'date' FROM %I.roadmap_project_events e
             WHERE e.project_id = $1
               AND e.decision->>'operation' = 'propose-target'
               AND e.decision_id = $2
               AND e.decision->>'revision' = $3
               AND e.decision->'data'->>'milestone' = $4
             ORDER BY e.version DESC LIMIT 1$q$, TG_TABLE_SCHEMA)
            INTO period USING NEW.project_id, payload->>'proposal',
                 NEW.decision->>'revision', payload->>'milestone';
        IF period IS NULL THEN
            RAISE EXCEPTION 'delegated date proposal is unknown';
        END IF;
    END IF;
    -- The date itself keeps the closed shape Python accepts (`_period`):
    -- exact keys per precision, real calendar days, a window in order.
    IF jsonb_typeof(period) IS DISTINCT FROM 'object'
       OR jsonb_typeof(period->'precision') IS DISTINCT FROM 'string' THEN
        RAISE EXCEPTION 'invalid delegated date';
    END IF;
    period_precision := period->>'precision';
    IF period_precision = 'unknown' THEN
        IF period - 'precision' <> '{}'::jsonb THEN
            RAISE EXCEPTION 'invalid delegated date';
        END IF;
    ELSIF period_precision = 'window' THEN
        IF period - 'precision' - 'start' - 'end' <> '{}'::jsonb
           OR jsonb_typeof(period->'start') IS DISTINCT FROM 'string'
           OR jsonb_typeof(period->'end') IS DISTINCT FROM 'string'
           OR (period->>'start') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
           OR (period->>'end') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
            RAISE EXCEPTION 'invalid delegated date';
        END IF;
        IF (period->>'end')::date < (period->>'start')::date THEN
            RAISE EXCEPTION 'invalid delegated date';
        END IF;
    ELSIF period_precision IN ('month', 'day') THEN
        IF period - 'precision' - 'value' <> '{}'::jsonb
           OR jsonb_typeof(period->'value') IS DISTINCT FROM 'string' THEN
            RAISE EXCEPTION 'invalid delegated date';
        END IF;
        IF period_precision = 'month' THEN
            IF (period->>'value') !~ '^[0-9]{4}-[0-9]{2}$'
               OR ((period->>'value') || '-01')::date IS NULL THEN
                RAISE EXCEPTION 'invalid delegated date';
            END IF;
        ELSE
            IF (period->>'value') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
               OR (period->>'value')::date IS NULL THEN
                RAISE EXCEPTION 'invalid delegated date';
            END IF;
        END IF;
    ELSE
        RAISE EXCEPTION 'invalid delegated date';
    END IF;
    expected := NEW.before_value;
    IF operation = 'accept-target' THEN
        IF NEW.before_value->'milestone'->'initial_target' IS DISTINCT FROM 'null'::jsonb THEN
            RAISE EXCEPTION 'initial target already accepted, use revise-forecast';
        END IF;
        expected := jsonb_set(expected, '{milestone,initial_target}', period, true);
        IF NEW.before_value->'milestone'->'forecast' IS DISTINCT FROM 'null'::jsonb THEN
            expected := jsonb_set(expected, '{milestone,forecast}',
                                  NEW.before_value->'milestone'->'forecast', true);
        ELSE
            expected := jsonb_set(expected, '{milestone,forecast}', period, true);
        END IF;
    ELSE
        expected := jsonb_set(expected, '{milestone,forecast}', period, true);
    END IF;
    IF NEW.after_value IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'invalid delegated date decision';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION ameesh_roadmap_delegated_date_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE definition jsonb; content text; scope text; signer text; signed bigint;
BEGIN
    IF NEW.decision->>'operation' IN ('accept-target', 'revise-forecast') THEN
        EXECUTE format('SELECT definition FROM %I.roadmap_projects WHERE id=$1', TG_TABLE_SCHEMA)
            INTO definition USING NEW.project_id;
        IF NEW.decision->>'actor' IS DISTINCT FROM definition->>'responsible' THEN
            IF starts_with(coalesce(NEW.decision->>'actor', ''), 'human:') THEN
                IF NOT (coalesce(definition->'delegates'->'dates', '[]'::jsonb)
                        @> jsonb_build_array(NEW.decision->>'actor'))
                   OR jsonb_typeof(NEW.decision->'signed_decision') IS DISTINCT FROM 'number'
                   OR (NEW.decision->>'signed_decision') !~ '^[1-9][0-9]{0,17}$' THEN
                    RAISE EXCEPTION 'delegated date decision requires a date delegate and a signed owner decision'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                signed := (NEW.decision->>'signed_decision')::bigint;
                content := concat_ws('|', 'ameesh-roadmap-date/1', NEW.project_id, NEW.version::text,
                    coalesce(NEW.decision->>'revision', ''), NEW.decision->>'actor',
                    NEW.decision->>'operation', coalesce(NEW.decision->'data'->>'milestone', ''),
                    coalesce(NEW.decision->'data'->>'proposal', ''),
                    coalesce(NEW.decision->'data'->'date'->>'precision', ''),
                    coalesce(NEW.decision->'data'->'date'->>'value', ''),
                    coalesce(NEW.decision->'data'->'date'->>'start', ''),
                    coalesce(NEW.decision->'data'->'date'->>'end', ''));
                scope := 'roadmap-date:' || NEW.project_id || '#' || NEW.version::text || '@'
                         || encode(sha256(convert_to(content, 'UTF8')), 'hex');
                EXECUTE format('SELECT %I.ameesh_roadmap_signed_decision($1,$2,$3)', TG_TABLE_SCHEMA)
                    INTO signer USING TG_TABLE_SCHEMA, signed, scope;
                IF signer IS NULL THEN
                    RAISE EXCEPTION 'delegated date decision requires a signed owner decision for %', scope
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                NEW.decision := NEW.decision || jsonb_build_object('signed_by', signer);
                RETURN NEW;
            END IF;
            -- #9802 : a bound agent date delegate is checked by the event guard
            -- (delegation, binding and approval reference), not by a signature.
            RETURN NEW;
        END IF;
    END IF;
    IF NEW.decision ? 'signed_decision' OR NEW.decision ? 'signed_by' THEN
        RAISE EXCEPTION 'a signed decision only makes a delegated date effective';
    END IF;
    RETURN NEW;
END $$;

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
    IF NEW.action = 'verify' THEN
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

-- The trigger keeps its name so #9762's tests and an operator's diagnosis
-- still find it; it calls the invoker guard, not the former definer helper.
DROP TRIGGER IF EXISTS roadmap_project_link_insert_guard ON roadmap_project_link_events;
CREATE TRIGGER roadmap_project_link_insert_guard BEFORE INSERT ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_invoker_guard();
