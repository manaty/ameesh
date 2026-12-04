-- SPDX-License-Identifier: AGPL-3.0-only
-- 0641_human_effort — #9777 (manaty/ameesh#7034 §1, §8, §11).
--
-- L'effort d'un humain est déduit de ses traces (journal des lots, courrier
-- rattaché à un lot, messages de séance à un agent au travail sur un lot),
-- jamais saisi : `human_effort` en garde le détail par
-- personne, lot et jour (UTC). C'est une donnée personnelle :
--
-- * lue seulement par la personne et par le responsable du projet du lot
--   (`ameesh.human_effort.profile`), jamais pour classer ;
-- * gardée 12 mois glissants ; au-delà, chaque ligne est versée dans
--   `human_effort_aggregates` (équipe × type × mois, SANS le nom ni le lot)
--   puis effacée, dans la même instruction (`HumanEffort.purge`).
--
-- `bounded` dit si la durée a été bornée par le calendrier de la personne
-- (#7029) ; faux tant que ce calendrier n'existe pas (signalé à la lecture).
--
-- Interrupteur (arbitrage pilote du 04/12, B #50756) : la collecte du
-- détail nominatif reste ÉTEINTE tant que la frontière SQL de ces tables
-- (#9801) n'est pas déployée. `human_effort_settings.collection_enabled`
-- vaut faux par défaut ; un déclencheur refuse toute écriture dans
-- `human_effort` tant qu'il est faux (ligne absente comprise), quel que soit
-- l'écrivain. L'allumage appartient à #9801, pas à ce lot.
--
-- `human_effort_state` retient le dernier jour collecté : une passe reprend
-- de là après une interruption (au plus loin, la borne de conservation).
--
-- Additif : quatre tables neuves, aucun backfill, rien d'existant modifié.

create table if not exists human_effort (
    person       text not null check (person ~ '^human:[^?[:space:]]+$'
                                      and length(person) <= 200),
    work_item_id bigint not null check (work_item_id > 0),
    day          date not null,
    project      text not null default '' check (length(project) <= 200),
    team         text not null default '' check (length(team) <= 200),
    lot_type     text not null default '' check (length(lot_type) <= 64),
    minutes      numeric(10, 1) not null check (minutes >= 0),
    traces       integer not null check (traces > 0),
    bounded      boolean not null default false,
    computed_at  timestamptz not null default now(),
    primary key (person, work_item_id, day)
);

create index if not exists human_effort_day_idx on human_effort (day);

comment on table human_effort is
  '#9777 : effort humain déduit des traces, par personne, lot et jour ; visible de la personne et du responsable du projet seulement ; 12 mois glissants puis agrégé sans le nom et effacé.';
comment on column human_effort.bounded is
  '#9777 : vrai si la durée a été bornée par le calendrier de la personne (#7029)';

create table if not exists human_effort_aggregates (
    team      text not null,
    lot_type  text not null,
    month     date not null check (month = date_trunc('month', month)::date),
    minutes   numeric(14, 1) not null check (minutes >= 0),
    entries   bigint not null check (entries > 0),
    primary key (team, lot_type, month)
);

comment on table human_effort_aggregates is
  '#9777 : effort humain au-delà de 12 mois, agrégé par équipe, type et mois, sans le nom ni le lot.';

create table if not exists human_effort_state (
    singleton          boolean primary key default true check (singleton),
    collected_through  date not null
);

comment on table human_effort_state is
  '#9777 : dernier jour UTC collecté ; la collecte suivante reprend la veille de ce jour.';

create table if not exists human_effort_settings (
    singleton           boolean primary key default true check (singleton),
    collection_enabled  boolean not null default false,
    changed_at          timestamptz not null default now(),
    changed_by          text not null default '' check (length(changed_by) <= 200)
);

insert into human_effort_settings (singleton, collection_enabled, changed_by)
values (true, false, '0641')
on conflict (singleton) do nothing;

comment on table human_effort_settings is
  '#9777 : interrupteur de la collecte nominative, éteint jusqu''au déploiement de la frontière SQL (#9801).';

create or replace function ameesh_human_effort_switch() returns trigger
language plpgsql as $$
begin
    if not coalesce((select collection_enabled from human_effort_settings
                      where singleton), false) then
        raise exception 'human_effort: collecte nominative éteinte (#9777, allumage par #9801)'
            using errcode = 'insufficient_privilege';
    end if;
    return new;
end
$$;

drop trigger if exists human_effort_switch on human_effort;
create trigger human_effort_switch
    before insert or update on human_effort
    for each row execute function ameesh_human_effort_switch();
