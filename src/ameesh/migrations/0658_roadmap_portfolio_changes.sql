-- SPDX-License-Identifier: AGPL-3.0-only
-- #10191 (manaty/ameesh#7326 §C) : an existing named order gains delegates
-- and members without a direct SQL write.
--
-- 1. `roadmap_portfolio_changes` is the append-only journal of those changes.
--    It shares the order's `version` sequence with `roadmap_portfolio_moves`;
--    the code allocates both under the order's row lock. One decision ID is
--    used once across the two journals, enforced in SQL (see the end): an N-1
--    move writer only looks up `roadmap_portfolio_moves`.
-- 2. A change only adds: `add_delegates` (agents) and `add_projects`
--    (appended in order). At least one of them is nonempty.
-- 3. An undelegated change is a human editor's (`human:` actor): an agent
--    listed in `editors` changes only through the delegated path.
-- 4. A delegated change carries the approval `{human, at, ref}` and the L41
--    `binding_id`, with the same CHECK and insert guard as a delegated move
--    (0654): registered agent in `delegates`, approving human in `editors`,
--    active binding of that agent.
--
-- Additive: one new table with its policy, triggers and
-- guard. Code N-1 never reads or writes it; its moves stay valid, except
-- one reusing a change's decision ID, refused by the guard below. The role
-- contract (`role-roadmap-portfolio.sql`) enables row-level security on it.
CREATE TABLE roadmap_portfolio_changes (
    name text NOT NULL REFERENCES roadmap_portfolios(name),
    version bigint NOT NULL CHECK (version > 0),
    decision_id text NOT NULL,
    actor text NOT NULL,
    add_delegates text[] NOT NULL DEFAULT '{}',
    add_projects text[] NOT NULL DEFAULT '{}',
    delegated boolean NOT NULL DEFAULT false,
    approval jsonb,
    binding_id bigint,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (name, version),
    UNIQUE (name, decision_id),
    CONSTRAINT roadmap_portfolio_changes_nonempty
        CHECK (cardinality(add_delegates) + cardinality(add_projects) > 0),
    CONSTRAINT roadmap_portfolio_changes_delegation CHECK (
        (NOT delegated AND approval IS NULL AND binding_id IS NULL
         AND starts_with(actor, 'human:'))
        OR (delegated AND approval IS NOT NULL AND binding_id IS NOT NULL AND binding_id > 0
            AND NOT starts_with(actor, 'human:')
            AND jsonb_typeof(approval) = 'object'
            AND approval ?& ARRAY['human', 'at', 'ref']
            AND approval - ARRAY['human', 'at', 'ref'] = '{}'::jsonb
            AND jsonb_typeof(approval->'human') = 'string'
            AND starts_with(approval->>'human', 'human:')
            AND jsonb_typeof(approval->'at') = 'string'
            AND (approval->>'at') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$'
            AND jsonb_typeof(approval->'ref') = 'string'
            AND length(trim(approval->>'ref')) BETWEEN 1 AND 500))
);

-- Same policy as the two 0627 tables: only the enrolled service group (or
-- the owner) sees rows once the role contract enables row-level security.
CREATE POLICY roadmap_portfolio_changes_service ON roadmap_portfolio_changes USING (
    EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'ameesh_roadmap_portfolio'
            AND pg_catalog.pg_has_role(current_user, oid, 'USAGE'))
);

CREATE TRIGGER roadmap_portfolio_change_immutable BEFORE UPDATE OR DELETE ON roadmap_portfolio_changes
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_move_immutable();

-- The first insert waits for the role contract, as for the two 0627 tables.
CREATE OR REPLACE FUNCTION ameesh_roadmap_portfolio_changes_require_policy() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT (SELECT relrowsecurity FROM pg_class WHERE oid = tg_relid) THEN
        RAISE EXCEPTION 'Portfolio permissions are not installed. As the migration owner run: python -m ameesh.droits_roles --sql-dir deploy/sql --only role-roadmap-portfolio.sql';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER roadmap_portfolio_change_require_policy BEFORE INSERT ON roadmap_portfolio_changes
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_changes_require_policy();

-- The 0654 guard, reused: it reads only name, actor, approval and binding_id.
CREATE TRIGGER roadmap_portfolio_delegated_change BEFORE INSERT ON roadmap_portfolio_changes
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_delegated_move();

-- One decision ID per order across both journals (avis cx2 #252221). The N-1
-- move writer checks only `roadmap_portfolio_moves`; this guard refuses its
-- insert when a change already holds the key, and the reverse. Both writers
-- hold the order's row lock (`lock` FOR UPDATE, `apply_move` UPDATE) before
-- they insert, so the lookup is serialized. SECURITY DEFINER, owner-only
-- search_path: a service provisioned before 0658 has no grant on the change
-- journal, and its moves must keep working; the function returns nothing but
-- a refusal, and reads only the existence of (name, decision_id).
CREATE FUNCTION ameesh_roadmap_portfolio_decision_unique() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    other regclass := CASE WHEN tg_table_name = 'roadmap_portfolio_moves'
                           THEN format('%I.roadmap_portfolio_changes', tg_table_schema)::regclass
                           ELSE format('%I.roadmap_portfolio_moves', tg_table_schema)::regclass END;
    taken boolean;
BEGIN
    EXECUTE format('SELECT EXISTS (SELECT FROM %s WHERE name = $1 AND decision_id = $2)', other)
       INTO taken USING NEW.name, NEW.decision_id;
    IF taken THEN
        RAISE EXCEPTION 'portfolio decision ID % is already used for %', NEW.decision_id, NEW.name
            USING ERRCODE = 'unique_violation';
    END IF;
    RETURN NEW;
END
$$;
-- Trigger firing needs no caller EXECUTE: closed to every role, as the role
-- contracts require of an executable SECURITY DEFINER function (dev5).
REVOKE ALL ON FUNCTION ameesh_roadmap_portfolio_decision_unique() FROM PUBLIC;
-- ameesh: trigger compatible with previous code — an N-1 move with a fresh
-- decision ID passes unchanged; only reusing a change's key is refused.
CREATE TRIGGER roadmap_portfolio_move_decision_unique BEFORE INSERT ON roadmap_portfolio_moves
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_decision_unique();
CREATE TRIGGER roadmap_portfolio_change_decision_unique BEFORE INSERT ON roadmap_portfolio_changes
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_decision_unique();
