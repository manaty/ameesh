-- SPDX-License-Identifier: AGPL-3.0-only
-- #9738: retain the identity reported with each resource presence reading.
-- Historical readings and installations without provenance remain unknown.
alter table host_resources add column if not exists ameesh_version text;
alter table host_resources add column if not exists ameesh_commit text;
