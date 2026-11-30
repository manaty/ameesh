-- SPDX-License-Identifier: AGPL-3.0-only
-- 0618_work_creation_gate — #9569 : une chute brutale de `work_items` est un
-- incident, pas une file vide.
--
-- Le 29/11 à 17:26-17:27Z, un TRUNCATE de banc a vidé `work_items` (8 510
-- lignes vivantes) ; la passe de découpage a lu « aucun lot démarrable » et a
-- recréé des lots, dont les ids entraient en collision avec la restauration.
--
-- Cette table garde le dernier relevé **hors de `work_items`** : un TRUNCATE
-- de la file ne l'emporte pas, contrairement à une lecture en mémoire ou à une
-- colonne de la table vidée. `max_id` et `item_count` sont les valeurs du
-- dernier relevé sain ; une lecture inférieure (max ou compte) gèle la
-- création (découpage, repli, veille GitHub, intake) et alerte le pilote.
-- Seule une levée explicite (`ameesh work creation-gate lift`) remet le
-- relevé à jour : une base restaurée avec moins de lignes reste un incident
-- tant que personne ne l'a constaté.
--
-- Aucune clé étrangère vers `work_items` : le `TRUNCATE ... CASCADE` de
-- l'incident ne doit pas emporter le dernier relevé avec la file. Migration
-- additive seulement.
set local lock_timeout = '5s';

create table if not exists work_creation_gate (
    scope          text        not null primary key,
    -- dernier relevé sain (avant l'incident quand `frozen_at` est posé)
    max_id         bigint      not null default 0 check (max_id >= 0),
    item_count     bigint      not null default 0 check (item_count >= 0),
    observed_at    timestamptz not null default clock_timestamp(),
    -- incident : la lecture qui a déclenché le gel
    frozen_at      timestamptz,
    frozen_max_id  bigint      check (frozen_max_id is null or frozen_max_id >= 0),
    frozen_count   bigint      check (frozen_count is null or frozen_count >= 0),
    reason         text        not null default '',
    -- une seule alerte par épisode ; NULL = à (re)envoyer
    alerted_at     timestamptz,
    lifted_at      timestamptz,
    lifted_by      text        not null default ''
);

comment on table work_creation_gate is
    '#9569 : dernier relevé de work_items (max id et compte) et gel de création quand la file chute ; la levée est un geste de pilote.';
comment on column work_creation_gate.max_id is
    '#9569 : max(id) du dernier relevé sain, hors de work_items pour survivre à un TRUNCATE de la file.';
comment on column work_creation_gate.item_count is
    '#9569 : count(*) du dernier relevé sain, même raison.';
comment on column work_creation_gate.frozen_at is
    '#9569 : début de l''incident ; non NULL = création de lots refusée jusqu''à la levée.';
comment on column work_creation_gate.frozen_max_id is
    '#9569 : max(id) observé qui a déclenché le gel (0 pour une file vidée).';
comment on column work_creation_gate.frozen_count is
    '#9569 : count(*) observé qui a déclenché le gel.';
comment on column work_creation_gate.alerted_at is
    '#9569 : instant de l''alerte au pilote, pour ne pas la répéter à chaque passe.';
comment on column work_creation_gate.lifted_at is
    '#9569 : instant de la levée explicite par un pilote ou un humain.';
