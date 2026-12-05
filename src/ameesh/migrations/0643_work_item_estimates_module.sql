-- SPDX-License-Identifier: AGPL-3.0-only
-- 0643_work_item_estimates_module — #9775 : l'estimation du module et
-- l'estimation humaine coexistent dans le même historique.
--
-- `work_item_estimates` garde une ligne par estimation posée. Le module
-- (#9775) écrit sa propre ligne, `kind = 'module'`, avec son p80 et la
-- grandeur estimée (`metric` : effort) ; l'estimation humaine reste
-- `kind = 'human'`. `work_items.estimate_*` porte l'estimation EN VIGUEUR :
-- celle de l'humain si elle existe, sinon celle du module. Le module
-- n'écrase jamais une estimation humaine, et une correction humaine laisse
-- la ligne du module intacte (le biais se mesure sur les deux).
--
-- Reprise : les lignes antérieures sont humaines (défaut) ; p80 et metric
-- restent nuls, comme avant.

alter table work_item_estimates
    add column if not exists kind text not null default 'human',
    add column if not exists p80_minutes integer,
    add column if not exists metric text;

-- ameesh: constraint not tightened
-- Les deux CHECK portent sur des colonnes neuves : `kind` reçoit 'human' par
-- défaut et `p80_minutes` reste nul sur les lignes existantes, donc aucune
-- ligne ni écriture du code d'avant ne les enfreint.
alter table work_item_estimates drop constraint if exists work_item_estimates_kind_check;
alter table work_item_estimates add constraint work_item_estimates_kind_check
    check (kind in ('human', 'module'));

alter table work_item_estimates drop constraint if exists work_item_estimates_p80_check;
alter table work_item_estimates add constraint work_item_estimates_p80_check
    check (p80_minutes is null or (p80_minutes > 0 and p80_minutes >= minutes));

comment on column work_item_estimates.kind is
  '#9775 : auteur de l''estimation — human (défaut) ou module (estimation automatique).';
comment on column work_item_estimates.p80_minutes is
  '#9775 : p80 du module, en minutes (nul pour une estimation humaine ponctuelle).';
comment on column work_item_estimates.metric is
  '#9775 : grandeur estimée par le module (effort).';
