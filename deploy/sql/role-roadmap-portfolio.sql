-- SPDX-License-Identifier: AGPL-3.0-only
-- Apply as the migration owner with the mesh schema first in the search_path.
-- Replayed after migrate by ameesh.droits_roles before applications start.
-- Enrollment of a trusted application login belongs to the administrator.
\set ON_ERROR_STOP on
BEGIN;
SELECT current_schema() AS mesh_schema \gset
ALTER TABLE :"mesh_schema".roadmap_portfolios ENABLE ROW LEVEL SECURITY;
ALTER TABLE :"mesh_schema".roadmap_portfolio_moves ENABLE ROW LEVEL SECURITY;
COMMIT;
\echo 'roadmap-portfolio: table access policies active'
