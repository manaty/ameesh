-- SPDX-License-Identifier: AGPL-3.0-only
-- Named presentation orders are local to the portfolio. Existing project
-- definitions, forecasts and delivery decisions do not reference these tables.
CREATE TABLE roadmap_portfolios (
    name text PRIMARY KEY,
    project_ids text[] NOT NULL,
    readers text[] NOT NULL,
    editors text[] NOT NULL,
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_by text NOT NULL CHECK (created_by = ANY(editors)),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE roadmap_portfolio_moves (
    name text NOT NULL REFERENCES roadmap_portfolios(name),
    version bigint NOT NULL CHECK (version > 0),
    decision_id text NOT NULL,
    actor text NOT NULL,
    project text NOT NULL REFERENCES roadmap_projects(id),
    before_project text REFERENCES roadmap_projects(id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (name, version),
    UNIQUE (name, decision_id)
);

-- The ordinary executor inherits default CRUD grants on future tables. Those
-- grants do not make its SQL login a trusted broker of app identities.
-- Only the owner or a deliberately enrolled service may translate a verified
-- Ameesh actor into portfolio ACL membership. No session GUC selects an actor.
-- The role contract enables these policies together after migration. Until
-- then the insert guards below keep both new tables empty under every role.
CREATE POLICY roadmap_portfolios_service ON roadmap_portfolios USING (
    EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ameesh_roadmap_portfolio'
            AND pg_catalog.pg_has_role(current_user, oid, 'USAGE'))
);
CREATE POLICY roadmap_portfolio_moves_service ON roadmap_portfolio_moves USING (
    EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ameesh_roadmap_portfolio'
            AND pg_catalog.pg_has_role(current_user, oid, 'USAGE'))
);

CREATE FUNCTION ameesh_roadmap_move_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Portfolio order decisions are append-only';
END
$$;
CREATE TRIGGER roadmap_portfolio_move_immutable BEFORE UPDATE OR DELETE ON roadmap_portfolio_moves
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_move_immutable();

CREATE FUNCTION ameesh_roadmap_portfolio_require_policies() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (SELECT count(*) FROM pg_class rel JOIN pg_class target ON target.oid = tg_relid
         WHERE rel.relnamespace = target.relnamespace AND rel.relrowsecurity
           AND rel.relname IN ('roadmap_portfolios', 'roadmap_portfolio_moves')) <> 2 THEN
        RAISE EXCEPTION 'Portfolio permissions are not installed. As the migration owner run: python -m ameesh.droits_roles --sql-dir deploy/sql --only role-roadmap-portfolio.sql';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER roadmap_portfolio_require_policies BEFORE INSERT ON roadmap_portfolios
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_require_policies();
CREATE TRIGGER roadmap_portfolio_move_require_policies BEFORE INSERT ON roadmap_portfolio_moves
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_require_policies();
