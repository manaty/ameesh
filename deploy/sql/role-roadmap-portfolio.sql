-- SPDX-License-Identifier: AGPL-3.0-only
-- Apply as the migration owner with the mesh schema first in the search_path.
-- Replayed after migrate by ameesh.droits_roles before applications start.
-- Enrollment of a trusted application login belongs to the administrator.
\set ON_ERROR_STOP on
BEGIN;
SELECT current_schema() AS mesh_schema,
       to_regclass(format('%I.roadmap_portfolios', current_schema())) IS NULL AND
       to_regclass(format('%I.roadmap_portfolio_moves', current_schema())) IS NULL AS both_absent,
       to_regclass(format('%I.roadmap_portfolio_changes', current_schema())) IS NOT NULL AS changes_present \gset
\if :both_absent
  \echo 'roadmap-portfolio: tables absent, rejeu saute'
\else
  ALTER TABLE :"mesh_schema".roadmap_portfolios ENABLE ROW LEVEL SECURITY;
  ALTER TABLE :"mesh_schema".roadmap_portfolio_moves ENABLE ROW LEVEL SECURITY;
  -- #10191 : the change journal of migration 0658, absent on older schemas.
  \if :changes_present
    ALTER TABLE :"mesh_schema".roadmap_portfolio_changes ENABLE ROW LEVEL SECURITY;
  \endif
  \echo 'roadmap-portfolio: table access policies active'
\endif
COMMIT;
