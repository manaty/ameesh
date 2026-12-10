-- SPDX-License-Identifier: AGPL-3.0-only
-- #10190 (manaty/ameesh#7326 §A) : a bound agent moves a project in a named
-- order on behalf of a human editor of that order.
--
-- 1. `roadmap_portfolios.delegates` names the agents that may move with an
--    approval. It sits beside `readers` and `editors`; existing orders get an
--    empty list. Changing it on an existing order belongs to the ACL lot.
-- 2. `roadmap_portfolio_moves` records `delegated`, the `approval`
--    `{human, at, ref}` and the L41 `binding_id` of a delegated move. The
--    CHECK ties the three together: no `delegated` row without a well-formed
--    approval and a binding, no approval or binding on an editor's move.
-- 3. The insert guard rechecks a delegated row against the order at write
--    time: the actor is a registered agent named in `delegates` (aliases
--    included), the approving human is one of the order's `editors`, and the
--    binding is the actor's active L41 binding.
--
-- Additive and replayable: three nullable or defaulted columns, one CHECK, one
-- trigger. Historic rows read `delegated = false` and a null approval. Code
-- N-1 never names the new columns and its editor moves stay valid.
ALTER TABLE roadmap_portfolios
    ADD COLUMN IF NOT EXISTS delegates text[] NOT NULL DEFAULT '{}';
ALTER TABLE roadmap_portfolio_moves
    ADD COLUMN IF NOT EXISTS delegated boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS approval jsonb,
    ADD COLUMN IF NOT EXISTS binding_id bigint;

-- The CHECK only constrains the three new columns; an N-1 writer leaves them
-- at their defaults (false, null, null), which the first branch accepts.
-- ameesh: constraint not tightened
ALTER TABLE roadmap_portfolio_moves
    DROP CONSTRAINT IF EXISTS roadmap_portfolio_moves_delegation;
ALTER TABLE roadmap_portfolio_moves
    ADD CONSTRAINT roadmap_portfolio_moves_delegation CHECK (
        (NOT delegated AND approval IS NULL AND binding_id IS NULL)
        -- Explicit IS NOT NULL: a null approval or binding would otherwise make
        -- this branch NULL, which a CHECK accepts.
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
            AND length(trim(approval->>'ref')) BETWEEN 1 AND 500));

CREATE OR REPLACE FUNCTION ameesh_roadmap_portfolio_delegated_move() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    allowed boolean;
BEGIN
    IF NOT NEW.delegated THEN
        RETURN NEW;
    END IF;
    EXECUTE format($q$
        SELECT EXISTS (
            SELECT FROM %1$I.roadmap_portfolios p, %1$I.agent_registry a
             WHERE p.name = $1 AND a.retired_at IS NULL
               AND (a.name = $2 OR $2 = ANY (coalesce(a.aliases, '{}'::text[])))
               AND EXISTS (SELECT FROM unnest(p.delegates) d(name)
                            WHERE d.name = a.name
                               OR d.name = ANY (coalesce(a.aliases, '{}'::text[])))
               AND $3 = ANY (p.editors)
               AND EXISTS (SELECT FROM %1$I.session_bindings b
                            WHERE b.id = $4 AND b.revoked_at IS NULL
                              AND (b.agent = a.name
                                   OR b.agent = ANY (coalesce(a.aliases, '{}'::text[])))))
    $q$, TG_TABLE_SCHEMA) INTO allowed
        USING NEW.name, NEW.actor, NEW.approval->>'human', NEW.binding_id;
    IF NOT allowed THEN
        RAISE EXCEPTION 'delegated portfolio move requires a bound delegate and an editor approval'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$$;
-- The guard returns NEW unchanged for `delegated = false`, every N-1 row.
-- ameesh: trigger compatible with previous code
DROP TRIGGER IF EXISTS roadmap_portfolio_delegated_move ON roadmap_portfolio_moves;
CREATE TRIGGER roadmap_portfolio_delegated_move BEFORE INSERT ON roadmap_portfolio_moves
    FOR EACH ROW EXECUTE FUNCTION ameesh_roadmap_portfolio_delegated_move();
