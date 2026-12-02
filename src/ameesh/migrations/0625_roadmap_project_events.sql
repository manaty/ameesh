-- SPDX-License-Identifier: AGPL-3.0-only
-- The journal is also the decision state: one insert publishes both.
CREATE TABLE roadmap_project_events (
    project_id text NOT NULL REFERENCES roadmap_projects(id),
    version bigint NOT NULL CHECK (version > 0),
    decision_id text NOT NULL,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decision jsonb NOT NULL,
    before_value jsonb NOT NULL,
    after_value jsonb NOT NULL,
    PRIMARY KEY (project_id, version),
    UNIQUE (project_id, decision_id)
);

-- Executors have default table DML. Keep their observations/proposals separate
-- from the storage owner's accepted changes, including for a direct SQL writer.
CREATE FUNCTION ameesh_roadmap_event_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    operation text;
    payload jsonb;
    project_revision text;
    current_version bigint;
    known_milestone boolean;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'project decision history is append-only';
    END IF;
    NEW.at := clock_timestamp();
    IF current_user::regrole = (SELECT relowner FROM pg_class WHERE oid=TG_RELID) THEN
        RETURN NEW;
    END IF;

    operation := NEW.decision->>'operation';
    payload := NEW.decision->'data';
    IF operation IS NULL OR operation NOT IN ('propose-target', 'observe', 'distribute')
       OR NEW.before_value <> '{}'::jsonb THEN
        RAISE EXCEPTION 'accepted project decisions require the storage owner';
    END IF;
    EXECUTE format('SELECT revision FROM %I.roadmap_projects WHERE id=$1 AND active FOR UPDATE',
                   TG_TABLE_SCHEMA) INTO project_revision USING NEW.project_id;
    EXECUTE format('SELECT coalesce(max(version),0) FROM %I.roadmap_project_events WHERE project_id=$1',
                   TG_TABLE_SCHEMA) INTO current_version USING NEW.project_id;
    IF project_revision IS NULL OR project_revision IS DISTINCT FROM NEW.decision->>'revision'
       OR NEW.version <> current_version+1
       OR NEW.decision->'expected_version' IS DISTINCT FROM to_jsonb(current_version)
       OR jsonb_typeof(payload) IS DISTINCT FROM 'object'
       OR jsonb_typeof(NEW.decision->'actor') IS DISTINCT FROM 'string'
       OR nullif(trim(NEW.decision->>'actor'), '') IS NULL
       OR starts_with(NEW.decision->>'actor', 'human:')
       OR jsonb_typeof(NEW.decision->'source'->'ref') IS DISTINCT FROM 'string'
       OR coalesce(NEW.decision->'source'->>'kind', '') NOT IN ('document','issue','decision','evidence') THEN
        RAISE EXCEPTION 'invalid project observation provenance or revision';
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
END $$;

CREATE TRIGGER roadmap_project_event_guard BEFORE INSERT OR UPDATE OR DELETE
    ON roadmap_project_events FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_event_guard();
