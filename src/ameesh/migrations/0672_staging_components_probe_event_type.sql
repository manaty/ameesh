-- SPDX-License-Identifier: AGPL-3.0-only
-- 0672_staging_components_probe_event_type — #11132 : la sonde partagée
-- staging-components (#10479) écrit le type `staging.components.probe`.
--
-- La contrainte `ameesh_events_type_check` (0396) n'admettait qu'un seul
-- point (`^[a-z]+\.[a-z_]+$`) : l'insert de la sonde échouait, l'erreur était
-- avalée et aucun autre hôte ne relisait la sonde. La contrainte est élargie
-- aux types à plusieurs segments (`a.b.c`) ; tous les types déjà admis le
-- restent, aucun n'est resserré ni refusé.
--
-- Additif (L151) : seule une contrainte CHECK est élargie.
-- ameesh: constraint not tightened
set local lock_timeout = '5s';
alter table ameesh_events drop constraint if exists ameesh_events_type_check;
alter table ameesh_events add constraint ameesh_events_type_check
    check (type ~ '^[a-z]+(\.[a-z_]+)+$');
