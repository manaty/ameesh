-- SPDX-License-Identifier: AGPL-3.0-only
-- Link state remains an append-only event; pre-existing links were accepted.
ALTER TABLE roadmap_project_link_events
    ADD COLUMN binding_id bigint CHECK (binding_id > 0),
    ADD COLUMN authority_version smallint,
    ADD COLUMN verification text NOT NULL DEFAULT 'verified'
    CHECK (verification IN ('proposed', 'verified'));
-- Keep the N-1 action vocabulary until signed verification is implemented.

-- Private registry reads are made with the function owner's authority. The
-- trigger itself remains invoker-security, so it can distinguish the trusted
-- storage owner from an executor even when this helper is SECURITY DEFINER.
CREATE FUNCTION ameesh_roadmap_link_agent_authorized(s text, project text, actor text, binding bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE allowed boolean;
BEGIN
    IF s IS DISTINCT FROM current_schema() THEN
        RAISE EXCEPTION 'invalid project link schema' USING ERRCODE = 'insufficient_privilege';
    END IF;
    EXECUTE format($q$
        SELECT EXISTS (
            SELECT 1 FROM %I.limited_logins l
            JOIN %I.agent_registry a ON a.name = l.agent
            JOIN %I.session_bindings b ON b.agent = l.agent AND b.host = l.host
            JOIN %I.roadmap_projects p ON p.id = $1 AND p.active
            WHERE l.rolname = session_user AND l.agent = $2 AND b.revoked_at IS NULL
              AND b.id = $3 AND a.retired_at IS NULL AND a.host = l.host
              AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(
                    coalesce(p.definition->'delegates'->'links', '[]'::jsonb)) d(name)
                  WHERE starts_with(d.name, 'agent:')
                    AND (substr(d.name, 7) = a.name OR substr(d.name, 7) = ANY(a.aliases)))
        )$q$, s, s, s, s) INTO allowed USING project, actor, binding;
    RETURN allowed;
END $$;
REVOKE ALL ON FUNCTION ameesh_roadmap_link_agent_authorized(text, text, text, bigint) FROM PUBLIC;

-- Serialize link versions without granting executors UPDATE on projects.
CREATE FUNCTION ameesh_roadmap_link_lock_project(s text, project text)
RETURNS TABLE(revision text, definition jsonb) LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF s IS DISTINCT FROM current_schema() THEN
        RAISE EXCEPTION 'invalid project link schema' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN QUERY EXECUTE format('SELECT p.revision, p.definition FROM %I.roadmap_projects p WHERE p.id=$1 AND p.active FOR UPDATE', s) USING project;
END $$;
REVOKE ALL ON FUNCTION ameesh_roadmap_link_lock_project(text, text) FROM PUBLIC;

DO $pin$
BEGIN
    EXECUTE format('ALTER FUNCTION %I.ameesh_roadmap_link_agent_authorized(text,text,text,bigint) SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
END $pin$;

DO $pin$
BEGIN
    EXECUTE format('ALTER FUNCTION %I.ameesh_roadmap_link_lock_project(text,text) SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
END $pin$;

CREATE FUNCTION ameesh_roadmap_link_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE revision text; definition jsonb; current_version bigint; prior text; prior_state text;
        allowed boolean; trusted boolean; human boolean; principal text;
BEGIN
    -- Only the storage owner may use the legacy N-1 path.
    trusted := current_user::regrole = (SELECT relowner FROM pg_class WHERE oid = TG_RELID);
    IF NEW.authority_version IS NULL AND trusted THEN
        RETURN NEW;
    END IF;
    IF NEW.authority_version IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'unsupported link authority version';
    END IF;
    NEW.created_at := clock_timestamp();
    human := starts_with(NEW.actor, 'human:');
    principal := CASE WHEN human THEN NEW.actor ELSE 'agent:' || NEW.actor END;
    EXECUTE format('SELECT revision, definition FROM %I.ameesh_roadmap_link_lock_project($1,$2)', TG_TABLE_SCHEMA)
        INTO revision, definition USING TG_TABLE_SCHEMA, NEW.project_id;
    EXECUTE format('SELECT coalesce(max(version),0) FROM %I.roadmap_project_link_events WHERE project_id=$1', TG_TABLE_SCHEMA)
        INTO current_version USING NEW.project_id;
    IF revision IS NULL OR revision IS DISTINCT FROM NEW.revision OR NEW.version <> current_version + 1 THEN
        RAISE EXCEPTION 'project link revision or version changed';
    END IF;
    IF human AND NEW.actor IS DISTINCT FROM definition->>'responsible'
       AND NOT (coalesce(definition->'delegates'->'links', '[]'::jsonb) @> jsonb_build_array(principal)) THEN
        RAISE EXCEPTION 'project link actor is not delegated' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.action = 'verify' THEN
        RAISE EXCEPTION 'signed project link decisions are not yet supported' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT human THEN
        EXECUTE format('SELECT %I.ameesh_roadmap_link_agent_authorized($1,$2,$3,$4)', TG_TABLE_SCHEMA)
            INTO allowed USING TG_TABLE_SCHEMA, NEW.project_id, NEW.actor, NEW.binding_id;
        IF NOT allowed OR NEW.action NOT IN ('attach', 'detach') THEN
            RAISE EXCEPTION 'project link requires an authorized bound agent'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NOT trusted THEN
        RAISE EXCEPTION 'human project link requires trusted storage owner'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.action = 'verify' AND NOT human THEN
        RAISE EXCEPTION 'project link verification requires a human';
    END IF;
    NEW.verification := CASE WHEN human THEN 'verified' ELSE 'proposed' END;
    EXECUTE format($q$SELECT action, verification FROM %I.roadmap_project_link_events
        WHERE project_id=$1 AND relation=$2 AND lot_id IS NOT DISTINCT FROM $3
          AND package_id IS NOT DISTINCT FROM $4 AND package_canon IS NOT DISTINCT FROM $5
        ORDER BY version DESC LIMIT 1$q$, TG_TABLE_SCHEMA)
        INTO prior, prior_state USING NEW.project_id, NEW.relation, NEW.lot_id, NEW.package_id, NEW.package_canon;
    IF NOT human AND NEW.action = 'detach' AND prior_state = 'verified' THEN
        RAISE EXCEPTION 'agent cannot detach a verified link without a signed decision'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.action = 'attach' AND prior IN ('attach', 'verify'))
       OR (NEW.action IN ('detach', 'verify') AND coalesce(prior, 'detach') = 'detach')
       OR (NEW.action = 'verify' AND prior_state <> 'proposed') THEN
        RAISE EXCEPTION 'project link state changed';
    END IF;
    RETURN NEW;
END $$;
-- ameesh: trigger compatible with previous code
CREATE TRIGGER roadmap_project_link_insert_guard BEFORE INSERT ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_insert_guard();

-- Delegated dates require a signed proof; fail closed until the decision
-- receipt can be tied to the exact event and checked by the storage owner.
CREATE FUNCTION ameesh_roadmap_delegated_date_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE responsible text;
BEGIN
    IF NEW.decision->>'operation' IN ('accept-target', 'revise-forecast') THEN
        EXECUTE format('SELECT definition->>''responsible'' FROM %I.roadmap_projects WHERE id=$1', TG_TABLE_SCHEMA)
            INTO responsible USING NEW.project_id;
        IF NEW.decision->>'actor' IS DISTINCT FROM responsible THEN
            RAISE EXCEPTION 'signed delegated date decisions are not yet supported' USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER roadmap_delegated_date_guard BEFORE INSERT ON roadmap_project_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_delegated_date_guard();
