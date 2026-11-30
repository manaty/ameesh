-- SPDX-License-Identifier: AGPL-3.0-only
-- 0618_work_creation_gate — #9569 : une chute brutale de `work_items` est un
-- incident, pas une file vide.
--
-- Le 29/11 à 17:26-17:27Z, un vidage de banc a emporté `work_items` (8 510
-- lignes vivantes) ; la passe de découpage a lu « aucun lot démarrable » et a
-- recréé des lots, dont les ids entraient en collision avec la restauration.
--
-- Cette table garde le dernier relevé **hors de `work_items`** : un vidage de
-- la file ne l'emporte pas, contrairement à une lecture en mémoire ou à une
-- colonne de la table vidée. `max_id` et `item_count` sont les valeurs du
-- dernier relevé sain ; une lecture inférieure (max ou compte) gèle la
-- création (découpage, repli, veille GitHub, intake) et alerte le pilote.
-- Seule une levée explicite (`ameesh work creation-gate lift`) remet le
-- relevé à jour : une base restaurée avec moins de lignes reste un incident
-- tant que personne ne l'a constaté.
--
-- Aucune clé étrangère vers `work_items` : le `TRUNCATE ... CASCADE` de
-- l'incident ne doit pas emporter le dernier relevé avec la file. Migration
-- additive seulement (§11 bis) : le relevé initial est une écriture dans la
-- table neuve, et le déclencheur ne fait qu'appliquer un gel déjà posé (voir
-- plus bas).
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
    '#9569 : max(id) du dernier relevé sain, hors de work_items pour survivre au vidage de la file.';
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

-- Relevé initial : la porte est armée dès la migration, avant la première
-- passe du nouveau code. Une chute survenue pendant le déploiement est donc
-- vue à la première lecture neuve (max ou compte), au lieu d'être prise pour
-- l'état de départ. L'écriture ne touche que la table neuve.
insert into work_creation_gate (scope, max_id, item_count, observed_at)
select 'work_items', coalesce(max(id), 0), count(*)::bigint, clock_timestamp()
  from work_items
on conflict (scope) do nothing;

-- N-1 (avis B de mty-amh-impl-11, 30/11) : après un gel, un écrivain de la
-- version précédente doit être refusé lui aussi. Il ignore `frozen_at` ; le
-- déclencheur relit la porte sous `FOR SHARE` dans la transaction de
-- l'écriture : le gel (`FOR UPDATE`) attend le commit de l'écriture en cours,
-- et toute écriture qui arrive après voit l'état gelé. Il ne lit pas
-- `work_items` : la détection de la chute reste au code neuf (`observe` et
-- `refusal` relisent la file sous le verrou de la porte), et le déclencheur
-- ne change donc rien à l'écriture normale du code d'avant — seulement un gel
-- déjà posé. C'est ce que déclare le marqueur ci-dessous, relu avec le lot.
create function work_creation_gate_guard() returns trigger
language plpgsql as $$
declare
    gate_frozen_at timestamptz;
begin
    select frozen_at
      into gate_frozen_at
      from work_creation_gate
     where scope = 'work_items'
       for share;
    if not found then
        -- Première installation (ou banc qui a vidé la porte) : aucun gel,
        -- l'écriture passe ; la passe suivante arme la porte.
        return new;
    end if;
    if gate_frozen_at is not null then
        raise exception 'creation refused: work_items creation is frozen since % (incident); no lot is created until a pilot lifts it with ameesh work creation-gate lift --reason ...', gate_frozen_at
            using errcode = 'P0001',
                  constraint = 'work_creation_gate_frozen';
    end if;
    return new;
end;
$$;

-- ameesh: trigger compatible with previous code
create trigger work_items_creation_gate
before insert on work_items
for each row execute function work_creation_gate_guard();
