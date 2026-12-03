-- SPDX-License-Identifier: AGPL-3.0-only
-- Link state remains an append-only event; pre-existing links were accepted.
ALTER TABLE roadmap_project_link_events
    ADD COLUMN verification text NOT NULL DEFAULT 'verified'
    CHECK (verification IN ('proposed', 'verified'));
ALTER TABLE roadmap_project_link_events
    DROP CONSTRAINT roadmap_project_link_events_action_check;
ALTER TABLE roadmap_project_link_events
    ADD CONSTRAINT roadmap_project_link_events_action_check
    CHECK (action IN ('attach', 'detach', 'verify'));

-- Private registry reads are made with the function owner's authority. The
-- trigger itself remains invoker-security, so it can distinguish the trusted
-- storage owner from an executor even when this helper is SECURITY DEFINER.
CREATE FUNCTION ameesh_roadmap_link_agent_authorized(s text, project text, actor text)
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
              AND a.retired_at IS NULL AND a.host = l.host
              AND coalesce(p.definition->'delegates'->'links', '[]'::jsonb)
                    @> jsonb_build_array('agent:' || l.agent)
        )$q$, s, s, s, s) INTO allowed USING project, actor;
    RETURN allowed;
END $$;
DO $pin$
BEGIN
    EXECUTE format('ALTER FUNCTION %I.ameesh_roadmap_link_agent_authorized(text,text,text) SET search_path = %I, pg_temp',
                   current_schema(), current_schema());
END $pin$;
REVOKE ALL ON FUNCTION ameesh_roadmap_link_agent_authorized(text, text, text) FROM PUBLIC;

CREATE FUNCTION ameesh_roadmap_link_insert_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE revision text; definition jsonb; current_version bigint; prior text; prior_state text;
        allowed boolean; trusted boolean; human boolean; principal text;
BEGIN
    NEW.created_at := clock_timestamp();
    trusted := current_user::regrole = (SELECT relowner FROM pg_class WHERE oid = TG_RELID);
    human := starts_with(NEW.actor, 'human:');
    principal := CASE WHEN human THEN NEW.actor ELSE 'agent:' || NEW.actor END;
    EXECUTE format('SELECT revision, definition FROM %I.roadmap_projects WHERE id=$1 AND active FOR UPDATE', TG_TABLE_SCHEMA)
        INTO revision, definition USING NEW.project_id;
    EXECUTE format('SELECT coalesce(max(version),0) FROM %I.roadmap_project_link_events WHERE project_id=$1', TG_TABLE_SCHEMA)
        INTO current_version USING NEW.project_id;
    IF revision IS NULL OR revision IS DISTINCT FROM NEW.revision OR NEW.version <> current_version + 1 THEN
        RAISE EXCEPTION 'project link revision or version changed';
    END IF;
    IF NEW.actor IS DISTINCT FROM definition->>'responsible'
       AND NOT (coalesce(definition->'delegates'->'links', '[]'::jsonb) @> jsonb_build_array(principal)) THEN
        RAISE EXCEPTION 'project link actor is not delegated' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT trusted THEN
        EXECUTE format('SELECT %I.ameesh_roadmap_link_agent_authorized($1,$2,$3)', TG_TABLE_SCHEMA)
            INTO allowed USING TG_TABLE_SCHEMA, NEW.project_id, NEW.actor;
        IF NOT allowed OR NEW.action NOT IN ('attach', 'detach') THEN
            RAISE EXCEPTION 'project link requires an authorized bound agent or trusted storage owner'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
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
    IF (NEW.action = 'attach' AND prior IN ('attach', 'verify'))
       OR (NEW.action IN ('detach', 'verify') AND coalesce(prior, 'detach') = 'detach')
       OR (NEW.action = 'verify' AND prior_state <> 'proposed') THEN
        RAISE EXCEPTION 'project link state changed';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER roadmap_project_link_insert_guard BEFORE INSERT ON roadmap_project_link_events
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_link_insert_guard();
