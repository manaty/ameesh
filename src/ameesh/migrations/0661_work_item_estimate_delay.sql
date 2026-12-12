-- SPDX-License-Identifier: AGPL-3.0-only
-- 0661_work_item_estimate_delay — #10185 (manaty/ameesh#7369, #7323 §1d).
--
-- La décision owner #250096 tranche la métrique de planification : les deux,
-- champs distincts — l'effort (minutes d'agent) pour la charge, le délai pour
-- les dates, sans les confondre. Une ligne du module porte donc, outre son
-- effort (`minutes` / `p80_minutes`, inchangés), le délai estimé de la
-- demande à la livraison (`delay_minutes` / `delay_p80_minutes`).
--
-- Le délai n'a de sens que sur une ligne `kind = 'module'` : une estimation
-- humaine reste une durée de travail du début mesuré à la livraison et garde
-- `delay_*` nul. Les lignes historiques du module restent lisibles, leur
-- délai inconnu (NULL) : aucun backfill, aucune valeur inventée.
--
-- Additif : colonnes additives, aucun index.

alter table work_item_estimates
    add column if not exists delay_minutes integer,
    add column if not exists delay_p80_minutes integer,
    add column if not exists delay_decided boolean not null default false;

-- `delay_decided` distingue une absence N-1 d'un délai explicitement inconnu :
-- false sur une ligne écrite sans connaissance des colonnes de délai (version
-- précédente), true sur une ligne du code courant, qu'elle porte un délai ou
-- qu'elle dise explicitement qu'il n'y en a pas. Le lecteur ne se rabat sur un
-- délai antérieur que devant une ligne non décidée.

-- ameesh: constraint not tightened
-- Les deux CHECK portent sur des colonnes neuves, nulles sur toutes les
-- lignes existantes : aucune ligne ni écriture du code d'avant ne les
-- enfreint. Le délai n'est accepté que sur une ligne du module, et son p80
-- n'existe qu'avec son p50.
alter table work_item_estimates drop constraint if exists work_item_estimates_delay_check;
alter table work_item_estimates add constraint work_item_estimates_delay_check
    check (delay_minutes is null
           or (delay_minutes > 0
               and (delay_p80_minutes is null
                    or (delay_p80_minutes > 0
                        and delay_p80_minutes >= delay_minutes))));

alter table work_item_estimates drop constraint if exists work_item_estimates_delay_module_check;
alter table work_item_estimates add constraint work_item_estimates_delay_module_check
    check (delay_minutes is null or kind = 'module');

comment on column work_item_estimates.delay_minutes is
  '#10185 : délai p50 du module, en minutes, de la demande à la livraison — distinct de l''effort (`minutes`)';
comment on column work_item_estimates.delay_p80_minutes is
  '#10185 : délai p80 du module, en minutes (nul quand le corpus ne le donne pas)';
comment on column work_item_estimates.delay_decided is
  '#10185 : true quand l''écrivain connaît les colonnes de délai (valeur ou absence explicite) ; false sur une ligne N-1, dont l''absence de délai n''efface pas le dernier délai connu';
