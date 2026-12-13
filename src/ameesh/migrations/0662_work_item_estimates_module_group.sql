-- SPDX-License-Identifier: AGPL-3.0-only
-- 0662_work_item_estimates_module_group — #10181 (manaty/ameesh#7323 §1a) :
-- la ligne `kind = 'module'` garde le groupe du repli qui l'a calculée.
--
-- `level` est le niveau retenu par le moteur (`project,type,size,profile`,
-- `project,type,size`, `project,type` ou `type`), `group_key` ses valeurs
-- (`project=acme,type=bug`) et `samples` l'effectif du groupe. Un client peut
-- ainsi distinguer un repli large (`type`) d'une estimation de projet.
--
-- Additif (L151) : trois colonnes nullables, sans défaut. Les lignes
-- antérieures (humaines, effacements, module d'avant #10181) restent nulles
-- et lisibles ; le code d'avant ignore les colonnes.
-- ameesh: constraint not tightened
-- La contrainte porte sur une colonne neuve, nulle sur toutes les lignes
-- existantes : aucune ligne ni écriture du code d'avant ne l'enfreint.

alter table work_item_estimates
    add column if not exists level text,
    add column if not exists group_key text,
    add column if not exists samples integer;

alter table work_item_estimates drop constraint if exists work_item_estimates_samples_check;
alter table work_item_estimates add constraint work_item_estimates_samples_check
    check (samples is null or samples >= 0);

comment on column work_item_estimates.level is
  '#10181 : niveau du groupe retenu par le module (dimensions séparées par des virgules) ; nul hors module et avant #10181.';
comment on column work_item_estimates.group_key is
  '#10181 : valeurs du groupe retenu (dimension=valeur, dans l''ordre du niveau) ; nul hors module et avant #10181.';
comment on column work_item_estimates.samples is
  '#10181 : effectif du groupe retenu par le module ; nul hors module et avant #10181.';
