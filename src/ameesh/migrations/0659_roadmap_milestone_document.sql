-- SPDX-License-Identifier: AGPL-3.0-only
-- #10194 (manaty/ameesh#7328) : un jalon de projet peut porter une référence
-- typée `document: {type, ref, revision?}` à une entrée `documents` de la
-- carte Project, au lieu de la seule convention du `scope` libre.
--
-- La branche `milestone` de la garde (0648) admet la clé `document` et exige
-- sa projection exacte dans `after.milestone.document` (clé absente quand la
-- décision n'en porte pas) ; la référence doit nommer une entrée de la carte
-- à la révision de la décision, sans ambiguïté de révision. L'autorité reste
-- celle de 0642/0648 (délégué de dates agent, approbation, liaison L41).
--
-- Additive : la fonction de garde est remplacée à l'identique pour les autres
-- opérations ; le JSONB de l'événement suffit (aucune colonne) ; les
-- événements antérieurs restent lisibles et le code N-1, qui n'écrit jamais
-- `document`, reste accepté. Rejouable (CREATE OR REPLACE).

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
    delegate_aliases text[];
    designation_before jsonb := '{}'::jsonb;
    designation_changed boolean := false;
    designation_current jsonb;
    designation_key text;
    designation_value jsonb;
    milestone_owner boolean;
    next_designation jsonb;
    delivery_designation jsonb;
    milestone_document jsonb;
    document_revisions bigint;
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

    IF operation NOT IN ('milestone', 'designate', 'accept-target', 'revise-forecast') THEN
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
    -- The alias spellings of the enrolled agent: a milestone keeps the actor
    -- spelling of its time, and a rename keeps the author (#9655).
    EXECUTE format('SELECT coalesce(a.aliases, ''{}''::text[]) FROM %I.agent_registry a'
                   ' WHERE a.name = $1', TG_TABLE_SCHEMA)
        INTO delegate_aliases USING agent_name;
    IF operation = 'designate' THEN
        -- A bound agent date delegate designates the next and/or delivery
        -- milestone, never clears one, and only to a milestone it created
        -- itself: the responsible human keeps the designations outside that
        -- scope (#9896).
        IF payload = '{}'::jsonb
           OR payload - 'next_milestone' - 'delivery_milestone' <> '{}'::jsonb THEN
            RAISE EXCEPTION 'invalid delegated designation';
        END IF;
        EXECUTE format($q$SELECT
            coalesce((SELECT e.after_value->'next_milestone'
                        FROM %I.roadmap_project_events e
                       WHERE e.project_id = $1 AND e.after_value ? 'next_milestone'
                       ORDER BY e.version DESC LIMIT 1), 'null'::jsonb),
            coalesce((SELECT e.after_value->'delivery_milestone'
                        FROM %I.roadmap_project_events e
                       WHERE e.project_id = $1 AND e.after_value ? 'delivery_milestone'
                       ORDER BY e.version DESC LIMIT 1), 'null'::jsonb)$q$,
            TG_TABLE_SCHEMA, TG_TABLE_SCHEMA)
            INTO next_designation, delivery_designation USING NEW.project_id;
        FOR designation_key, designation_value IN SELECT * FROM jsonb_each(payload) LOOP
            IF jsonb_typeof(designation_value) IS DISTINCT FROM 'string'
               OR nullif(trim(designation_value #>> '{}'), '') IS NULL THEN
                RAISE EXCEPTION 'invalid delegated designation';
            END IF;
            EXECUTE format($q$SELECT EXISTS (
                SELECT 1 FROM %I.roadmap_project_events e
                 WHERE e.project_id = $1
                   AND e.decision->>'operation' = 'milestone'
                   AND e.decision->'data'->>'id' = $2
                   AND (CASE WHEN starts_with(coalesce(e.decision->>'actor', ''), 'agent:')
                             THEN substr(e.decision->>'actor', 7)
                             ELSE e.decision->>'actor' END = $3
                        OR CASE WHEN starts_with(coalesce(e.decision->>'actor', ''), 'agent:')
                                THEN substr(e.decision->>'actor', 7)
                                ELSE e.decision->>'actor' END = ANY ($4)))$q$,
                TG_TABLE_SCHEMA)
                INTO milestone_owner USING NEW.project_id, designation_value #>> '{}',
                     agent_name, delegate_aliases;
            IF NOT milestone_owner THEN
                RAISE EXCEPTION 'a delegated designation names a milestone created by the delegate';
            END IF;
            designation_current := CASE designation_key
                WHEN 'next_milestone' THEN next_designation
                ELSE delivery_designation END;
            designation_before := jsonb_set(designation_before,
                                            ARRAY[designation_key],
                                            designation_current, true);
            IF designation_current IS DISTINCT FROM 'null'::jsonb
               AND designation_current IS DISTINCT FROM designation_value THEN
                designation_changed := true;
            END IF;
        END LOOP;
        IF NEW.before_value IS DISTINCT FROM designation_before
           OR NEW.after_value IS DISTINCT FROM payload THEN
            RAISE EXCEPTION 'invalid delegated designation';
        END IF;
        IF designation_changed
           AND nullif(trim(NEW.decision->>'reason'), '') IS NULL THEN
            RAISE EXCEPTION 'a designation change requires a reason';
        END IF;
        RETURN NEW;
    END IF;
    IF operation = 'milestone' THEN
        IF payload - 'id' - 'title' - 'kind' - 'scope' - 'document' <> '{}'::jsonb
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
              - 'id' - 'title' - 'kind' - 'scope' - 'document'
              - 'initial_target' - 'forecast' - 'actual'
              <> '{}'::jsonb
           OR jsonb_typeof(NEW.after_value->'milestone') IS DISTINCT FROM 'object'
           OR NEW.after_value->'milestone'->>'id' IS DISTINCT FROM payload->>'id'
           OR NEW.after_value->'milestone'->>'title' IS DISTINCT FROM payload->>'title'
           OR NEW.after_value->'milestone'->>'kind' IS DISTINCT FROM payload->>'kind'
           OR NEW.after_value->'milestone'->'scope'
              IS DISTINCT FROM coalesce(payload->'scope', 'null'::jsonb)
           OR (NEW.after_value->'milestone' ? 'document') IS DISTINCT FROM (payload ? 'document')
           OR NEW.after_value->'milestone'->'document' IS DISTINCT FROM payload->'document'
           OR NEW.after_value->'milestone'->'initial_target' IS DISTINCT FROM 'null'::jsonb
           OR NEW.after_value->'milestone'->'forecast' IS DISTINCT FROM 'null'::jsonb
           OR NEW.after_value->'milestone'->'actual' IS DISTINCT FROM 'null'::jsonb THEN
            RAISE EXCEPTION 'invalid delegated milestone';
        END IF;
        -- #10194 : the typed reference names an entry of the card `documents`
        -- at the decision's revision (already pinned above): same type and
        -- ref, same revision when the reference pins one, and exactly one
        -- distinct revision among the matches (`document_matches`).
        IF payload ? 'document' THEN
            milestone_document := payload->'document';
            IF jsonb_typeof(milestone_document) IS DISTINCT FROM 'object'
               OR milestone_document - 'type' - 'ref' - 'revision' <> '{}'::jsonb
               OR jsonb_typeof(milestone_document->'type') IS DISTINCT FROM 'string'
               OR jsonb_typeof(milestone_document->'ref') IS DISTINCT FROM 'string'
               OR nullif(trim(milestone_document->>'type'), '') IS NULL
               OR nullif(trim(milestone_document->>'ref'), '') IS NULL
               OR (milestone_document ? 'revision'
                   AND (jsonb_typeof(milestone_document->'revision') IS DISTINCT FROM 'string'
                        OR nullif(trim(milestone_document->>'revision'), '') IS NULL)) THEN
                RAISE EXCEPTION 'invalid delegated milestone';
            END IF;
            SELECT count(DISTINCT coalesce(entry->'revision', 'null'::jsonb))
              INTO document_revisions
              FROM jsonb_array_elements(
                       CASE WHEN jsonb_typeof(definition->'documents') = 'array'
                            THEN definition->'documents' ELSE '[]'::jsonb END) entry
             WHERE entry->'type' = milestone_document->'type'
               AND entry->'ref' = milestone_document->'ref'
               AND (NOT milestone_document ? 'revision'
                    OR entry->'revision' = milestone_document->'revision');
            IF document_revisions = 0 THEN
                RAISE EXCEPTION 'milestone document is not a document of this card revision';
            END IF;
            IF document_revisions > 1 THEN
                RAISE EXCEPTION 'milestone document matches several revisions on the card';
            END IF;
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
